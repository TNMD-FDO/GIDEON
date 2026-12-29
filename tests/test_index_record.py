"""Generation record statements and parsing over a recording host.

Writes and reads bind on stdin by name or by inputs: absent, foreign, malformed, and
failed reads; created, found, and appended outcomes; the parser's refusals and the
reason union; ordered and promoted reads; the requested and whole manifest reads and
their invalid rows; cited opinions; footprint bindings, halves and total, and older-row backfill; the
promotion's, demotion's, and retirement's statements, their outcomes, the no-row abort, the
demotion's halves and no-flag refusal, and invalid replies; and the given-gold write's
bindings, empty list, and refusals.
"""

import json
import subprocess
import unittest
from collections.abc import Mapping
from dataclasses import asdict, replace
from typing import Literal

from derivedstores_fake import matters_generation

from gideon.host import caselaw, report, stack, worker
from gideon.host.corpus.record import database_fix
from gideon.host.index import bindingcheck, matters
from gideon.host.index.generations import GenerationInputs, generation_name
from gideon.host.index.record import (
    BuildingOutcome,
    DemotionOutcome,
    GenerationRow,
    PromotedRow,
    PromotionOutcome,
    RetirementOutcome,
    demote_generation,
    hold_matters,
    make_matters_built,
    make_matters_live,
    promote_generation,
    read_cited_opinions,
    read_generation,
    read_generation_by_inputs,
    read_generations,
    read_manifest,
    read_manifest_rows,
    read_promoted,
    read_scope,
    retire_generation,
    write_building,
    write_fill,
    write_fill_begun,
    write_footprint,
    write_gold,
    write_matters_building,
)
from gideon.host.index.sample import SOURCE_ID_MAX_LENGTH, source_id
from gideon.host.render.worker import GENERATION_FAILURE_REASONS, PIPELINE_VERSION
from gideon.host.report import Problem
from gideon.host.sysio import Command, PathLike, RealHost
from gideon.worker.lexical import DOCUMENTS_SQL

RENDERED = "/fictitious-rendered"
LABEL = "corpus-2099-01-03"
SPACE = "example-embedding-space"
NAME = generation_name("caselaw", LABEL, SPACE)


def inputs_for() -> GenerationInputs:
    return GenerationInputs(
        NAME, "caselaw", LABEL, "fictions-2099-01-02", ("court1",),
        {"court1": caselaw.CourtGeography("circuit", "ca6", None)},
        PIPELINE_VERSION, SPACE, "a" * 64,
    )


def row_for() -> GenerationRow:
    inputs = inputs_for()
    return GenerationRow(
        inputs.name, inputs.collection, inputs.label, (inputs.label,),
        inputs.pipeline, inputs.embedding_space, inputs.inputs_hash, "building", None,
        {"ready": 3, "indexed": 7}, 4096,
        "2099-01-03T12:00:00+00:00", None, None, None, None,
        "2099-01-03T11:00:00+00:00", clustered_at=None,
    )


def matters_row() -> GenerationRow:
    return replace(
        row_for(), gen_id=matters.generation_name(SPACE), collection="matters",
        corpus_lockfile=None, lockfiles=(), pipeline=None, inputs_hash=matters.inputs_hash(SPACE),
        counts={}, bytes=0, lexical_built_at=None,
    )


def notice_for(outcome: str, name: str = NAME, state: str = "building") -> str:
    return "NOTICE:  INDEX_GENERATION:" + json.dumps({
        "outcome": outcome, "name": name, "state": state,
    }) + "\n"


class FakeHost(RealHost):
    """Return recorded answers without reading any file or external service."""

    def __init__(
        self, *, code: int = 0, stdout: str = "", stderr: str = "",
        error: OSError | subprocess.SubprocessError | None = None,
    ) -> None:
        super().__init__()
        self.code, self.stdout, self.stderr, self.error = code, stdout, stderr, error
        self.calls: list[tuple[list[str], str | None]] = []

    def run(
        self, argv: Command, *, check: bool = False, input: str | None = None,
        cwd: PathLike | None = None, env: Mapping[str, str] | None = None,
        timeout: float | None = None, passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        del check, cwd, timeout, passthrough
        assert env is None
        self.calls.append((list(argv), input))
        if self.error is not None:
            raise self.error
        return subprocess.CompletedProcess(list(argv), self.code, self.stdout, self.stderr)

    def exists(self, path: PathLike) -> bool:
        return False

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        raise FileNotFoundError(str(path))


class Writer(unittest.TestCase):
    def test_created_outcome_and_one_json_payload_on_stdin(self) -> None:
        inputs = inputs_for()
        host = FakeHost(stderr=notice_for("created"))
        self.assertEqual(write_building(host, RENDERED, inputs), BuildingOutcome("created", NAME, "building"))
        self.assertEqual(len(host.calls), 1)
        argv, sql = host.calls[0]
        self.assertEqual(argv, worker.psql_argv(RENDERED))
        self.assertIn("gideon_worker", argv)
        assert sql is not None
        payload = json.loads(sql.split("\n", 1)[0].removeprefix("\\set v_payload '").removesuffix("'"))
        self.assertEqual(payload, {
            "name": inputs.name, "collection": inputs.collection, "label": inputs.label,
            "pipeline": inputs.pipeline, "embedding_space": inputs.embedding_space,
            "inputs_hash": inputs.inputs_hash,
        })
        for value in (inputs.name, inputs.label, inputs.inputs_hash, inputs.embedding_space):
            self.assertNotIn(value, " ".join(argv))
        self.assertEqual(sql.count("\\set "), 1)
        self.assertIn("BEGIN;", sql)
        self.assertIn("DO $generation$", sql)
        self.assertIn("current_setting('gideon.generation_payload')::jsonb", sql)
        self.assertIn("ARRAY[label]", sql)
        self.assertIn("payload->>'inputs_hash', 'building'", sql)
        self.assertIn("ON CONFLICT (collection, inputs_hash) DO NOTHING", sql)
        self.assertIn("FOR UPDATE", sql)
        self.assertIn("RAISE NOTICE 'INDEX_GENERATION:%'", sql)
        self.assertTrue(sql.endswith("COMMIT;\n"))

    def test_found_and_appended_labels_keep_the_original_name_and_state(self) -> None:
        for label in (LABEL, "corpus-2099-02-03"):
            for state in ("building", "failed", "built", "live", "retired"):
                with self.subTest(label=label, state=state):
                    inputs = replace(inputs_for(), label=label, name=generation_name("caselaw", label, SPACE))
                    host = FakeHost(stderr=notice_for("found", state=state))
                    self.assertEqual(write_building(host, RENDERED, inputs), BuildingOutcome("found", NAME, state))
                    sql = host.calls[0][1] or ""
                    self.assertIn("IF NOT label = ANY(generation.lockfiles) THEN", sql)
                    self.assertIn("SET lockfiles = array_append(lockfiles, label)", sql)
                    self.assertIn("WHERE gen_id = generation.gen_id", sql)
                    self.assertNotIn("SET state", sql)
                    self.assertNotIn("DELETE", sql)

    def test_malformed_or_missing_notices_refuse(self) -> None:
        for stderr in (
            "", "NOTICE: INDEX_GENERATION:{broken}\n",
            notice_for("unexpected"), notice_for("created", name="invalid"),
            notice_for("created", state="unknown"), notice_for("created") * 2,
            notice_for("created", name=generation_name("caselaw", "corpus-2099-02-03", SPACE)),
            'NOTICE: INDEX_GENERATION:{"outcome":"created","name":null,"state":"building"}\n',
        ):
            with self.subTest(stderr=stderr):
                result = write_building(FakeHost(stderr=stderr), RENDERED, inputs_for())
                self.assertIsInstance(result, Problem)
                assert isinstance(result, Problem)
                self.assertIn("invalid outcome", result.problem)
                self.assertIn(stack.logs_fix(RENDERED, "postgres"), result.fix)

    def test_failed_exit_overrides_a_success_notice_and_hides_diagnostics(self) -> None:
        host = FakeHost(code=3, stderr=notice_for("created") + "private text sentinel")
        result = write_building(host, RENDERED, inputs_for())
        self.assertIsInstance(result, Problem)
        assert isinstance(result, Problem)
        self.assertIn("exit 3", result.problem)
        self.assertNotIn("private text sentinel", result.problem + result.fix)


class MattersWriter(unittest.TestCase):
    """A pass's progress and completed figures persist independently on the matters row."""

    def test_begun_pass_changes_only_its_counter_and_only_in_permitted_states(self) -> None:
        row = matters_row()
        for clear in (False, True):
            for state in ("building", "built", "live", "failed", "retired"):
                with self.subTest(clear=clear, state=state):
                    updated = replace(matters_generation(row.embedding_space, state), counts={
                        "fill_begun": 0 if clear else 3, "fill_checked_at": 42, "unrelated": 51,
                    })
                    host = FakeHost(stdout=json.dumps(asdict(updated)))
                    result = write_fill_begun(host, RENDERED, row.gen_id, clear=clear)
                    if state in ("building", "built") or (clear and state == "live"):
                        self.assertEqual(result, updated)
                    else:
                        self.assertIsInstance(result, Problem)
                    (argv, sql), = host.calls
                    self.assertEqual(argv, worker.psql_argv(RENDERED))
                    assert sql is not None
                    self.assertEqual(sql.splitlines()[:2], [
                        worker.bind("v_name", row.gen_id), worker.bind("v_clear", str(clear).lower()),
                    ])
                    self.assertIn("SET counts = counts || jsonb_build_object('fill_begun',", sql)
                    self.assertIn(
                        "CASE WHEN :'v_clear'::boolean THEN 0 ELSE coalesce((counts->>'fill_begun')::bigint, 0) + 1 END", sql,
                    )
                    self.assertIn("WHERE gen_id = :'v_name' AND collection = 'matters'", sql)
                    self.assertIn("state IN ('building', 'built') OR (:'v_clear'::boolean AND state = 'live')", sql)
                    self.assertNotIn("fill_checked_at", sql)
                    self.assertEqual(sql.count("jsonb_build_object("), 1)
            wrong = replace(row, counts={"fill_begun": 1 if clear else 0})
            for host in (
                FakeHost(), FakeHost(code=3, stdout=json.dumps(asdict(updated))), FakeHost(error=OSError()),
                FakeHost(stdout=json.dumps(asdict(row))), FakeHost(stdout=json.dumps(asdict(wrong))),
            ):
                result = write_fill_begun(host, RENDERED, row.gen_id, clear=clear)
                assert isinstance(result, Problem), result
                self.assertTrue(result.problem)
                self.assertTrue(result.fix)
            host = FakeHost()
            self.assertIsInstance(write_fill_begun(host, RENDERED, NAME, clear=clear), Problem)
            self.assertFalse(host.calls)

    def test_insert_and_found_outcomes_bind_only_the_upload_identity(self) -> None:
        row = matters_row()
        cases: tuple[tuple[Literal["created", "found"], str], ...] = (
            ("created", "building"), ("found", "building"), ("found", "built"),
            ("found", "live"), ("found", "retired"), ("found", "failed"),
        )
        for outcome, state in cases:
            with self.subTest(outcome=outcome, state=state):
                host = FakeHost(stderr=notice_for(outcome, row.gen_id, state))
                self.assertEqual(
                    write_matters_building(host, RENDERED, matters.generation_name(SPACE), matters.inputs_hash(SPACE), SPACE),
                    BuildingOutcome(outcome, row.gen_id, state),
                )
                argv, sql = host.calls[0]
                self.assertEqual(argv, worker.psql_argv(RENDERED))
                assert sql is not None
                payload = json.loads(sql.split("\n", 1)[0].removeprefix("\\set v_payload '").removesuffix("'"))
                self.assertEqual(payload, {
                    "name": row.gen_id, "collection": row.collection,
                    "embedding_space": SPACE, "inputs_hash": row.inputs_hash,
                })
                self.assertNotIn(row.gen_id, " ".join(argv))
                self.assertIn("payload->>'collection', NULL, ARRAY[]::text[], NULL", sql)
                self.assertIn("ON CONFLICT (collection, inputs_hash) DO NOTHING", sql)
                self.assertIn("WHERE collection = payload->>'collection' AND inputs_hash = payload->>'inputs_hash'", sql)
                self.assertNotIn("UPDATE public.index_generations", sql)
                self.assertTrue(sql.endswith("COMMIT;\n"))

    def test_make_live_serializes_the_conditional_write_and_returns_the_row(self) -> None:
        building = matters_row()
        stamp = "2099-02-03T12:00:00+00:00"
        live = replace(building, state="live", lexical_built_at=stamp, dense_built_at=stamp,
                       built_at=stamp, promoted_at=stamp)
        for row in (building, live):
            with self.subTest(state=row.state):
                host = FakeHost(stdout=json.dumps(asdict(row)))
                self.assertEqual(make_matters_live(host, RENDERED, row.gen_id), row)
                self.assertEqual(len(host.calls), 1)
                argv, sql = host.calls[0]
                self.assertEqual(argv, worker.psql_argv(RENDERED))
                assert sql is not None
                self.assertTrue(sql.startswith(worker.bind("v_name", row.gen_id) + "\n"))
                self.assertNotIn(row.gen_id, " ".join(argv))
                begin = sql.index("BEGIN ISOLATION LEVEL READ COMMITTED;")
                lock = sql.index("LOCK TABLE public.index_generations IN SHARE ROW EXCLUSIVE MODE;")
                update = sql.index("UPDATE public.index_generations")
                read = sql.index("SELECT row_to_json(generation)")
                commit = sql.index("COMMIT;")
                self.assertLess(begin, lock)
                self.assertLess(lock, update)
                self.assertLess(update, read)
                self.assertLess(read, commit)
                self.assertIn("WHERE gen_id = :'v_name' AND collection = 'matters' AND state = 'building'", sql)
                self.assertIn("AND NOT EXISTS (", sql)
                self.assertIn("SELECT 1 FROM public.index_generations WHERE collection = 'matters' AND state = 'live'", sql)
                for half in ("lexical", "dense"):
                    self.assertIn(f"{half}_built_at = COALESCE({half}_built_at, now())", sql)
                self.assertIn("built_at = now(), promoted_at = now()", sql)
                self.assertNotIn("state = 'retired'", sql)

    def test_hold_binds_only_on_stdin_and_keeps_an_existing_build_unchanged(self) -> None:
        row = replace(matters_row(), counts={"indexed": 7}, bytes=1234)
        for building in (row, replace(row, dense_built_at=row.created_at)):
            host = FakeHost(stdout=json.dumps(asdict(building)))
            self.assertEqual(hold_matters(host, RENDERED, row.gen_id), building)
            (argv, sql), = host.calls
            self.assertEqual(argv, worker.psql_argv(RENDERED))
            self.assertNotIn(row.gen_id, " ".join(argv))
            assert sql is not None
            self.assertTrue(sql.startswith(worker.bind("v_name", row.gen_id) + "\n"))
            self.assertIn("WHERE gen_id = :'v_name' AND collection = 'matters'\n    FOR UPDATE", sql)
            self.assertIn("FROM target WHERE g.gen_id = target.gen_id AND target.state = 'live'", sql)
            self.assertIn("SELECT row_to_json(target) FROM target WHERE target.state = 'building'", sql)
            self.assertIn("SET state = 'building'", sql)
            for field in ("lexical_built_at", "dense_built_at", "built_at", "promoted_at", "clustered_at"):
                self.assertIn(f"{field} = NULL", sql)
            self.assertNotIn("counts =", sql)
            self.assertNotIn("bytes =", sql)

    def test_hold_refuses_absent_and_other_states_with_listing_fix(self) -> None:
        row = matters_row()
        for state, changes in (
            ("absent", {}), ("built", {}), ("retired", {"retired_at": row.created_at}),
            ("live", {}), ("failed", {"failure_reason": "store"}),
        ):
            with self.subTest(state=state):
                stdout = "" if state == "absent" else json.dumps({**asdict(row), "state": state, **changes})
                result = hold_matters(FakeHost(stdout=stdout), RENDERED, row.gen_id)
                assert isinstance(result, Problem)
                self.assertIn(report.command(f"index report {row.gen_id}"), result.fix)

    def test_hold_refuses_bad_names_replies_and_failed_commands(self) -> None:
        row = matters_row()
        for name in (NAME, "invalid/name"):
            host = FakeHost()
            self.assertIsInstance(hold_matters(host, RENDERED, name), Problem)
            self.assertEqual(host.calls, [])
        valid = json.dumps(asdict(row))
        for host in (
            FakeHost(stdout="bad json"), FakeHost(stdout=valid + "\n" + valid),
            FakeHost(stdout=json.dumps(asdict(row_for()))),
            FakeHost(stdout=json.dumps(asdict(replace(row, gen_id=matters.generation_name("fictitious-other"))))),
            FakeHost(code=3, stdout=valid, stderr="fictitious diagnostic"),
            FakeHost(code=127), FakeHost(error=FileNotFoundError()), FakeHost(error=subprocess.SubprocessError()),
        ):
            result = hold_matters(host, RENDERED, row.gen_id, command_path="apply")
            assert isinstance(result, Problem)
            self.assertIn(report.command("apply"), result.fix)
            self.assertNotIn("fictitious diagnostic", repr(result))
            self.assertEqual(len(host.calls), 1)

    def test_write_refusals_and_wrong_identity(self) -> None:
        row = matters_row()
        for name in (NAME, matters.generation_name("another-fixture-space")):
            host = FakeHost(stderr=notice_for("found", name))
            self.assertIsInstance(write_matters_building(host, RENDERED, matters.generation_name(SPACE), matters.inputs_hash(SPACE), SPACE), Problem)
        for stdout in ("", "broken", json.dumps(asdict(row_for())), json.dumps(asdict(
            replace(row, gen_id=matters.generation_name("another-fixture-space")),
        ))):
            self.assertIsInstance(make_matters_live(FakeHost(stdout=stdout), RENDERED, row.gen_id), Problem)
        for code, error in ((3, None), (127, None), (0, FileNotFoundError()), (0, subprocess.SubprocessError())):
            for operation in (
                lambda host: write_matters_building(host, RENDERED, matters.generation_name(SPACE), matters.inputs_hash(SPACE), SPACE),
                lambda host: make_matters_live(host, RENDERED, row.gen_id),
            ):
                with self.subTest(code=code, error=error):
                    host = FakeHost(code=code, error=error, stderr=notice_for("created", row.gen_id),
                                    stdout=json.dumps(asdict(row)))
                    result = operation(host)
                    self.assertIsInstance(result, Problem)
                    assert isinstance(result, Problem)
                    self.assertIn(report.command("apply"), result.fix)
                    self.assertEqual(len(host.calls), 1)

    def test_build_completion_sets_all_three_times_on_the_building_matters_row(self) -> None:
        """The build hold ends with the guarded change to built."""
        row = matters_row()
        built = replace(row, state="built", lexical_built_at=row.created_at, dense_built_at=row.created_at, built_at=row.created_at)
        host = FakeHost(stdout=json.dumps(asdict(built)))
        self.assertEqual(make_matters_built(host, RENDERED, row.gen_id), built)
        self.assertEqual(len(host.calls), 1)
        argv, sql = host.calls[0]
        self.assertEqual(argv, worker.psql_argv(RENDERED))
        assert sql is not None
        self.assertTrue(sql.startswith(worker.bind("v_name", row.gen_id)))
        self.assertIn("UPDATE public.index_generations", sql)
        self.assertIn("SET state = 'built', lexical_built_at = now(), dense_built_at = now(), built_at = now()", sql)
        # psql would print the update's command tag after the row, which the row parser refuses.
        self.assertIn("\\set QUIET on\n", sql)
        self.assertIn("WHERE gen_id = :'v_name' AND collection = 'matters' AND state = 'building'", sql)
        self.assertNotIn("promoted_at", sql)
        self.assertNotIn("counts =", sql)
        for invalid in (row, replace(built, built_at=None), replace(built, dense_built_at=None)):
            with self.subTest(invalid=invalid):
                host = FakeHost(stdout=json.dumps(asdict(invalid)))
                self.assertIsInstance(make_matters_built(host, RENDERED, row.gen_id), Problem)

    def test_fill_merges_integer_counts_with_the_database_clock_on_both_candidate_states(self) -> None:
        """One reading carries the indexed totals, store cleanup and outstanding work."""
        row = matters_row()
        counts = bindingcheck.BindingReport(
            tenants=2, whole=7, short=2, over=1, stalled=3, unbound=4, dense_unkeyed=8, lexical_unkeyed=9,
            dense_deleted=11, lexical_deleted=12, agrees=False, matters=(),
        )
        candidate = bindingcheck.CandidatePass(counts, fills=2, jobs=5, whole=False)
        figures = {
            "fill_indexed": counts.whole + counts.short + counts.over,
            "fill_whole": counts.whole, "fill_short": counts.short, "fill_over": counts.over,
            "fill_unbound": counts.unbound, "fill_dense_unkeyed": counts.dense_unkeyed,
            "fill_lexical_unkeyed": counts.lexical_unkeyed, "fill_dense_deleted": counts.dense_deleted,
            "fill_lexical_deleted": counts.lexical_deleted, "fill_asked": candidate.fills, "fill_jobs": candidate.jobs,
            "fill_failed": candidate.failed, "fill_room_refused": 0, "fill_build_busy": 0,
        }
        built = replace(row, state="built", lexical_built_at=row.created_at, dense_built_at=row.created_at, built_at=row.created_at)
        for target, reading, refused, busy in (
            (row, candidate, False, False), (built, candidate, True, False), (row, None, True, False), (row, None, False, True),
        ):
            with self.subTest(state=target.state, refused=refused, busy=busy):
                expected = figures.copy() if reading else dict.fromkeys(figures, 0)
                expected.update(fill_room_refused=int(refused), fill_build_busy=int(busy))
                written = replace(target, counts={"unrelated": 27, **expected, "fill_checked_at": 12345})
                host = FakeHost(stdout=json.dumps(asdict(written)))
                result = write_fill(host, RENDERED, row.gen_id, bindingcheck.fill_figures(reading, room_refused=refused, build_busy=busy))
                self.assertEqual(result, written)
                self.assertEqual(len(host.calls), 1)
                argv, sql = host.calls[0]
                self.assertEqual(argv, worker.psql_argv(RENDERED))
                assert sql is not None
                self.assertTrue(sql.startswith(worker.bind("v_name", row.gen_id) + "\n"))
                payload = json.loads(sql.splitlines()[1].removeprefix("\\set v_figures '").removesuffix("'"))
                self.assertEqual(payload, expected)
                self.assertTrue(all(type(value) is int for value in payload.values()))
                self.assertIn("counts = counts || :'v_figures'::jsonb", sql)
                self.assertIn("\\set QUIET on\n", sql)
                self.assertIn("'fill_checked_at', floor(extract(epoch FROM clock_timestamp()))::bigint", sql)
                self.assertIn("WHERE gen_id = :'v_name' AND collection = 'matters' AND state IN ('building', 'built')", sql)
                self.assertNotIn("SET state", sql)

    def test_candidate_writes_refuse_other_names_missing_rows_wrong_states_and_broken_psql(self) -> None:
        row = matters_row()
        for figures in ({}, {"unrelated": 1}, {"fill_whole": -1}, {"fill_whole": True}):
            host = FakeHost()
            with self.subTest(figures=figures):
                self.assertIsInstance(write_fill(host, RENDERED, row.gen_id, figures), Problem)
                self.assertFalse(host.calls)
        def refused_room(host: FakeHost, rendered_dir: PathLike, name: str) -> GenerationRow | Problem:
            return write_fill(host, rendered_dir, name, bindingcheck.fill_figures(None, room_refused=True))

        for write in (make_matters_built, refused_room):
            for name in (NAME, "invalid/name"):
                host = FakeHost()
                with self.subTest(write=write, name=name):
                    result = write(host, RENDERED, name)
                    self.assertIsInstance(result, Problem)
                    self.assertFalse(host.calls)
            for host in (
                FakeHost(), FakeHost(stdout="bad"), FakeHost(stdout=json.dumps(asdict(row_for()))),
                FakeHost(stdout=json.dumps(asdict(replace(row, state="live", promoted_at=row.created_at)))),
                FakeHost(stdout=json.dumps(asdict(replace(row, state="retired", retired_at=row.created_at)))),
                FakeHost(stdout=json.dumps(asdict(replace(row, state="failed", failure_reason="store")))),
                FakeHost(stdout=json.dumps(asdict(row))), FakeHost(code=3, stderr="fictitious diagnostic"),
                FakeHost(code=127), FakeHost(error=FileNotFoundError()),
            ):
                with self.subTest(write=write, stdout=host.stdout, code=host.code):
                    result = write(host, RENDERED, row.gen_id)
                    self.assertIsInstance(result, Problem)
                    self.assertNotIn("fictitious diagnostic", repr(result))
                    self.assertEqual(len(host.calls), 1)

    def test_retire_and_demote_accept_matters_names(self) -> None:
        name = matters_row().gen_id
        retired = RetirementOutcome(name, "building", None, "2099-02-03T12:00:00+00:00")
        self.assertEqual(retire_generation(
            FakeHost(stdout=json.dumps(asdict(retired))), RENDERED, name, command_path="index retire",
        ), retired)
        demoted = DemotionOutcome(name, "live", True, False)
        self.assertEqual(demote_generation(
            FakeHost(stdout=json.dumps(asdict(demoted))), RENDERED, name,
            lexical_short=True, dense_short=False, command_path="restore",
        ), demoted)


class Promotion(unittest.TestCase):
    """A promotion commits the new live row and all retirements together."""

    def test_outcome_and_stdin_only_payload_for_each_record_directory(self) -> None:
        retired = (
            generation_name("caselaw", "corpus-2099-01-01", SPACE),
            generation_name("caselaw", "corpus-2099-01-02", SPACE),
        )
        stamp = "2099-01-03T12:00:00+00:00"
        for directory in (RENDERED, "/fictitious-sibling-rendered"):
            for previous in ((), retired):
                with self.subTest(directory=directory, retired=previous):
                    host = FakeHost(stdout=json.dumps({"retired": previous, "promoted_at": stamp}) + "\n")
                    self.assertEqual(
                        promote_generation(host, directory, NAME, "caselaw", command_path="index promote"),
                        PromotionOutcome(previous, stamp),
                    )
                    self.assertEqual(len(host.calls), 1)
                    argv, sql = host.calls[0]
                    self.assertEqual(argv, worker.psql_argv(directory))
                    self.assertIn("gideon_worker", argv)
                    self.assertIn("ON_ERROR_STOP=1", argv)
                    assert sql is not None
                    self.assertTrue(sql.startswith(worker.bind("v_payload", json.dumps(
                        {"name": NAME, "collection": "caselaw"}, separators=(",", ":"),
                    )) + "\n"))
                    self.assertEqual(sql.count("\\set v_payload "), 1)
                    self.assertIn("\\set QUIET on\nBEGIN;", sql)
                    self.assertNotIn(NAME, " ".join(argv))
                    self.assertNotIn("caselaw", " ".join(argv))

    def test_no_row_guard_aborts_before_commit_in_the_retirement_transaction(self) -> None:
        host = FakeHost(code=3, stderr="ERROR: generation is no longer built")
        result = promote_generation(host, RENDERED, NAME, "caselaw", command_path="index promote")
        self.assertEqual(result, Problem(
            f"{NAME}: generation is no longer built; nothing was promoted or retired",
            f"Run {report.command(f'index report {NAME}')} to read its state, "
            f"then run {report.command('index promote')} again.",
        ))
        self.assertEqual(len(host.calls), 1)
        argv, sql = host.calls[0]
        self.assertIn("ON_ERROR_STOP=1", argv)
        assert sql is not None
        self.assertEqual(sql.count("BEGIN;"), 1)
        self.assertEqual(sql.count("COMMIT;"), 1)
        retirement = sql.index("SET state = 'retired', retired_at = now()")
        promotion = sql.index("SET state = 'live', promoted_at = now()")
        guard = sql.index("IF NOT FOUND THEN")
        abort = sql.index("RAISE EXCEPTION 'generation is no longer built'")
        outcome = sql.index("SELECT current_setting('gideon.promotion_outcome')::jsonb;")
        self.assertLess(sql.index("BEGIN;"), retirement)
        self.assertLess(retirement, promotion)
        self.assertLess(promotion, guard)
        self.assertLess(guard, abort)
        self.assertLess(abort, outcome)
        self.assertLess(outcome, sql.index("COMMIT;"))
        self.assertIn("WHERE collection = payload->>'collection' AND state = 'live'", sql)
        self.assertIn("AND gen_id <> payload->>'name'", sql)
        self.assertIn("RETURNING gen_id", sql)
        self.assertIn("WHERE gen_id = payload->>'name' AND state = 'built'", sql)
        self.assertIn("RETURNING promoted_at INTO promoted;\n    IF NOT FOUND THEN", sql)
        self.assertNotIn("DELETE", sql)
        self.assertTrue(sql.endswith("COMMIT;\n"))

    def test_malformed_outcomes_refuse_with_database_fix(self) -> None:
        retired = generation_name("caselaw", "corpus-2099-01-01", SPACE)
        value = {"retired": [retired], "promoted_at": "2099-01-03T12:00:00+00:00"}
        invalid_retired: tuple[object, ...] = (
            None, retired, {}, [None], [True], [{}], [""], ["invalid"],
            [retired, retired], [NAME], ["x" * 255],
        )
        invalid_timestamps: tuple[object, ...] = (None, "", True, 17, [])
        invalid: tuple[object, ...] = (
            None, [], {},
            {"retired": []}, {"promoted_at": value["promoted_at"]},
            {**value, "unexpected": "fictitious-private-diagnostic"},
            *({**value, "retired": item} for item in invalid_retired),
            *({**value, "promoted_at": item} for item in invalid_timestamps),
        )
        for stdout in ("", "broken", json.dumps(value) + "\n" + json.dumps(value), *(json.dumps(item) for item in invalid)):
            with self.subTest(stdout=stdout):
                host = FakeHost(stdout=stdout)
                self.assertEqual(
                    promote_generation(host, RENDERED, NAME, "caselaw", command_path="index promote"),
                    Problem("generation promotion returned an invalid outcome", database_fix(RENDERED, "index promote")),
                )
                self.assertEqual(len(host.calls), 1)

    def test_failed_exit_overrides_success_and_unavailable_tools_refuse_without_retry(self) -> None:
        stdout = json.dumps({"retired": [], "promoted_at": "2099-01-03T12:00:00+00:00"})
        for code, error in ((3, None), (127, None), (0, FileNotFoundError()), (0, subprocess.SubprocessError())):
            with self.subTest(code=code, error=error):
                host = FakeHost(code=code, error=error, stdout=stdout, stderr="fictitious-private-diagnostic")
                result = promote_generation(host, RENDERED, NAME, "caselaw", command_path="index promote")
                self.assertIsInstance(result, Problem)
                assert isinstance(result, Problem)
                if code == 3:
                    self.assertEqual(result.problem, "generation promotion failed (exit 3)")
                    self.assertEqual(result.fix, database_fix(RENDERED, "index promote"))
                else:
                    self.assertIn("Restore Docker Compose and psql", result.fix)
                self.assertIn(report.command("index promote"), result.fix)
                self.assertNotIn(host.stderr, result.problem + result.fix)
                self.assertEqual(len(host.calls), 1)


class DemotionWriter(unittest.TestCase):
    def test_built_and_live_demotions_bind_payload_and_clear_only_short_halves(self) -> None:
        for state in ("built", "live"):
            for lexical, dense in ((True, False), (False, True), (True, True)):
                for directory in (RENDERED, "/fictitious-ci-rendered"):
                    with self.subTest(state=state, lexical=lexical, dense=dense, directory=directory):
                        expected = DemotionOutcome(NAME, state, lexical, dense)
                        host = FakeHost(stdout=json.dumps(asdict(expected)) + "\n")
                        self.assertEqual(demote_generation(
                            host, directory, NAME, lexical_short=lexical,
                            dense_short=dense, command_path="restore",
                        ), expected)
                        self.assertEqual(len(host.calls), 1)
                        argv, sql = host.calls[0]
                        self.assertEqual(argv, worker.psql_argv(directory))
                        self.assertIn("gideon_worker", argv)
                        self.assertIn("ON_ERROR_STOP=1", argv)
                        assert sql is not None
                        payload = {"name": NAME, "lexical_short": lexical, "dense_short": dense}
                        self.assertTrue(sql.startswith(worker.bind(
                            "v_payload", json.dumps(payload, separators=(",", ":")),
                        ) + "\n"))
                        self.assertEqual(sql.count("\\set v_payload "), 1)
                        for value in (NAME, "UPDATE", "lexical_short", "dense_short"):
                            self.assertNotIn(value, " ".join(argv))
                        self.assertIn("\\set QUIET on\nBEGIN;", sql)
                        self.assertIn("current_setting('gideon.demotion_payload')::jsonb", sql)
                        self.assertIn("WHERE gen_id = payload->>'name' AND state IN ('built', 'live')", sql)
                        self.assertIn("FOR UPDATE", sql)
                        self.assertIn("SET state = 'building', built_at = NULL, promoted_at = NULL", sql)
                        for half in ("lexical", "dense"):
                            self.assertIn(
                                f"{half}_built_at = CASE WHEN (payload->>'{half}_short')::boolean\n"
                                f"            THEN NULL ELSE generation.{half}_built_at END", sql,
                            )
                        self.assertIn("RETURNING generation.gen_id, previous.state INTO demoted, previous_state", sql)
                        self.assertIn("SELECT current_setting('gideon.demotion_outcome')::jsonb;", sql)
                        for untouched in (
                            "counts", "bytes", "lockfiles", "clustered_at", "retired_at",
                            "cluster_treatment", "generation_documents", "embedding_ledger", "DELETE",
                        ):
                            self.assertNotIn(untouched, sql)
                        self.assertTrue(sql.endswith("COMMIT;\n"))

    def test_neither_half_short_refuses_before_a_statement(self) -> None:
        host = FakeHost()
        result = demote_generation(
            host, RENDERED, NAME, lexical_short=False, dense_short=False, command_path="restore",
        )
        assert isinstance(result, Problem)
        self.assertIn("at least one short build half", result.problem)
        self.assertIn(report.command(f"index report {NAME}"), result.fix)
        self.assertIn(report.command("restore"), result.fix)
        self.assertEqual(host.calls, [])

    def test_no_row_updated_refuses_with_report_and_restore_fix(self) -> None:
        host = FakeHost(code=3, stderr="ERROR: generation is no longer built or live")
        result = demote_generation(
            host, RENDERED, NAME, lexical_short=True, dense_short=False, command_path="restore",
        )
        self.assertEqual(result, Problem(
            f"{NAME}: generation is no longer built or live; nothing was demoted",
            f"Run {report.command(f'index report {NAME}')} to read its state, "
            f"then run {report.command('restore')} again.",
        ))
        self.assertEqual(len(host.calls), 1)
        sql = host.calls[0][1] or ""
        guard = sql.index("IF NOT FOUND THEN")
        abort = sql.index("RAISE EXCEPTION 'generation is no longer built or live'")
        outcome = sql.index("SELECT current_setting('gideon.demotion_outcome')::jsonb;")
        self.assertLess(sql.index("RETURNING generation.gen_id, previous.state"), guard)
        self.assertLess(guard, abort)
        self.assertLess(abort, outcome)
        self.assertLess(outcome, sql.index("COMMIT;"))

    def test_invalid_outcomes_refuse_with_database_fix(self) -> None:
        valid = asdict(DemotionOutcome(NAME, "live", True, False))
        invalid_states: tuple[object, ...] = ("building", "retired", "failed", None, [])
        invalid: tuple[object, ...] = (
            None, [], {},
            *({key: value for key, value in valid.items() if key != missing} for missing in valid),
            {**valid, "unexpected": "fictitious diagnostic"},
            {**valid, "name": "fictitious-other-name"}, {**valid, "name": None},
            *({**valid, "previous_state": state} for state in invalid_states),
            *({**valid, "lexical_cleared": value} for value in (None, 1, "true", False)),
            *({**valid, "dense_cleared": value} for value in (None, 0, "false", True)),
        )
        for stdout in ("", "broken", json.dumps(valid) + "\n" + json.dumps(valid),
                       *(json.dumps(value) for value in invalid)):
            with self.subTest(stdout=stdout):
                host = FakeHost(stdout=stdout)
                self.assertEqual(demote_generation(
                    host, RENDERED, NAME, lexical_short=True, dense_short=False, command_path="restore",
                ), Problem("generation demotion returned an invalid outcome", database_fix(RENDERED, "restore")))
                self.assertEqual(len(host.calls), 1)

    def test_failed_exit_overrides_success_and_unavailable_tools_refuse_without_retry(self) -> None:
        stdout = json.dumps(asdict(DemotionOutcome(NAME, "built", True, False)))
        for code, error in ((3, None), (127, None), (0, FileNotFoundError()), (0, subprocess.SubprocessError())):
            with self.subTest(code=code, error=error):
                host = FakeHost(code=code, error=error, stdout=stdout, stderr="fictitious-private-diagnostic")
                result = demote_generation(
                    host, RENDERED, NAME, lexical_short=True, dense_short=False, command_path="restore",
                )
                assert isinstance(result, Problem)
                if code == 3:
                    self.assertEqual(result.problem, "generation demotion failed (exit 3)")
                    self.assertEqual(result.fix, database_fix(RENDERED, "restore"))
                else:
                    self.assertIn("Restore Docker Compose and psql", result.fix)
                self.assertIn(report.command("restore"), result.fix)
                self.assertNotIn(host.stderr, result.problem + result.fix)
                self.assertEqual(len(host.calls), 1)


class RetirementWriter(unittest.TestCase):
    def test_each_previous_state_and_reason_with_stdin_only_payload(self) -> None:
        stamp = "2099-01-03T12:00:00+00:00"
        previous = (
            ("building", None), ("built", None),
            *(("failed", reason) for reason in sorted(GENERATION_FAILURE_REASONS)),
        )
        for state, reason in previous:
            for directory in (RENDERED, "/fictitious-ci-rendered"):
                with self.subTest(state=state, reason=reason, directory=directory):
                    expected = RetirementOutcome(NAME, state, reason, stamp)
                    host = FakeHost(stdout=json.dumps(asdict(expected)) + "\n")
                    self.assertEqual(retire_generation(
                        host, directory, NAME, command_path=f"index retire {NAME}",
                    ), expected)
                    self.assertEqual(len(host.calls), 1)
                    argv, sql = host.calls[0]
                    self.assertEqual(argv, worker.psql_argv(directory))
                    self.assertIn("gideon_worker", argv)
                    self.assertIn("ON_ERROR_STOP=1", argv)
                    assert sql is not None
                    self.assertTrue(sql.startswith(worker.bind(
                        "v_payload", json.dumps({"name": NAME}, separators=(",", ":")),
                    ) + "\n"))
                    self.assertEqual(sql.count("\\set v_payload "), 1)
                    for value in (NAME, "UPDATE", "v_payload", "retired_at"):
                        self.assertNotIn(value, " ".join(argv))
                    self.assertIn("\\set QUIET on\nBEGIN;", sql)
                    self.assertIn("current_setting('gideon.retirement_payload')::jsonb", sql)
                    self.assertIn("SELECT gen_id, state, failure_reason FROM public.index_generations", sql)
                    self.assertIn("WHERE gen_id = payload->>'name' AND state IN ('building', 'built', 'failed')", sql)
                    self.assertIn("FOR UPDATE", sql)
                    self.assertEqual(sql.count("UPDATE public.index_generations"), 1)
                    self.assertIn(
                        "SET state = 'retired', retired_at = now(), failure_reason = NULL\n"
                        "    FROM previous", sql,
                    )
                    self.assertIn("WHERE generation.gen_id = previous.gen_id", sql)
                    self.assertIn("AND generation.state IN ('building', 'built', 'failed')", sql)
                    self.assertIn(
                        "RETURNING generation.gen_id, previous.state, previous.failure_reason, generation.retired_at",
                        sql,
                    )
                    self.assertIn("'failure_reason', previous_reason, 'retired_at', retired_time", sql)
                    for untouched in (
                        "counts", "bytes", "lockfiles", "built_at", "promoted_at", "clustered_at",
                        "cluster_treatment", "generation_documents", "embedding_ledger", "DELETE",
                    ):
                        self.assertNotIn(untouched, sql)
                    self.assertTrue(sql.endswith("COMMIT;\n"))

    def test_no_row_updated_aborts_and_refuses_with_report_and_retry_fix(self) -> None:
        command_path = f"index retire {NAME}"
        host = FakeHost(code=3, stderr="ERROR: generation is no longer building, built, or failed")
        self.assertEqual(retire_generation(host, RENDERED, NAME, command_path=command_path), Problem(
            f"{NAME}: generation is no longer building, built, or failed; nothing was retired",
            f"Run {report.command(f'index report {NAME}')} to read its state, "
            f"then run {report.command(command_path)} again.",
        ))
        self.assertEqual(len(host.calls), 1)
        argv, sql = host.calls[0]
        self.assertIn("ON_ERROR_STOP=1", argv)
        assert sql is not None
        self.assertEqual(sql.count("BEGIN;"), 1)
        self.assertEqual(sql.count("COMMIT;"), 1)
        guard = sql.index("IF NOT FOUND THEN")
        abort = sql.index("RAISE EXCEPTION 'generation is no longer building, built, or failed'")
        outcome = sql.index("SELECT current_setting('gideon.retirement_outcome')::jsonb;")
        self.assertLess(sql.index("BEGIN;"), sql.index("FOR UPDATE"))
        self.assertLess(sql.index("FOR UPDATE"), sql.index("UPDATE public.index_generations"))
        self.assertLess(sql.index("RETURNING generation.gen_id, previous.state"), guard)
        self.assertLess(guard, abort)
        self.assertLess(abort, outcome)
        self.assertLess(outcome, sql.index("COMMIT;"))

    def test_invalid_outcomes_refuse_with_database_fix(self) -> None:
        valid = asdict(RetirementOutcome(NAME, "built", None, "2099-01-03T12:00:00+00:00"))
        invalid_names: tuple[object, ...] = ("fictitious-other-name", None, True, [], {})
        invalid_states: tuple[object, ...] = ("live", "retired", "unknown", None, True, [], {})
        invalid_reasons: tuple[object, ...] = ("", "fictitious-reason", True, 17, [], {})
        invalid_timestamps: tuple[object, ...] = (None, "", True, 17, [], {})
        invalid: tuple[object, ...] = (
            None, [], {},
            *({key: value for key, value in valid.items() if key != missing} for missing in valid),
            {**valid, "unexpected": "fictitious diagnostic"},
            *({**valid, "name": name} for name in invalid_names),
            *({**valid, "previous_state": state} for state in invalid_states),
            {**valid, "previous_state": "failed"},
            *({**valid, "previous_state": "failed", "failure_reason": reason} for reason in invalid_reasons),
            *({**valid, "previous_state": state, "failure_reason": reason}
              for state in ("building", "built") for reason in sorted(GENERATION_FAILURE_REASONS)),
            *({**valid, "retired_at": stamp} for stamp in invalid_timestamps),
        )
        for stdout in ("", "broken", json.dumps(valid) + "\n" + json.dumps(valid),
                       *(json.dumps(value) for value in invalid)):
            with self.subTest(stdout=stdout):
                host = FakeHost(stdout=stdout)
                self.assertEqual(retire_generation(
                    host, RENDERED, NAME, command_path="index retire",
                ), Problem("generation retirement returned an invalid outcome", database_fix(RENDERED, "index retire")))
                self.assertEqual(len(host.calls), 1)

    def test_failed_exit_overrides_success_and_unavailable_tools_refuse_without_retry(self) -> None:
        stdout = json.dumps(asdict(RetirementOutcome(NAME, "built", None, "2099-01-03T12:00:00+00:00")))
        for code, error in ((3, None), (127, None), (0, FileNotFoundError()), (0, subprocess.SubprocessError())):
            with self.subTest(code=code, error=error):
                host = FakeHost(code=code, error=error, stdout=stdout, stderr="fictitious-private-diagnostic")
                result = retire_generation(host, RENDERED, NAME, command_path="index retire")
                assert isinstance(result, Problem)
                if code == 3:
                    self.assertEqual(result.problem, "generation retirement failed (exit 3)")
                    self.assertEqual(result.fix, database_fix(RENDERED, "index retire"))
                else:
                    self.assertIn("Restore Docker Compose and psql", result.fix)
                self.assertIn(report.command("index retire"), result.fix)
                self.assertNotIn(host.stderr, result.problem + result.fix)
                self.assertEqual(len(host.calls), 1)


class Reader(unittest.TestCase):
    def test_upload_identity_and_nullable_pair_are_coupled_to_collection(self) -> None:
        row = matters_row()
        corpus = row_for()
        self.assertEqual(
            read_generation(FakeHost(stdout=json.dumps(asdict(row))), RENDERED, row.gen_id), row,
        )
        for invalid in (
            replace(row, corpus_lockfile=LABEL), replace(row, pipeline=PIPELINE_VERSION),
            replace(row, lockfiles=(LABEL,)), replace(row, gen_id=NAME),
            replace(row, collection=corpus.collection),
            replace(corpus, corpus_lockfile=None), replace(corpus, pipeline=None),
            replace(corpus, corpus_lockfile=None, pipeline=None, lockfiles=()),
            replace(corpus, gen_id=row.gen_id), replace(corpus, collection="unknown"),
        ):
            with self.subTest(row=invalid):
                host = FakeHost(stdout=json.dumps(asdict(invalid)))
                self.assertIsInstance(read_generation(host, RENDERED, invalid.gen_id), Problem)

    def test_reads_by_inputs_with_both_values_bound_on_stdin(self) -> None:
        row = row_for()
        host = FakeHost(stdout=json.dumps(asdict(row)) + "\n")
        self.assertEqual(read_generation_by_inputs(
            host, RENDERED, row.collection, row.inputs_hash, command_path="corpus install",
        ), row)
        self.assertEqual(len(host.calls), 1)
        argv, sql = host.calls[0]
        self.assertEqual(argv, worker.psql_argv(RENDERED))
        for value in (row.collection, row.inputs_hash):
            self.assertNotIn(value, " ".join(argv))
        assert sql is not None
        self.assertIn(worker.bind("v_collection", row.collection), sql)
        self.assertIn(worker.bind("v_inputs_hash", row.inputs_hash), sql)
        self.assertIn("row_to_json(generation)", sql)
        self.assertIn("WHERE collection = :'v_collection' AND inputs_hash = :'v_inputs_hash'", sql)

    def test_absent_row_by_inputs_is_none(self) -> None:
        row = row_for()
        self.assertIsNone(read_generation_by_inputs(
            FakeHost(stdout="\n"), RENDERED, row.collection, row.inputs_hash,
        ))

    def test_foreign_or_malformed_rows_by_inputs_refuse(self) -> None:
        row = row_for()
        for stdout in (
            "broken", "[]", json.dumps(asdict(row)) * 2,
            json.dumps({**asdict(row), "collection": "fictitious-collection"}),
            json.dumps({**asdict(row), "inputs_hash": "b" * 64}),
            json.dumps({**asdict(row), "state": "unknown"}),
        ):
            with self.subTest(stdout=stdout):
                result = read_generation_by_inputs(
                    FakeHost(stdout=stdout), RENDERED, row.collection, row.inputs_hash,
                    command_path="corpus install",
                )
                self.assertIsInstance(result, Problem)
                assert isinstance(result, Problem)
                self.assertEqual(result.problem, "generation record row is invalid")
                self.assertIn(stack.logs_fix(RENDERED, "postgres"), result.fix)
                self.assertIn(report.command("corpus install"), result.fix)

    def test_failed_read_by_inputs_overrides_valid_stdout(self) -> None:
        row = row_for()
        host = FakeHost(code=3, stdout=json.dumps(asdict(row)), stderr="private text sentinel")
        result = read_generation_by_inputs(
            host, RENDERED, row.collection, row.inputs_hash, command_path="corpus install",
        )
        self.assertIsInstance(result, Problem)
        assert isinstance(result, Problem)
        self.assertIn("exit 3", result.problem)
        self.assertIn(report.command("corpus install"), result.fix)
        self.assertNotIn("private text sentinel", result.problem + result.fix)
        self.assertEqual(len(host.calls), 1)

    def test_reads_every_column_with_the_name_bound_on_stdin(self) -> None:
        row = row_for()
        host = FakeHost(stdout=json.dumps(asdict(row)) + "\n")
        self.assertEqual(read_generation(host, RENDERED, NAME), row)
        argv, sql = host.calls[0]
        self.assertEqual(argv, worker.psql_argv(RENDERED))
        self.assertNotIn(NAME, " ".join(argv))
        assert sql is not None
        self.assertIn(worker.bind("v_name", NAME), sql)
        self.assertIn("WHERE gen_id = :'v_name'", sql)
        self.assertIn("row_to_json(generation)", sql)

    def test_absent_row_is_none(self) -> None:
        self.assertIsNone(read_generation(FakeHost(stdout="\n"), RENDERED, NAME))

    def test_clustering_timestamp_is_independent_of_the_half_build_timestamps(self) -> None:
        for stamp in (None, "2099-01-03T11:30:00+00:00"):
            with self.subTest(clustered_at=stamp):
                row = replace(row_for(), clustered_at=stamp, lexical_built_at=None)
                self.assertEqual(
                    read_generation(FakeHost(stdout=json.dumps(asdict(row))), RENDERED, NAME), row,
                )

    def test_each_generation_failure_reason_parses(self) -> None:
        for reason in GENERATION_FAILURE_REASONS:
            with self.subTest(reason=reason):
                row = replace(row_for(), state="failed", failure_reason=reason)
                host = FakeHost(stdout=json.dumps(asdict(row)))
                self.assertEqual(read_generation(host, RENDERED, NAME), row)

    def test_failed_generation_and_completed_lifecycles_parse(self) -> None:
        row = row_for()
        stamp = row.lexical_built_at
        for variant in (
            replace(row, state="failed", failure_reason="store"),
            replace(row, state="built", dense_built_at=stamp, built_at=stamp),
            replace(row, state="live", dense_built_at=stamp, built_at=stamp, promoted_at=stamp),
            replace(row, state="retired", dense_built_at=stamp, built_at=stamp, promoted_at=stamp, retired_at=stamp),
        ):
            with self.subTest(state=variant.state):
                self.assertEqual(read_generation(FakeHost(stdout=json.dumps(asdict(variant))), RENDERED, NAME), variant)

    def test_malformed_rows_refuse_with_a_fix(self) -> None:
        row = asdict(row_for())
        variants = [
            {**row, "gen_id": "another-name"}, {**row, "state": "unknown"},
            {**row, "bytes": True}, {**row, "bytes": -1},
            {**row, "counts": {"indexed": True}}, {**row, "counts": {"indexed": -1}},
            {**row, "counts": []}, {**row, "lockfiles": []},
            {**row, "lockfiles": ["corpus-2099-04-01"]},
            {**row, "created_at": None}, {**row, "failure_reason": "store"},
            {**row, "clustered_at": True}, {**row, "clustered_at": 42},
            {**row, "clustered_at": []},
            {**row, "state": "failed"}, {**row, "state": "failed", "failure_reason": "unknown"},
            {**row, "built_at": row["lexical_built_at"]},
            {**row, "dense_built_at": row["lexical_built_at"]},
            {**row, "promoted_at": row["lexical_built_at"]},
            {**row, "state": "retired"}, {**row, "retired_at": row["lexical_built_at"]},
            {key: value for key, value in row.items() if key != "bytes"},
            {key: value for key, value in row.items() if key != "clustered_at"},
            {**row, "unexpected": 1},
        ]
        for stdout in ("broken", "[]", *(json.dumps(item) for item in variants), json.dumps(row) * 2):
            with self.subTest(stdout=stdout):
                result = read_generation(FakeHost(stdout=stdout), RENDERED, NAME)
                self.assertIsInstance(result, Problem)
                assert isinstance(result, Problem)
                self.assertEqual(result.problem, "generation record row is invalid")
                self.assertIn(stack.logs_fix(RENDERED, "postgres"), result.fix)


class GenerationsReader(unittest.TestCase):
    """List the record's generations without changing their order or state."""

    def test_rows_in_reader_order_and_one_unbound_statement_on_stdin(self) -> None:
        first = replace(row_for(), corpus_lockfile="corpus-2099-02-03",
                        lockfiles=("corpus-2099-02-03",),
                        gen_id=generation_name("caselaw", "corpus-2099-02-03", SPACE))
        rows = (first, row_for(), matters_row())
        host = FakeHost(stdout="".join(json.dumps(asdict(row)) + "\n" for row in rows))
        self.assertEqual(read_generations(host, RENDERED, command_path="index report"), rows)
        self.assertEqual(host.calls, [(worker.psql_argv(RENDERED),
            "SELECT row_to_json(generation) FROM public.index_generations AS generation "
            "ORDER BY collection, created_at, gen_id;\n")])
        argv, sql = host.calls[0]
        self.assertNotIn("SELECT", " ".join(argv))
        self.assertNotIn("\\set", sql or "")

    def test_empty_table_is_an_empty_tuple(self) -> None:
        self.assertEqual(read_generations(FakeHost(), RENDERED, command_path="index report"), ())

    def test_any_unreadable_or_invalid_line_refuses_the_whole_read(self) -> None:
        valid = json.dumps(asdict(row_for())) + "\n"
        for invalid in ("broken", "[]", "{}", "", json.dumps(asdict(replace(row_for(), bytes=-1)))):
            with self.subTest(invalid=invalid):
                host = FakeHost(stdout=valid + invalid + "\n")
                self.assertEqual(
                    read_generations(host, RENDERED, command_path="index report"),
                    Problem("generation record row is invalid", database_fix(RENDERED, "index report")),
                )
                self.assertEqual(len(host.calls), 1)

    def test_nonzero_exit_refuses_even_when_stdout_holds_a_valid_row(self) -> None:
        host = FakeHost(code=3, stdout=json.dumps(asdict(row_for())), stderr="private text sentinel")
        self.assertEqual(
            read_generations(host, RENDERED, command_path="index report"),
            Problem("generation record read failed (exit 3)", database_fix(RENDERED, "index report")),
        )
        self.assertEqual(len(host.calls), 1)

    def test_unavailable_command_refuses_with_a_fix_without_retry(self) -> None:
        for code, error in ((127, None), (0, FileNotFoundError()), (0, subprocess.SubprocessError())):
            with self.subTest(code=code, error=error):
                host = FakeHost(code=code, error=error)
                result = read_generations(host, RENDERED, command_path="index report")
                self.assertIsInstance(result, Problem)
                assert isinstance(result, Problem)
                self.assertIn("Restore Docker Compose and psql", result.fix)
                self.assertIn(report.command("index report"), result.fix)
                self.assertEqual(len(host.calls), 1)


class PromotedReader(unittest.TestCase):
    def test_reads_an_empty_array_or_multiple_live_rows_on_stdin(self) -> None:
        rows = (
            PromotedRow(NAME, "caselaw", 4096),
            PromotedRow(generation_name("caselaw", "corpus-2099-02-03", SPACE), "caselaw", 8192),
        )
        for expected in ((), rows):
            with self.subTest(rows=expected):
                host = FakeHost(stdout=json.dumps([asdict(row) for row in expected]))
                self.assertEqual(read_promoted(host, RENDERED, command_path="preflight"), expected)
                self.assertEqual(len(host.calls), 1)
                argv, sql = host.calls[0]
                self.assertEqual(argv, worker.psql_argv(RENDERED))
                self.assertNotIn("SELECT", " ".join(argv))
                assert sql is not None
                self.assertIn("SELECT gen_id, collection, bytes FROM public.index_generations", sql)
                self.assertIn("WHERE state = 'live'", sql)
                self.assertIn("json_agg(promoted ORDER BY gen_id)", sql)
                self.assertIn("'[]'::json", sql)

    def test_malformed_array_or_row_refuses_the_whole_read(self) -> None:
        valid = asdict(PromotedRow(NAME, "caselaw", 4096))
        invalid_rows: tuple[object, ...] = (
            None, [], {}, {**valid, "bytes": True}, {**valid, "bytes": -1},
            {**valid, "bytes": "4096"}, {**valid, "collection": None},
            {**valid, "gen_id": 3}, {**valid, "gen_id": ""},
            {key: value for key, value in valid.items() if key != "bytes"},
            {**valid, "unexpected": 1},
        )
        for stdout in ("", "broken", "{}", "null", *(json.dumps([valid, row]) for row in invalid_rows)):
            with self.subTest(stdout=stdout):
                self.assertEqual(
                    read_promoted(FakeHost(stdout=stdout), RENDERED, command_path="preflight"),
                    Problem("promoted generation rows are invalid", database_fix(RENDERED, "preflight")),
                )

    def test_failed_exit_overrides_a_valid_array(self) -> None:
        host = FakeHost(code=3, stdout="[]", stderr="private text sentinel")
        self.assertEqual(
            read_promoted(host, RENDERED, command_path="preflight"),
            Problem("promoted generation read failed (exit 3)", database_fix(RENDERED, "preflight")),
        )
        self.assertEqual(len(host.calls), 1)


class FootprintWriter(unittest.TestCase):
    def test_measured_half_is_bound_and_both_halves_are_returned(self) -> None:
        expected = {"lexical_bytes": 4096, "dense_bytes": 8192, "bytes": 12288}
        host = FakeHost(stdout=json.dumps(expected))
        self.assertEqual(
            write_footprint(host, RENDERED, NAME, expected["dense_bytes"], command_path="index build"),
            expected,
        )
        self.assertEqual(len(host.calls), 1)
        argv, sql = host.calls[0]
        self.assertEqual(argv, worker.psql_argv(RENDERED))
        assert sql is not None
        self.assertIn(worker.bind("v_name", NAME), sql)
        self.assertIn(worker.bind("v_dense_bytes", str(expected["dense_bytes"])), sql)
        for value in (NAME, str(expected["dense_bytes"]), "UPDATE"):
            self.assertNotIn(value, " ".join(argv))
        self.assertIn("WHERE gen_id = :'v_name'", sql)
        self.assertIn("SET counts = counts || jsonb_build_object(", sql)
        self.assertIn("'dense_bytes', :'v_dense_bytes'::bigint", sql)
        self.assertIn("+ :'v_dense_bytes'::bigint", sql)
        self.assertIn("RETURNING counts, bytes", sql)
        self.assertIn("SELECT jsonb_build_object(", sql)
        self.assertTrue(sql.endswith(") FROM written;\n"))

    def test_older_rows_backfill_the_lexical_half_and_existing_zero_is_kept(self) -> None:
        for lexical in (0, row_for().bytes):
            with self.subTest(lexical=lexical):
                expected = {"lexical_bytes": lexical, "dense_bytes": 7, "bytes": lexical + 7}
                host = FakeHost(stdout=json.dumps(expected))
                self.assertEqual(write_footprint(host, RENDERED, NAME, 7, command_path="index build"), expected)
                sql = " ".join((host.calls[0][1] or "").split())
                # Presence distinguishes a measured zero from an older row's absent key.
                fallback = "CASE WHEN counts ? 'lexical_bytes' THEN (counts->>'lexical_bytes')::bigint ELSE bytes END"
                self.assertIn(f"'lexical_bytes', {fallback}", sql)
                self.assertIn(f"bytes = {fallback} + :'v_dense_bytes'::bigint", sql)

    def test_missing_malformed_or_inconsistent_results_refuse(self) -> None:
        valid = {"lexical_bytes": 3, "dense_bytes": 7, "bytes": 10}
        invalid: tuple[object, ...] = (
            [], None, {}, {**valid, "bytes": 11}, {**valid, "dense_bytes": 6, "bytes": 9},
            {**valid, "lexical_bytes": -1, "bytes": 6}, {**valid, "bytes": True},
            {**valid, "lexical_bytes": "3"}, {**valid, "unexpected": 1},
        )
        for stdout in ("", "broken", *(json.dumps(value) for value in invalid)):
            with self.subTest(stdout=stdout):
                self.assertEqual(
                    write_footprint(FakeHost(stdout=stdout), RENDERED, NAME, 7, command_path="index build"),
                    Problem("generation footprint write returned invalid byte counts", database_fix(RENDERED, "index build")),
                )

    def test_failed_exit_overrides_valid_byte_counts(self) -> None:
        host = FakeHost(code=3, stdout=json.dumps({"lexical_bytes": 3, "dense_bytes": 7, "bytes": 10}),
                        stderr="private text sentinel")
        self.assertEqual(
            write_footprint(host, RENDERED, NAME, 7, command_path="index build"),
            Problem("generation footprint write failed (exit 3)", database_fix(RENDERED, "index build")),
        )
        self.assertEqual(len(host.calls), 1)


class Commands(unittest.TestCase):
    def test_unavailable_tools_and_nonzero_reads_refuse_without_retry(self) -> None:
        for operation in (
            lambda host: read_generation(host, RENDERED, NAME),
            lambda host: read_generation_by_inputs(
                host, RENDERED, inputs_for().collection, inputs_for().inputs_hash,
            ),
            lambda host: write_building(host, RENDERED, inputs_for()),
            lambda host: read_promoted(host, RENDERED, command_path="index build"),
            lambda host: write_footprint(host, RENDERED, NAME, 7, command_path="index build"),
        ):
            for code, error in ((127, None), (0, FileNotFoundError()), (0, subprocess.SubprocessError())):
                with self.subTest(code=code, error=error):
                    host = FakeHost(code=code, error=error)
                    result = operation(host)
                    self.assertIsInstance(result, Problem)
                    assert isinstance(result, Problem)
                    self.assertIn("Restore Docker Compose and psql", result.fix)
                    self.assertIn(report.command("index build"), result.fix)
                    self.assertEqual(len(host.calls), 1)
        result = read_generation(FakeHost(code=1, stdout=json.dumps(asdict(row_for()))), RENDERED, NAME)
        self.assertIsInstance(result, Problem)
        assert isinstance(result, Problem)
        self.assertIn("exit 1", result.problem)

    def test_fixes_follow_the_installed_command_form(self) -> None:
        report.set_installed_form(True)
        self.addCleanup(report.set_installed_form, False)
        result = read_generation(FakeHost(code=1), RENDERED, NAME)
        self.assertIsInstance(result, Problem)
        assert isinstance(result, Problem)
        self.assertIn("gideon index build", result.fix)
        self.assertNotIn("python3", result.fix)


class ManifestReader(unittest.TestCase):
    def test_requested_ids_and_generation_are_bound_on_stdin_and_return_hashes(self) -> None:
        hashes = {"example:opinion:17": "b" * 64, "example:opinion:29": "c" * 64}
        host = FakeHost(stdout="\n".join(
            json.dumps({"source_id": identifier, "canonical_text_sha256": digest})
            for identifier, digest in hashes.items()
        ))

        self.assertEqual(read_manifest(host, RENDERED, NAME, tuple(hashes), "index build caselaw --sample"), hashes)

        self.assertEqual(len(host.calls), 1)
        argv, sql = host.calls[0]
        self.assertEqual(argv, worker.psql_argv(RENDERED))
        assert sql is not None
        self.assertIn(worker.bind("v_name", NAME), sql)
        self.assertIn(worker.bind("v_source_ids", json.dumps(list(hashes), separators=(",", ":"))), sql)
        for value in (NAME, *hashes, *hashes.values()):
            self.assertNotIn(value, " ".join(argv))

    def test_missing_requested_documents_are_omitted(self) -> None:
        self.assertEqual(read_manifest(FakeHost(), RENDERED, NAME, ("example:opinion:17",), "index build"), {})

    def test_invalid_manifest_rows_refuse_without_returning_partial_hashes(self) -> None:
        row = {"source_id": "example:opinion:17", "canonical_text_sha256": "b" * 64}
        variants: tuple[object, ...] = (
            {**row, "source_id": "example:opinion:29"},
            {**row, "source_id": "Invalid identifier"},
            {**row, "source_id": None},
            {**row, "canonical_text_sha256": "B" * 64},
            {**row, "canonical_text_sha256": "b" * 63},
            {**row, "canonical_text_sha256": None},
            {"source_id": row["source_id"]},
            {**row, "unexpected": "value"}, [], None,
        )
        for stdout in ("Invalid JSON", json.dumps(row) + "\n" + json.dumps(row), *(json.dumps(value) for value in variants)):
            with self.subTest(stdout=stdout):
                host = FakeHost(stdout=stdout)
                result = read_manifest(host, RENDERED, NAME, (str(row["source_id"]),), "index build caselaw --sample")
                self.assertIsInstance(result, Problem)
                assert isinstance(result, Problem)
                self.assertEqual(result.problem, "generation manifest row is invalid")
                self.assertIn(stack.logs_fix(RENDERED, "postgres"), result.fix)
                self.assertIn(report.command("index build caselaw --sample"), result.fix)
                self.assertEqual(len(host.calls), 1)

    def test_failed_read_and_unavailable_tools_refuse_without_retry(self) -> None:
        for code, error in ((3, None), (127, None), (0, FileNotFoundError()), (0, subprocess.SubprocessError())):
            with self.subTest(code=code, error=error):
                host = FakeHost(code=code, error=error, stderr="Private database diagnostics")
                result = read_manifest(host, RENDERED, NAME, ("example:opinion:17",), "index build caselaw --sample")
                self.assertIsInstance(result, Problem)
                assert isinstance(result, Problem)
                if code == 3:
                    self.assertIn("exit 3", result.problem)
                    self.assertIn(stack.logs_fix(RENDERED, "postgres"), result.fix)
                else:
                    self.assertIn("Restore Docker Compose and psql", result.fix)
                self.assertNotIn(host.stderr, result.problem + result.fix)
                self.assertIn(report.command("index build caselaw --sample"), result.fix)
                self.assertEqual(len(host.calls), 1)


class CitedOpinionsReader(unittest.TestCase):
    def test_query_joins_documents_and_returns_sorted_opinions_for_each_cluster(self) -> None:
        clusters = (901, 902, 903)
        rows = [
            {"cluster_id": clusters[1], "opinion_id": 17, "source": "fictitious-a"},
            {"cluster_id": clusters[0], "opinion_id": 29, "source": "fictitious-z"},
            {"cluster_id": clusters[0], "opinion_id": 31, "source": "fictitious-a"},
        ]
        host = FakeHost(stdout="\n".join(json.dumps(row) for row in rows))
        production = "/fictitious-production-rendered"

        self.assertEqual(read_cited_opinions(host, production, clusters, "index build caselaw --sample"), {
            clusters[0]: ("fictitious-a:opinion:31", "fictitious-z:opinion:29"),
            clusters[1]: ("fictitious-a:opinion:17",),
        })
        [(argv, sql)] = host.calls
        self.assertEqual(argv, worker.psql_argv(production))
        assert sql is not None
        self.assertEqual(sql.splitlines()[0], worker.bind(
            "v_cluster_ids", json.dumps(clusters, separators=(",", ":")),
        ))
        self.assertIn("SELECT o.cluster_id, o.opinion_id, d.source", sql)
        self.assertIn("FROM public.opinions AS o", sql)
        self.assertIn("JOIN public.documents AS d ON d.doc_id = o.doc_id", sql)
        self.assertIn("WHERE o.cluster_id IN (", sql)
        self.assertIn("jsonb_array_elements_text(:'v_cluster_ids'::jsonb)", sql)
        self.assertNotIn("v_cluster_ids", " ".join(argv))
        for cluster in clusters:
            self.assertNotIn(str(cluster), " ".join(argv))

    def test_empty_cluster_list_runs_no_query_and_empty_reply_returns_no_clusters(self) -> None:
        host = FakeHost()
        self.assertEqual(read_cited_opinions(host, RENDERED, (), "index build"), {})
        self.assertEqual(host.calls, [])
        self.assertEqual(read_cited_opinions(host, RENDERED, (901,), "index build"), {})
        self.assertEqual(len(host.calls), 1)

    def test_invalid_or_repeated_rows_refuse_the_whole_read(self) -> None:
        row = {"cluster_id": 901, "opinion_id": 17, "source": "fictitious-source"}
        next_row = {**row, "opinion_id": 29}
        invalid_rows: tuple[object, ...] = (
            [], {"cluster_id": 901}, {**next_row, "unexpected": "fictitious"},
            {**next_row, "cluster_id": 903}, {**next_row, "cluster_id": "901"},
            {**next_row, "opinion_id": True}, {**next_row, "opinion_id": 29.0},
            {**next_row, "source": None}, {**next_row, "source": ""},
            {**next_row, "source": "FICTITIOUS PRIVATE SENTINEL"},
            {**next_row, "source": "a" * SOURCE_ID_MAX_LENGTH},
            row, {**row, "cluster_id": 902, "source": "fictitious-other"},
        )
        command = "index build caselaw --sample"
        for line in ("FICTITIOUS INVALID JSON", *(json.dumps(value) for value in invalid_rows)):
            with self.subTest(line=line):
                host = FakeHost(stdout=f"{json.dumps(row)}\n{line}")
                result = read_cited_opinions(host, RENDERED, (901, 902), command)
                self.assertEqual(result, Problem("cited opinion row is invalid", database_fix(RENDERED, command)))
                self.assertEqual(len(host.calls), 1)

    def test_nonzero_exit_and_unavailable_tools_refuse_without_retry(self) -> None:
        command = "index build caselaw --sample"
        for code, error in ((3, None), (127, None), (0, FileNotFoundError()), (0, subprocess.SubprocessError())):
            with self.subTest(code=code, error=error):
                host = FakeHost(code=code, error=error, stdout="Fictitious database output",
                                stderr="Fictitious database diagnostics")
                result = read_cited_opinions(host, RENDERED, (901,), command)
                assert isinstance(result, Problem)
                if code == 3:
                    self.assertEqual(result, Problem("cited opinions read failed (exit 3)", database_fix(RENDERED, command)))
                else:
                    self.assertIn("Restore Docker Compose and psql", result.fix)
                self.assertIn(report.command(command), result.fix)
                self.assertNotIn(host.stdout, result.problem + result.fix)
                self.assertNotIn(host.stderr, result.problem + result.fix)
                self.assertEqual(len(host.calls), 1)


class ScopeReader(unittest.TestCase):
    def test_scope_statement_matches_worker_conditions_and_returns_document_identities(self) -> None:
        collection, source, snapshot_date = "caselaw", "fictitious-source", "2099-01-02"
        courts = ("court1", "court2")
        rows = (
            {"doc_id": "a" * 64, "source": source, "opinion_id": 17, "canonical_text_sha256": "c" * 64},
            {"doc_id": "b" * 64, "source": source, "opinion_id": 29, "canonical_text_sha256": "c" * 64},
        )
        host = FakeHost(stdout="\n".join(json.dumps(row) for row in rows))
        production = "/fictitious-production-rendered"

        self.assertEqual(read_scope(host, production, collection, source, snapshot_date, courts, "index build"), tuple(
            (row["doc_id"], row["source"], row["opinion_id"], row["canonical_text_sha256"]) for row in rows
        ))
        [(argv, sql)] = host.calls
        self.assertEqual(argv, worker.psql_argv(production))
        assert sql is not None
        binds = (
            ("v_collection", collection), ("v_source", source), ("v_snapshot_date", snapshot_date),
            ("v_courts", json.dumps(courts, separators=(",", ":"))),
        )
        lines = sql.splitlines()
        self.assertEqual(lines[:len(binds)], [worker.bind(name, value) for name, value in binds])
        worker_scope = "FROM " + DOCUMENTS_SQL.split(" FROM ", 1)[1]
        worker_scope = worker_scope.replace("FROM documents", "FROM public.documents").replace(
            "JOIN opinions", "JOIN public.opinions",
        )
        for expression in (
            ":'v_collection'", ":'v_source'", ":'v_snapshot_date'::date",
            "ARRAY(SELECT jsonb_array_elements_text(:'v_courts'::jsonb))",
        ):
            worker_scope = worker_scope.replace("%s", expression, 1)
        self.assertEqual(" ".join(" ".join(lines[len(binds):]).split()), (
            "SELECT row_to_json(document) FROM ( "
            "SELECT d.doc_id, d.source, o.opinion_id, d.canonical_text_sha256 "
            + worker_scope + " ) AS document;"
        ))
        for value in (source, snapshot_date, *courts, *(name for name, _ in binds)):
            self.assertNotIn(value, " ".join(argv))

    def test_empty_scope_and_source_id_length_boundary(self) -> None:
        source = "a" * (SOURCE_ID_MAX_LENGTH - len(source_id("", 17)))
        row = {"doc_id": "a" * 64, "source": source, "opinion_id": 17, "canonical_text_sha256": "c" * 64}
        host = FakeHost(stdout=json.dumps(row))
        self.assertEqual(read_scope(host, RENDERED, "caselaw", source, "2099-01-02", ("court1",), "index build"), (
            (row["doc_id"], source, 17, row["canonical_text_sha256"]),
        ))
        host = FakeHost()
        self.assertEqual(read_scope(host, RENDERED, "caselaw", source, "2099-01-02", ("court1",), "index build"), ())
        self.assertEqual(len(host.calls), 1)

    def test_invalid_or_repeated_rows_refuse_the_whole_scope(self) -> None:
        source = "fictitious-source"
        row = {"doc_id": "a" * 64, "source": source, "opinion_id": 17, "canonical_text_sha256": "c" * 64}
        next_row = {**row, "doc_id": "b" * 64, "opinion_id": 29}
        invalid: tuple[object, ...] = (
            None, [], {}, {**next_row, "unexpected": "Fictitious private diagnostic"},
            *({key: value for key, value in next_row.items() if key != missing} for missing in next_row),
            {**next_row, "source": None}, {**next_row, "source": 17}, {**next_row, "source": ""},
            {**next_row, "source": "FICTITIOUS PRIVATE SENTINEL"},
            {**next_row, "source": "a" * SOURCE_ID_MAX_LENGTH}, {**next_row, "source": "fictitious-other"},
            {**next_row, "opinion_id": True}, {**next_row, "opinion_id": 29.0}, {**next_row, "opinion_id": "29"},
            row, {**next_row, "doc_id": row["doc_id"]}, {**next_row, "opinion_id": row["opinion_id"]},
            *({**next_row, key: invalid_hash} for key in ("doc_id", "canonical_text_sha256")
              for invalid_hash in (None, 17, "", "a" * 63, "a" * 65, "A" * 64, "g" * 64)),
        )
        command = "index build caselaw --sample"
        for line in ("FICTITIOUS INVALID JSON", *(json.dumps(value) for value in invalid)):
            with self.subTest(line=line):
                host = FakeHost(stdout=f"{json.dumps(row)}\n{line}")
                result = read_scope(host, RENDERED, "caselaw", source, "2099-01-02", ("court1",), command)
                self.assertEqual(result, Problem("document scope row is invalid", database_fix(RENDERED, command)))
                self.assertEqual(len(host.calls), 1)
        # Invalid source ids must also be refused when the row matches the bound source.
        for invalid_source in ("", "FICTITIOUS PRIVATE SENTINEL", "a" * SOURCE_ID_MAX_LENGTH):
            with self.subTest(source=invalid_source):
                host = FakeHost(stdout=json.dumps({**row, "source": invalid_source}))
                result = read_scope(host, RENDERED, "caselaw", invalid_source, "2099-01-02", ("court1",), command)
                self.assertEqual(result, Problem("document scope row is invalid", database_fix(RENDERED, command)))

    def test_nonzero_exit_and_unavailable_tools_refuse_without_retry(self) -> None:
        command = "index build caselaw --sample"
        source = "fictitious-source"
        row = {"doc_id": "a" * 64, "source": source, "opinion_id": 17, "canonical_text_sha256": "c" * 64}
        for code, error in ((3, None), (127, None), (0, FileNotFoundError()), (0, subprocess.SubprocessError())):
            with self.subTest(code=code, error=error):
                host = FakeHost(code=code, error=error, stdout=json.dumps(row), stderr="Fictitious database diagnostics")
                result = read_scope(host, RENDERED, "caselaw", source, "2099-01-02", ("court1",), command)
                assert isinstance(result, Problem)
                if code == 3:
                    self.assertEqual(result, Problem("document scope read failed (exit 3)", database_fix(RENDERED, command)))
                else:
                    self.assertIn("Restore Docker Compose and psql", result.fix)
                self.assertIn(report.command(command), result.fix)
                self.assertNotIn(host.stdout, result.problem + result.fix)
                self.assertNotIn(host.stderr, result.problem + result.fix)
                self.assertEqual(len(host.calls), 1)


class GoldWriter(unittest.TestCase):
    """A sample's given gold is an insert-only record with stdin-bound ids."""

    def test_generation_and_ids_are_bound_on_stdin_with_one_insert(self) -> None:
        source_ids = ("example:opinion:17", "example:opinion:29")
        host = FakeHost()
        self.assertIsNone(write_gold(host, RENDERED, NAME, source_ids, "index build caselaw --sample"))

        self.assertEqual(len(host.calls), 1)
        argv, sql = host.calls[0]
        self.assertEqual(argv, worker.psql_argv(RENDERED))
        assert sql is not None
        self.assertEqual(sql.splitlines()[:2], [
            worker.bind("v_name", NAME),
            worker.bind("v_source_ids", json.dumps(list(source_ids), separators=(",", ":"))),
        ])
        self.assertEqual(sql.count("\\set "), 2)
        self.assertEqual(sql.splitlines()[2:], [
            "INSERT INTO public.generation_gold (gen_id, source_id) "
            "SELECT :'v_name', jsonb_array_elements_text(:'v_source_ids'::jsonb) "
            "ON CONFLICT DO NOTHING;",
        ])
        for value in (NAME, *source_ids, "INSERT", "v_name", "v_source_ids"):
            self.assertNotIn(value, " ".join(argv))

    def test_empty_list_still_runs_the_insert(self) -> None:
        host = FakeHost()
        self.assertIsNone(write_gold(host, RENDERED, NAME, [], "index build caselaw --sample"))
        self.assertEqual(len(host.calls), 1)
        argv, sql = host.calls[0]
        self.assertEqual(argv, worker.psql_argv(RENDERED))
        assert sql is not None
        self.assertIn(worker.bind("v_source_ids", "[]"), sql)
        self.assertIn("INSERT INTO public.generation_gold", sql)
        self.assertTrue(sql.endswith("ON CONFLICT DO NOTHING;\n"))

    def test_failed_write_and_unavailable_tools_refuse_with_their_fixes_without_retry(self) -> None:
        command_path = "index build caselaw --sample"
        tools_fix = f"Restore Docker Compose and psql, then run {report.command(command_path)} again."
        for code, error in ((3, None), (127, None), (0, FileNotFoundError()), (0, subprocess.SubprocessError())):
            with self.subTest(code=code, error=error):
                host = FakeHost(code=code, error=error, stderr="Fictitious private database diagnostic")
                result = write_gold(host, RENDERED, NAME, ("example:opinion:17",), command_path)
                self.assertIsInstance(result, Problem)
                assert isinstance(result, Problem)
                if error is not None:
                    self.assertEqual(result, Problem(
                        f"generation record command could not run ({type(error).__name__})", tools_fix,
                    ))
                elif code == 127:
                    self.assertEqual(result, Problem("generation record command is unavailable (exit 127)", tools_fix))
                else:
                    self.assertEqual(result, Problem(
                        f"generation gold write failed (exit {code})", database_fix(RENDERED, command_path),
                    ))
                self.assertNotIn(host.stderr, result.problem + result.fix)
                self.assertEqual(len(host.calls), 1)


class ManifestRowsReader(unittest.TestCase):
    """The whole manifest is a validated, ordered projection."""

    def test_reads_every_identity_with_generation_bound_on_stdin(self) -> None:
        rows = (
            {"source_id": "example:opinion:17", "canonical_text_sha256": "b" * 64, "doc_id": "e" * 64},
            {"source_id": "example:opinion:29", "canonical_text_sha256": "c" * 64, "doc_id": "f" * 64},
        )
        host = FakeHost(stdout="\n".join(json.dumps(row) for row in rows))
        self.assertEqual(read_manifest_rows(host, RENDERED, NAME, "tools.synthetic.draft"), tuple(
            (row["source_id"], row["canonical_text_sha256"], row["doc_id"]) for row in rows
        ))
        self.assertEqual(len(host.calls), 1)
        argv, sql = host.calls[0]
        self.assertEqual(argv, worker.psql_argv(RENDERED))
        assert sql is not None
        self.assertIn(worker.bind("v_name", NAME), sql)
        self.assertIn("SELECT source_id, canonical_text_sha256, doc_id FROM public.generation_documents", sql)
        self.assertIn("WHERE gen_id = :'v_name' ORDER BY source_id", sql)
        self.assertNotIn("v_source_ids", sql)
        self.assertNotIn(NAME, " ".join(argv))

    def test_empty_manifest_returns_no_rows(self) -> None:
        host = FakeHost()
        self.assertEqual(read_manifest_rows(host, RENDERED, NAME, "tools.synthetic.draft"), ())
        self.assertEqual(len(host.calls), 1)

    def test_malformed_rows_refuse_the_whole_read_without_partial_results(self) -> None:
        row = {"source_id": "example:opinion:29", "canonical_text_sha256": "c" * 64, "doc_id": "f" * 64}
        first = {**row, "source_id": "example:opinion:17"}
        invalid: tuple[object, ...] = (
            None, [], {},
            {**row, "source_id": ""}, {**row, "source_id": None},
            {**row, "source_id": "Invalid identifier"},
            {**row, "source_id": "x" * (SOURCE_ID_MAX_LENGTH + 1)},
            {**row, "canonical_text_sha256": "C" * 64},
            {**row, "canonical_text_sha256": "c" * 63},
            {**row, "canonical_text_sha256": None},
            {**row, "doc_id": "F" * 64}, {**row, "doc_id": "f" * 63},
            {**row, "doc_id": None}, {**row, "doc_id": 1},
            {**row, "unexpected": "Fictitious private diagnostic"},
            *({key: value for key, value in row.items() if key != missing} for missing in row),
        )
        for line in ("Invalid JSON", json.dumps(first), *(json.dumps(value) for value in invalid)):
            for prefix in ("", json.dumps(first) + "\n"):
                # A single valid row is the control; repeating its source id
                # is a malformed manifest just as it is for a filtered read.
                if not prefix and line == json.dumps(first):
                    continue
                with self.subTest(line=line, after_valid=bool(prefix)):
                    host = FakeHost(stdout=prefix + line)
                    result = read_manifest_rows(host, RENDERED, NAME, "tools.synthetic.draft")
                    self.assertEqual(result, Problem("generation manifest row is invalid", database_fix(RENDERED, "tools.synthetic.draft")))
                    self.assertEqual(len(host.calls), 1)

    def test_failed_read_and_unavailable_tools_refuse_even_with_valid_stdout(self) -> None:
        row = {"source_id": "example:opinion:17", "canonical_text_sha256": "b" * 64, "doc_id": "e" * 64}
        for code, error in ((3, None), (127, None), (0, FileNotFoundError()), (0, subprocess.SubprocessError())):
            with self.subTest(code=code, error=error):
                host = FakeHost(code=code, stdout=json.dumps(row), error=error, stderr="Fictitious private database diagnostic")
                result = read_manifest_rows(host, RENDERED, NAME, "tools.synthetic.draft")
                assert isinstance(result, Problem)
                if code == 3:
                    self.assertEqual(result.problem, "generation manifest read failed (exit 3)")
                    self.assertEqual(result.fix, database_fix(RENDERED, "tools.synthetic.draft"))
                else:
                    self.assertIn("Restore Docker Compose and psql", result.fix)
                self.assertIn(report.command("tools.synthetic.draft"), result.fix)
                self.assertNotIn(host.stderr, result.problem + result.fix)
                self.assertEqual(len(host.calls), 1)
