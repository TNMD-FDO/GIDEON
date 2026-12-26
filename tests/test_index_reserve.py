"""Reserve lines and chunk projections over fictitious figures and a recording host."""

import json
import subprocess
import unittest
from fractions import Fraction
from pathlib import Path

import test_index_promote
from derivedstores_fake import matters_generation
from test_index_record import RENDERED, FakeHost

from gideon.host import report, secrets, worker
from gideon.host.corpus.record import database_fix
from gideon.host.index import lexical, room, sample
from gideon.host.index.guards import (
    CHUNK_PROJECTION_SQL,
    ChunkProjection,
    ResidentCollection,
    Residents,
    counted_text,
    judge_guard,
    judge_promotion,
    matters_fix,
    matters_text,
    read_chunk_projection,
    read_resident,
    resident_fix,
)
from gideon.host.index.reserve import (
    ALERT_RESERVE_MULTIPLIER,
    BUILD_RESERVE_RATIO,
    DATA_DF_ARGV,
    describe,
    judge,
    parse_size_and_available,
    read_free_bytes,
)
from gideon.host.models import ChunkGuards
from gideon.host.report import Problem

COMMAND_PATH = "index build caselaw --lockfile corpus-2099-01-03"


class Reserve(unittest.TestCase):
    def test_lines_round_up_to_whole_bytes_and_clear_at_equality(self) -> None:
        self.assertEqual(BUILD_RESERVE_RATIO, Fraction(5, 4))
        self.assertEqual(ALERT_RESERVE_MULTIPLIER, 2)
        for promoted, build_line, alert_line in (
            (0, 0, 0), (1, 2, 2), (3, 4, 6), (4, 5, 8),
            (8_000_000_000, 10_000_000_000, 16_000_000_000),
            (40_000_000_000_000_003, 50_000_000_000_000_004, 80_000_000_000_000_006),
        ):
            for free in {max(0, build_line - 1), build_line, alert_line - 1, alert_line, alert_line + 1}:
                if free < 0:
                    continue
                with self.subTest(promoted=promoted, free=free):
                    verdict = judge(free, promoted)
                    self.assertEqual(verdict.free_bytes, free)
                    self.assertEqual(verdict.promoted_bytes, promoted)
                    self.assertEqual(verdict.build_line, build_line)
                    self.assertEqual(verdict.alert_line, alert_line)
                    self.assertEqual(verdict.build_cleared, free >= build_line)
                    self.assertEqual(verdict.alert_cleared, free >= alert_line)

    def test_description_names_raw_bytes_gigabytes_and_both_clearances(self) -> None:
        self.assertEqual(describe(judge(12_000_000_000, 8_000_000_000)),
            "/data free 12000000000 bytes (12.0 GB); promoted 8000000000 bytes (8.0 GB); "
            "build line 10000000000 bytes (10.0 GB), cleared; "
            "alert line 16000000000 bytes (16.0 GB), not cleared")
        self.assertIn("build line 10000000000 bytes (10.0 GB), not cleared", describe(judge(9_000_000_000, 8_000_000_000)))
        self.assertIn("alert line 16000000000 bytes (16.0 GB), cleared", describe(judge(16_000_000_000, 8_000_000_000)))

    def test_df_success_and_parser_shapes(self) -> None:
        host = FakeHost(stdout="       1B-blocks       Avail\n 17000000000 9000000000\n\n")
        self.assertEqual(read_free_bytes(host), (17_000_000_000, 9_000_000_000))
        self.assertEqual(host.calls, [(list(DATA_DF_ARGV), None)])
        self.assertEqual(parse_size_and_available("Size Avail\n0 0\n"), (0, 0))
        for output in ("", "Size Avail\n", "3", "1 2 3", "-1 2", "3 -1", "3.5 2"):
            with self.subTest(output=output):
                self.assertIsNone(parse_size_and_available(output))
                result = read_free_bytes(FakeHost(stdout=output))
                self.assertIsInstance(result, Problem)
                assert isinstance(result, Problem)
                self.assertIn("Ensure /data is mounted and readable", result.fix)

    def test_failed_or_unavailable_df_refuses_even_with_valid_stdout(self) -> None:
        for code, error in (
            (1, None), (127, None), (0, FileNotFoundError()),
            (0, subprocess.TimeoutExpired("df", 1)),
        ):
            with self.subTest(code=code, error=error):
                host = FakeHost(code=code, stdout="10 9\n", stderr="private text sentinel", error=error)
                result = read_free_bytes(host)
                self.assertIsInstance(result, Problem)
                assert isinstance(result, Problem)
                self.assertIn("Ensure /data is mounted and readable", result.fix)
                self.assertNotIn("private text sentinel", result.problem + result.fix)
                self.assertEqual(len(host.calls), 1)


def projection_from(host: FakeHost) -> ChunkProjection | Problem:
    return read_chunk_projection(
        host, RENDERED, source="fictitious-opinions", snapshot_date="2099-01-02",
        courts=("court1", "court2"), pipeline="9.8.7", command_path=COMMAND_PATH,
    )


class ProjectionReader(unittest.TestCase):
    def test_scope_is_bound_on_stdin_and_fractional_projection_rounds_up(self) -> None:
        host = FakeHost(stdout=json.dumps({"ready": 13, "chunked": 4, "chunks": 7}))
        self.assertEqual(projection_from(host), ChunkProjection(13, 4, 7, 23))
        self.assertEqual(len(host.calls), 1)
        argv, sql = host.calls[0]
        self.assertEqual(argv, worker.psql_argv(RENDERED))
        assert sql is not None
        for key, value in (
            ("v_source", "fictitious-opinions"), ("v_snapshot_date", "2099-01-02"),
            ("v_courts", "{court1,court2}"), ("v_pipeline", "9.8.7"),
        ):
            self.assertIn(worker.bind(key, value), sql)
            self.assertNotIn(value, " ".join(argv))
        self.assertTrue(sql.endswith(CHUNK_PROJECTION_SQL))
        self.assertIn("d.source = :'v_source'", sql)
        self.assertIn("d.source_snapshot = :'v_snapshot_date'::date", sql)
        self.assertIn("o.court = ANY(:'v_courts'::text[])", sql)
        self.assertIn("d.status = 'ready'", sql)
        self.assertIn("JOIN public.opinions AS o ON o.doc_id = d.doc_id", sql)
        self.assertIn("JOIN ready_documents AS d ON d.doc_id = c.doc_id", sql)
        self.assertIn("c.pipeline = :'v_pipeline'", sql)
        self.assertIn("count(DISTINCT doc_id) FROM selected_chunks", sql)

    def test_no_chunked_documents_projects_zero(self) -> None:
        for ready in (0, 100):
            with self.subTest(ready=ready):
                host = FakeHost(stdout=json.dumps({"ready": ready, "chunked": 0, "chunks": 0}))
                self.assertEqual(projection_from(host), ChunkProjection(ready, 0, 0, 0))

    def test_each_count_requires_a_nonnegative_whole_number(self) -> None:
        counts = {"ready": 13, "chunked": 4, "chunks": 7}
        invalid: list[object] = [None, [], {}, {**counts, "unexpected": 1}]
        for key in counts:
            invalid.append({name: value for name, value in counts.items() if name != key})
            for value in (True, -1, "3", 1.5, None):
                variant: dict[str, object] = {**counts, key: value}
                invalid.append(variant)
        for stdout in ("", "broken", *(json.dumps(value) for value in invalid)):
            with self.subTest(stdout=stdout):
                self.assertEqual(
                    projection_from(FakeHost(stdout=stdout)),
                    Problem("chunk projection counts are invalid", database_fix(RENDERED, COMMAND_PATH)),
                )

    def test_array_delimiters_and_other_invalid_court_ids_refuse_before_io(self) -> None:
        for court in ("court1,court2", "court1}", 'court"1', "court'1", "Court1", ""):
            with self.subTest(court=court):
                host = FakeHost()
                result = read_chunk_projection(
                    host, RENDERED, source="fictitious-opinions", snapshot_date="2099-01-02",
                    courts=(court,), pipeline="9.8.7", command_path=COMMAND_PATH,
                )
                self.assertIsInstance(result, Problem)
                self.assertEqual(host.calls, [])

    def test_failed_or_unavailable_psql_refuses_without_retry(self) -> None:
        for code, error in ((3, None), (127, None), (0, FileNotFoundError()), (0, subprocess.SubprocessError())):
            with self.subTest(code=code, error=error):
                host = FakeHost(code=code, stdout='{"ready":13,"chunked":4,"chunks":7}',
                                stderr="private text sentinel", error=error)
                result = projection_from(host)
                self.assertIsInstance(result, Problem)
                assert isinstance(result, Problem)
                self.assertEqual(result.fix, database_fix(RENDERED, COMMAND_PATH))
                self.assertNotIn("private text sentinel", result.problem + result.fix)
                self.assertEqual(len(host.calls), 1)


class Guard(unittest.TestCase):
    def setUp(self) -> None:
        self.addCleanup(secrets.select_directory, secrets.current_directory())
        secrets.select_directory(Path("/fictitious-reserve-secrets"))

    def read(self, host: test_index_promote.FakeHost) -> Residents | Problem:
        return read_resident(host, RENDERED, candidate=host.name, command_path=COMMAND_PATH)

    def test_resident_reader_counts_matters_without_querying_corpus_jobs_for_it(self) -> None:
        host = test_index_promote.FakeHost()
        matter = matters_generation("fictitious-matter-space", "live")
        host.rows[matter.gen_id] = matter
        host.points[matter.gen_id] = 13
        host.jobs = {prefix + matter.gen_id: (73, "doing") for prefix in lexical.JOB_SUBJECTS}
        resident = self.read(host)
        self.assertIsInstance(resident, Residents)
        assert isinstance(resident, Residents)
        self.assertEqual(resident.rows, tuple(sorted((
            ResidentCollection(host.name, 11, "built", lockfile=host.rows[host.name].corpus_lockfile),
            ResidentCollection(host.old, 7, "live", lockfile=host.rows[host.old].corpus_lockfile),
            ResidentCollection(matter.gen_id, 13, "live", reserved=0),
        ), key=lambda row: row.name)))
        self.assertEqual([event for event in host.events if event.startswith("job:")],
                         [f"job:{prefix}{host.old}" for prefix in lexical.JOB_SUBJECTS])
        self.assertEqual(judge_promotion(resident.rows, ChunkGuards(5, 3, 1300)).resident, 31)

    def test_room_precedes_store_and_only_live_matters_carries_the_reservation(self) -> None:
        host = test_index_promote.FakeHost()
        live = matters_generation("fictitious-live", "live")
        retired = matters_generation("fictitious-retired", "retired")
        host.rows[live.gen_id] = live
        host.rows[retired.gen_id] = retired
        host.points.update({live.gen_id: 13, retired.gen_id: 19})
        host.room = {
            "reserved_chunks": 37, "release_count": 43,
            "holds": [{"gen_id": host.name, "held_chunks": 29, "read_points": 41}],
        }
        resident = self.read(host)
        assert isinstance(resident, Residents)
        self.assertEqual(resident.release_count, 43)
        self.assertLess(host.events.index("room"), host.events.index("dense-list"))
        self.assertEqual(resident.rows, tuple(sorted((
            ResidentCollection(host.name, 11, "built", held=29, lockfile=host.rows[host.name].corpus_lockfile),
            ResidentCollection(host.old, 7, "live", lockfile=host.rows[host.old].corpus_lockfile),
            ResidentCollection(live.gen_id, 13, "live", reserved=37),
            ResidentCollection(retired.gen_id, 19, "retired"),
        ), key=lambda row: row.name)))
        guards = ChunkGuards(5, 3, 1300)
        build = judge_guard(ChunkProjection(1, 1, 3, 3), guards, resident.rows, candidate=host.name)
        self.assertEqual(build.resident, 7 + 37 + 19)
        self.assertNotIn(host.name, [row.name for row in build.counted])
        self.assertEqual(judge_promotion(resident.rows, guards).resident, build.resident + 29)

    def test_unlisted_and_vanished_collections_keep_the_reservation_and_hold(self) -> None:
        for listed in (True, False):
            with self.subTest(listed=listed):
                host = test_index_promote.FakeHost()
                live = matters_generation("fictitious-matter-space", "live")
                host.rows[live.gen_id] = live
                host.points = {host.name: None, live.gen_id: None} if listed else {}
                host.room = {
                    "reserved_chunks": 31, "release_count": 2,
                    "holds": [{"gen_id": host.name, "held_chunks": 47, "read_points": 83}],
                }
                resident = self.read(host)
                assert isinstance(resident, Residents)
                self.assertEqual(resident.rows, (
                    ResidentCollection(
                        host.name, 0, "built", held=47, lockfile=host.rows[host.name].corpus_lockfile,
                    ),
                    ResidentCollection(live.gen_id, 0, "live", reserved=31),
                ))
                self.assertEqual(judge_promotion(resident.rows, ChunkGuards(5, 3, 1300)).resident, 78)

    def test_reservation_without_a_live_generation_is_still_counted(self) -> None:
        host = test_index_promote.FakeHost()
        host.room["reserved_chunks"] = 23
        host.points.clear()
        resident = self.read(host)
        assert isinstance(resident, Residents)
        self.assertEqual(resident.rows, (ResidentCollection("matters", 0, "unrecorded", reserved=23),))

    def test_reservation_without_a_live_generation_still_names_the_matters(self) -> None:
        host = test_index_promote.FakeHost()
        rows = (ResidentCollection("matters", 0, "unrecorded", reserved=23),)
        text = matters_fix(host, RENDERED, rows, command_path=COMMAND_PATH)
        self.assertEqual(host.events.count("holdings"), 1)
        self.assertTrue(text.startswith("Matters by KB id: "))
        self.assertEqual(
            matters_fix(host, RENDERED, (ResidentCollection("matters", 0, "unrecorded", reserved=0),),
                        command_path=COMMAND_PATH),
            "",
        )
        self.assertEqual(host.events.count("holdings"), 1)

    def test_room_failure_stops_before_store_sampling(self) -> None:
        host = test_index_promote.FakeHost()
        host.failures["room"] = 3
        problem = self.read(host)
        assert isinstance(problem, Problem)
        self.assertEqual(problem.fix, database_fix(RENDERED, COMMAND_PATH))
        self.assertNotIn("dense-list", host.events)

    def test_both_judges_count_the_larger_figure_once_in_either_direction(self) -> None:
        guards = ChunkGuards(5, 3, 1300)
        ceiling = guards.serving_ceiling_chunks
        for points, promised in ((7, ceiling + 1), (ceiling + 1, 7), (7, 11), (11, 7)):
            for row in (
                ResidentCollection("fictitious-matters", points, "live", reserved=promised),
                ResidentCollection("fictitious-build", points, "failed", held=promised),
            ):
                with self.subTest(row=row):
                    expected = max(points, promised)
                    self.assertEqual(row.counted, expected)
                    build = judge_guard(ChunkProjection(1, 1, 1, 1), guards, (row,), candidate="candidate")
                    promotion = judge_promotion((row,), guards)
                    for verdict in (build, promotion):
                        self.assertEqual(verdict.resident, expected)
                        self.assertEqual(verdict.kind, "refused" if expected > ceiling else "cleared")

    def test_rounded_hold_fits_exactly_when_the_original_inequality_clears(self) -> None:
        guards = ChunkGuards(5, 3, 1300)
        ceiling, refusal = guards.serving_ceiling_chunks, guards.build_refusal_chunks
        for projected in (0, 1, 2, 3, 4, refusal - 1, refusal, refusal + 1, 2**54 + 1):
            projection = ChunkProjection(1, 1, projected, projected)
            exact = Fraction(projected * ceiling, refusal)
            for available in (0, 1, int(exact), int(exact) + 1, ceiling):
                if available > ceiling:
                    continue
                with self.subTest(projected=projected, available=available):
                    row = ResidentCollection("other", 0, "building", held=ceiling - available)
                    verdict = judge_guard(projection, guards, (row,), candidate="candidate")
                    self.assertLessEqual(exact, verdict.chunks_to_hold)
                    self.assertLess(verdict.chunks_to_hold - 1, exact)
                    fits = available > 0 and verdict.chunks_to_hold <= available
                    self.assertEqual(fits, available > 0 and projected * ceiling <= available * refusal)
                    self.assertEqual(verdict.kind, "cleared" if fits else "refused")

    def test_skips_and_both_verdicts_include_the_one_percent_and_refusal_edges(self) -> None:
        guards = ChunkGuards(5, 3, 1300)
        for counts, kind, reason in (
            ({"ready": 0, "chunked": 0, "chunks": 0}, "skipped", "no ready documents"),
            ({"ready": 101, "chunked": 1, "chunks": 9999999}, "skipped", "fewer than 1 %"),
            ({"ready": 100, "chunked": 0, "chunks": 0}, "skipped", "fewer than 1 %"),
            ({"ready": 100, "chunked": 1, "chunks": 30000}, "cleared", "within"),
            ({"ready": 100, "chunked": 1, "chunks": 30001}, "refused", "exceed"),
            ({"ready": 13, "chunked": 4, "chunks": 7}, "cleared", "within"),
        ):
            with self.subTest(counts=counts):
                projection = projection_from(FakeHost(stdout=json.dumps(counts)))
                assert isinstance(projection, ChunkProjection)
                verdict = judge_guard(projection, guards, (), candidate="fictitious-candidate")
                self.assertEqual(verdict.kind, kind)
                self.assertIn(reason, verdict.reason)
                self.assertEqual(verdict.projection, projection)
                self.assertEqual(verdict.refusal, guards.build_refusal_chunks)
                self.assertEqual(verdict.ceiling, guards.serving_ceiling_chunks)
                self.assertEqual((verdict.counted, verdict.resident), ((), 0))

    def test_resident_sum_decides_the_exact_integer_boundary(self) -> None:
        """The guard admits equality and refuses a single resident point beyond it."""

        guards = ChunkGuards(5, 3, 1300)
        projection = ChunkProjection(1, 1, 3, 3)
        ceiling = guards.serving_ceiling_chunks
        for points, kind in ((ceiling - 5, "cleared"), (ceiling - 4, "refused"),
                             (ceiling, "refused"), (ceiling + 1, "refused")):
            with self.subTest(points=points):
                residents = (ResidentCollection("fictitious-other", points, "retired"),)
                verdict = judge_guard(projection, guards, residents, candidate="fictitious-candidate")
                self.assertEqual(verdict.kind, kind)
                self.assertEqual((verdict.counted, verdict.resident), (residents, points))
        zero = ChunkProjection(1, 1, 0, 0)
        verdict = judge_guard(zero, guards, (ResidentCollection("other", ceiling, "built"),), candidate="candidate")
        self.assertEqual(verdict.kind, "refused")

    def test_candidate_points_are_replaced_by_the_projection_and_skips_stand(self) -> None:
        """The guard counts a resumed candidate only through its projection."""

        guards = ChunkGuards(5, 3, 1300)
        candidate = ResidentCollection("fictitious-candidate", guards.serving_ceiling_chunks * 2, "building")
        other = ResidentCollection("fictitious-built", 11, "built")
        verdict = judge_guard(ChunkProjection(1, 1, 7, 7), guards, (candidate, other), candidate=candidate.name)
        self.assertEqual(verdict.kind, "cleared")
        self.assertEqual((verdict.counted, verdict.resident), ((other,), other.points))
        for projection in (ChunkProjection(0, 0, 0, 0), ChunkProjection(101, 1, 99, 9999)):
            with self.subTest(projection=projection):
                verdict = judge_guard(projection, guards, (candidate,), candidate="another-candidate")
                self.assertEqual(verdict.kind, "skipped")
                self.assertEqual((verdict.counted, verdict.resident), ((candidate,), candidate.points))

    def test_promotion_counts_the_candidate_and_clears_at_the_ceiling(self) -> None:
        """Promotion admits the entire resident sum at, never above, the ceiling."""

        guards = ChunkGuards(5, 3, 1300)
        candidate = ResidentCollection("fictitious-candidate", 7, "built")
        for other_points, kind in ((0, "cleared"), (guards.serving_ceiling_chunks - 7, "cleared"),
                                   (guards.serving_ceiling_chunks - 6, "refused")):
            with self.subTest(other_points=other_points):
                counted = (candidate, ResidentCollection("fictitious-live", other_points, "live"))
                verdict = judge_promotion(counted, guards)
                self.assertEqual(verdict.kind, kind)
                self.assertEqual(verdict.counted, counted)
                self.assertEqual(verdict.resident, candidate.points + other_points)
                self.assertEqual(verdict.ceiling, guards.serving_ceiling_chunks)
                self.assertIn("exceed" if kind == "refused" else "within", verdict.reason)
        self.assertEqual(judge_promotion((), guards).kind, "cleared")

    def test_counted_text_names_states_points_and_sum_or_none(self) -> None:
        self.assertEqual(counted_text(()), "counted none = 0")
        counted = (ResidentCollection("fictitious-a", 7, "retired"), ResidentCollection("fictitious-b", 11, "unrecorded"))
        self.assertEqual(counted_text(counted), "counted fictitious-a (retired) 7 points, fictitious-b (unrecorded) 11 points = 18")

    def test_counted_text_shows_points_and_each_commitment_even_when_points_win(self) -> None:
        rows = (
            ResidentCollection("fictitious-live", 7, "live", reserved=19),
            ResidentCollection("fictitious-build", 13, "building", held=11),
            ResidentCollection("fictitious-empty", 0, "failed", held=0),
        )
        self.assertEqual(counted_text(rows), (
            "counted fictitious-live (live) 19 (points 7, reserved 19), "
            "fictitious-build (building) 13 (points 13, held 11), "
            "fictitious-empty (failed) 0 (points 0, held 0) = 32"
        ))

    def test_held_builds_name_their_own_finish_and_retire_commands(self) -> None:
        label = "corpus-2099-01-03"
        name = "caselaw__" + label + "__fictitious-space"
        sibling = sample.sample_name(name)
        rows = (
            ResidentCollection(name, 7, "building", held=17, lockfile=label),
            ResidentCollection(sibling, 0, "failed", held=13, lockfile=label),
            ResidentCollection("fictitious-idle", 11, "building"),
            ResidentCollection("fictitious-failed", 5, "failed"),
        )
        fix = resident_fix(rows, live=None, command_path=COMMAND_PATH)
        for generation, flag in ((name, ""), (sibling, " --sample")):
            with self.subTest(generation=generation):
                build = report.command(f"index build caselaw{flag} --lockfile {label}")
                retire = report.command(f"index retire {generation}")
                self.assertIn(
                    f"{generation} (its build holds the room; finish it with {build} or free the room with {retire})",
                    fix,
                )
        self.assertEqual(fix.count("its build holds the room"), 2)
        self.assertNotIn("index retire fictitious-", fix)
        self.assertNotIn("holds the room", resident_fix(rows[2:], live=None, command_path=COMMAND_PATH))

    def test_matter_figures_show_only_ranked_ids_and_counts_then_how_to_free_room(self) -> None:
        matters = tuple(room.Matter(f"fictitious-{i}", 97 - i, i + 1) for i in range(room.NAMED_MATTERS))
        for size, others, other_chunks, unbound, unbound_chunks in (
            (room.NAMED_MATTERS, 0, 0, 2, 17),
            (2, 0, 0, 0, 0),
            (room.NAMED_MATTERS, 3, 83, 4, 37),
            (0, 0, 0, 0, 0),
            (0, 0, 0, 3, 19),
        ):
            with self.subTest(size=size, others=others, unbound=unbound):
                holdings = room.Holdings(matters[:size], others, other_chunks, unbound, unbound_chunks)
                text = matters_text(holdings)
                named = ", ".join(
                    f"fictitious-{i} (chunks {97 - i}, documents {i + 1})" for i in range(size)
                ) or "none"
                figures, advice = text.split(". ", 1)
                self.assertEqual(figures, (
                    f"Matters by KB id: {named}; other matters {others}, chunks {other_chunks}; "
                    f"unbound documents {unbound}, chunks {unbound_chunks}"
                ))
                self.assertEqual(advice, (
                    "Removing a file from a matter in the frontend frees that binding's room if the file is also "
                    "bound to another matter. A file's last holding and the room for an unbound file remain reserved "
                    "until the document row leaves ready. No command does that yet. "
                ))

    def test_resident_fix_groups_states_omits_live_and_names_the_stack_gc(self) -> None:
        counted = (
            ResidentCollection("fictitious-live", 17, "live"),
            ResidentCollection("fictitious-retired-z", 7, "retired"),
            ResidentCollection("fictitious-built", 11, "built"),
            ResidentCollection("fictitious-outside", 5, "unrecorded"),
            ResidentCollection("fictitious-retired-a", 3, "retired"),
        )
        for command_path, gc_command in (
            (COMMAND_PATH, "index gc"),
            ("index build caselaw --sample --lockfile corpus-2099-01-03", "index gc --stack ci"),
            ("index promote caselaw__corpus-2099-01-03__fictitious-space__sample", "index gc --stack ci"),
        ):
            with self.subTest(command_path=command_path):
                fix = resident_fix(counted, live="fictitious-live", command_path=command_path)
                self.assertEqual(fix, "Other resident collections: built: fictitious-built "
                                 f"(promotable, or retired with {report.command('index retire <generation>')} "
                                 f"and dropped by {report.command(gc_command)}); retired: "
                                 "fictitious-retired-a, fictitious-retired-z (reclaim with "
                                 f"{report.command(gc_command)} after the retirement hold, "
                                 "at once for one never promoted); unrecorded: "
                                 "fictitious-outside (outside the record). ")
        self.assertEqual(resident_fix(counted[:1], live="fictitious-live", command_path=COMMAND_PATH), "")
        self.assertEqual(resident_fix((), live=None, command_path=COMMAND_PATH), "")
