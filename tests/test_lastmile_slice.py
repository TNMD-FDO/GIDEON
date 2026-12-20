"""Run the last-mile sample over the real doors' clients and fictitious replies."""

import json
import subprocess
import unittest
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import timedelta
from http import HTTPStatus
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import UUID

from test_evaluation_lastmile import (
    CHIP_DOCUMENT,
    CORPUS,
    PROSE,
    STATUTE_FACTS,
    placed,
    render_pipe,
    stream,
)
from test_evaluation_run import (
    NOW,
    ROOT,
    EvalHost,
    _generation_row,
    _invoke,
    _run_kwargs,
)
from test_judgments_slice import _binding, _result_metrics, _write_sql
from test_research_door import RENDERED, envelope, stream_envelope
from test_research_qa_slice import _case, _set
from test_turns import PASSWORD, Frontend, _tagged_case_id

from gideon import guardrail
from gideon.evaluation import command, lastmile, lastmile_slice, research_door, window
from gideon.evaluation.evalset import SET_ROOT, LoadedSet, select_cases
from gideon.evaluation.generation import GenerationAccess
from gideon.evaluation.results import CaseResult, RunContext, SliceResult
from gideon.evaluation.slices import DEFINITION_KEY, SLICE_RUNNERS
from gideon.evaluation.turns import managed, run, session
from gideon.evaluation.turns.access import TurnAccess
from gideon.host import owui
from gideon.host.owui import Response
from gideon.host.render.owui import LEGAL_PIPE_ID
from gideon.host.sysio import Host
from gideon.turn import events, notice

SLICE = lastmile_slice.SLICE_NAME
SENTINEL = "a1b2c3d4"
PRIVATE = "Fictitious confidential marker in transport or stored text."
FAKE_HASH = "d" * 64
GENERATION = GenerationAccess(_generation_row()["gen_id"], _generation_row()["corpus_lockfile"], "live")


def write_set(checkout: Path) -> Path:
    """Make an owned fixture set from two committed synthetic case records."""

    relative = Path("research-qa/synthetic-unanswerable.jsonl")
    first, second, *_ = (ROOT / SET_ROOT / relative).read_text(encoding="utf-8").splitlines()
    set_root = checkout / SET_ROOT
    case_file = set_root / relative
    case_file.parent.mkdir(parents=True)
    case_file.write_text(first + "\n" + second + "\n", encoding="utf-8")
    list_file = set_root / "slices" / SLICE / "synthetic.ids"
    list_file.parent.mkdir(parents=True)
    list_file.write_text("".join(json.loads(line)["id"] + "\n" for line in (second, first)), encoding="utf-8")
    return set_root


def _loaded(*indices: int) -> LoadedSet:
    return _set(*(_case(index, category="unanswerable") for index in indices), slice_name=SLICE)


def _frames(
    mode: lastmile.Mode, *, generation: GenerationAccess = GENERATION, config_hash: str = FAKE_HASH,
    lockfile: str | None = None, statutes: notice.StatuteFacts | None = None,
) -> tuple[bytes, ...]:
    lockfiles = (generation.corpus_lockfile if lockfile is None else lockfile,)
    frames = (
        stream("abstained", fixed_text=notice.abstention_notice(CORPUS, ()), lockfiles=lockfiles)
        if mode == "whole" else stream(lockfiles=lockfiles, prose=f"{PROSE} {PRIVATE}", statutes=statutes)
    )
    output: list[bytes] = []
    for frame in frames:
        name, data, _ = frame.splitlines()
        payload = json.loads(data.removeprefix(b"data: "))
        if name == b"event: phase" and payload["stage"] == "retrieve":
            payload["retrieval"]["generation"]["gen_id"] = generation.name
            payload["retrieval"]["retrieval_config_hash"] = config_hash
            frame = events.encode("phase", payload)
        output.append(frame)
    return tuple(output)


class LastMileHost(EvalHost):
    """Return the fake Research stream for each real client's turn request."""

    def __init__(
        self, responses: Sequence[subprocess.CompletedProcess[str] | subprocess.TimeoutExpired],
    ) -> None:
        super().__init__()
        self.generation_output = json.dumps(_generation_row()) + "\n"
        self.responses = deque(responses)
        self.requests: list[dict[str, Any]] = []
        self.activity: list[str] = []

    def run(self, argv: tuple[str, ...] | list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if urlsplit(argv[-2]).path == research_door.TURN_PATH:
            self.requests.append(json.loads(kwargs["input"])["body"])
            self.activity.append("research")
            response = self.responses.popleft()
            if isinstance(response, subprocess.TimeoutExpired):
                raise response
            return response
        return super().run(argv, **kwargs)


class LastMileFrontend(Frontend):
    """The harness's fake retaining the content and sources emitted by the Pipe."""

    def __init__(self, stored: dict[str, tuple[str, list[dict[str, Any]]]], host: LastMileHost) -> None:
        super().__init__(guardrail, {})
        self.model_listings = [Response(200, {"data": [{"id": LEGAL_PIPE_ID}]}) for _ in stored]
        self.stored = stored
        self.host = host
        self.posts: list[dict[str, Any]] = []
        self.change_message: Callable[[dict[str, Any]], None] = lambda _message: None
        self.after_completion: Callable[[], None] = lambda: None
        self.on_completion = self._complete

    def _complete(self, body: dict[str, Any]) -> None:
        self.posts.append(body)
        self.host.activity.append("managed")
        case_id = _tagged_case_id(body["user_message"]["content"])
        content, sources = self.stored[case_id]
        for chat in self.chats.values():
            assistant = cast(dict[str, Any], chat["chat"])["history"]["messages"].get(body["id"])
            if assistant is not None:
                assistant.update(content=content, sources=sources)
                self.change_message(assistant)
                break
        self.after_completion()


class LastMileRunner(unittest.TestCase):
    def pair(
        self, loaded: LoadedSet, modes: Sequence[lastmile.Mode],
        *, expected_hash: str = FAKE_HASH,
    ) -> tuple[LastMileHost, LastMileFrontend, list[str], RunContext]:
        ids = tuple(sorted(select_cases(loaded, SLICE).counted))
        frames = {case_id: _frames(mode, config_hash=expected_hash) for case_id, mode in zip(ids, modes, strict=True)}
        host = LastMileHost([stream_envelope(value, 1.0) for value in frames.values()])
        frontend = LastMileFrontend({case_id: render_pipe(value) for case_id, value in frames.items()}, host)
        progress: list[str] = []
        message_ids = iter(str(UUID(int=index)) for index in range(1, len(ids) + 1))
        context = RunContext(
            cast(Host, host), RENDERED, RENDERED, None, None, 1, progress.append,
            turns=TurnAccess(PASSWORD, frontend.factory, SENTINEL),
            generation=GENERATION, expected_config_hash=expected_hash, turn_generation=GENERATION.name,
            message_id_factory=message_ids.__next__, checkpoint=lambda: host.activity.append("checkpoint"),
        )
        return host, frontend, progress, context

    def assert_no_text(self, loaded: LoadedSet, *surfaces: str) -> None:
        for surface in surfaces:
            for text in (PRIVATE, PROSE, CHIP_DOCUMENT, SENTINEL, PASSWORD):
                self.assertNotIn(text, surface)
            for case in loaded.cases_by_id.values():
                self.assertNotIn(cast(str, case["question"]), surface)

    def test_pairs_run_in_id_order_with_one_built_prompt_and_two_checkpoints(self) -> None:
        loaded = _loaded(2, 1, 3)
        loaded = replace(loaded, unsigned_ids=frozenset({loaded.active_ids[-1]}))
        host, frontend, progress, context = self.pair(loaded, ("whole", "parts"))
        with (
            patch.object(session, "prompt_text", wraps=session.prompt_text) as builder,
            patch.object(lastmile, "read_door", wraps=lastmile.read_door) as reader,
        ):
            result = lastmile_slice.run_lastmile(loaded, SLICE, context)
        self.assertTrue(result.verdict, result.report)
        self.assertEqual(result.gated_cases, 2)
        self.assertIn("zero failures allowed", result.report)
        self.assertIn("whole 1, parts 1", result.report)
        self.assertEqual(builder.call_count, 2)
        self.assertEqual(host.activity, ["checkpoint", "research", "checkpoint", "managed"] * 2)
        self.assertEqual(len(frontend.deleted_chats), 2)
        self.assertEqual([row.metrics["mode"] for row in result.results], ["whole", "parts"])
        self.assertEqual(lastmile_slice.turn_calls(loaded, SLICE), 4 * run.LEGAL_ENGINE_CALLS_PER_TURN)
        self.assertIs(SLICE_RUNNERS[SLICE].engine_calls, SLICE_RUNNERS[SLICE].turn_calls)
        for row, request, post, read in zip(result.results, host.requests, frontend.posts, reader.call_args_list, strict=True):
            prompt = session.prompt_text(row.case_id, SENTINEL, cast(str, loaded.cases_by_id[row.case_id]["question"]))
            self.assertEqual(read.args[1], prompt)
            self.assertEqual(post["model"], LEGAL_PIPE_ID)
            self.assertEqual(post["user_message"]["content"], prompt)
            self.assertEqual(request, {"message": prompt, "message_id": row.provenance_ref, "generation": GENERATION.name})
        self.assertEqual([row.provenance_ref for row in result.results], [str(UUID(int=1)), str(UUID(int=2))])
        self.assertEqual([row.case_id for row in result.results], sorted(select_cases(loaded, SLICE).counted))
        self.assert_no_text(loaded, result.report, *progress, repr(result))

    def test_stored_reading_seam_can_plant_footer_and_whole_notice_differences(self) -> None:
        loaded = _loaded(1, 2)
        host, frontend, progress, context = self.pair(loaded, ("whole", "parts"))
        read_stored = lastmile_slice.read_stored

        def plant(content: str, sources: object) -> lastmile.StoredReading:
            if content.startswith("> [!NOTE]"):
                phrase = CORPUS.court_names[0]
                content = content.replace(phrase, phrase + "x", 1)
            else:
                content = content.rsplit("\n\n> [!IMPORTANT]", 1)[0]
            return read_stored(content, sources)

        with patch.object(lastmile_slice, "read_stored", side_effect=plant) as planted:
            result = lastmile_slice.run_lastmile(loaded, SLICE, context)
        self.assertFalse(result.verdict)
        self.assertEqual(planted.call_count, 2)
        self.assertEqual(len(frontend.deleted_chats), 2)
        self.assertEqual(host.responses, deque())
        for row, kind, position in zip(result.results, ("notice", "footer"), (2, 1), strict=True):
            self.assertEqual(row.metrics["problem"], "texts-differ")
            self.assertEqual(row.metrics["difference"], {"kind": kind, "position": position})
            self.assertIn(f"{row.case_id}: {kind} at position {position}", result.report)
            self.assertTrue(any(f"{kind} at position {position}" in line for line in progress))
        self.assert_no_text(loaded, result.report, *progress, repr(result))

    def test_statutes_box_without_a_card_fails_the_slice_at_its_block(self) -> None:
        loaded = _loaded(1, 2)
        _, frontend, progress, context = self.pair(loaded, ("whole", "parts"))
        parts_id = sorted(select_cases(loaded, SLICE).counted)[1]
        paragraph = notice.statutes_notice(STATUTE_FACTS)
        rendered, sources = render_pipe(_frames("parts", statutes=STATUTE_FACTS))
        alert, = (block for block in rendered.split("\n\n") if paragraph in block)
        uncited, _ = render_pipe(stream(cited=False, lockfiles=(GENERATION.corpus_lockfile,), prose=f"{PROSE} {PRIVATE}"))
        frontend.stored[parts_id] = f"{uncited}\n\n{alert}", sources
        result = lastmile_slice.run_lastmile(loaded, SLICE, context)
        self.assertFalse(result.verdict)
        self.assertEqual(result.gated_cases, 2)
        whole, parts = result.results
        self.assertEqual(whole.verdict, "pass")
        self.assertEqual(parts.verdict, "fail")
        self.assertEqual(parts.metrics["problem"], "texts-differ")
        self.assertEqual(parts.metrics["difference"], {"kind": "shape", "position": 2})
        self.assertEqual(parts.metrics["shape"], ["prose", "statutes"])
        self.assertEqual(parts.metrics["statute_alerts"], 1)
        self.assertIn(f"{parts_id}: shape at position 2", result.report)
        self.assertTrue(any("shape at position 2" in line for line in progress))
        self.assertNotIn(paragraph, repr(result))
        self.assert_no_text(loaded, result.report, *progress, repr(result))

    def test_door_failures_and_mismatches_never_send_managed_turns(self) -> None:
        loaded = _loaded(1)
        other = replace(GENERATION, name=GENERATION.name + "-fictitious-other")
        candidates = (
            ("turn-failed", envelope({"error": {"message": PRIVATE}}, HTTPStatus.FORBIDDEN)),
            ("turn-cut", subprocess.TimeoutExpired("fixture", 1)),
            ("turn-reply-invalid", stream_envelope((), 1.0)),
            ("generation-differs", stream_envelope(_frames("parts", generation=other), 1.0)),
            ("generation-differs", stream_envelope(_frames("parts", lockfile="corpus-2098-01-01"), 1.0)),
            ("config-differs", stream_envelope(_frames("parts", config_hash="f" * 64), 1.0)),
        )
        for problem, candidate in candidates:
            with self.subTest(problem=problem):
                host, frontend, progress, context = self.pair(loaded, ("parts",))
                host.responses[0] = candidate
                result = lastmile_slice.run_lastmile(loaded, SLICE, context)
                (row,) = result.results
                self.assertFalse(result.verdict)
                self.assertEqual(row.metrics["problem"], problem)
                self.assertEqual(row.provenance_ref, str(UUID(int=1)))
                self.assertEqual(host.activity, ["checkpoint", "research"])
                self.assertEqual(frontend.posts, [])
                self.assertIn(f"{row.case_id}: {problem}", result.report)
                self.assert_no_text(loaded, result.report, *progress, repr(result))

    def test_managed_errors_refuse_even_when_the_detected_text_would_match(self) -> None:
        loaded = _loaded(1)
        for field, value, detail in (
            ("error", {"content": PRIVATE}, "carries an error"),
            ("done", False, "is unfinished"),
        ):
            with self.subTest(field=field):
                host, frontend, progress, context = self.pair(loaded, ("parts",))

                def change(message: dict[str, Any], *, key: str = field, value: object = value) -> None:
                    message[key] = value

                frontend.change_message = change
                with patch.object(lastmile_slice, "read_stored") as reader:
                    result = lastmile_slice.run_lastmile(loaded, SLICE, context)
                reader.assert_not_called()
                (row,) = result.results
                self.assertEqual(row.metrics["problem"], "turn-error")
                self.assertIn(detail, cast(str, row.metrics["detail"]))
                self.assertIn(detail, result.report)
                self.assertIn(detail, progress[0])
                self.assertEqual(len(frontend.deleted_chats), 1)
                self.assertEqual(host.responses, deque())
                self.assert_no_text(loaded, result.report, *progress, repr(result))

    def test_missing_stored_read_refuses_with_no_harness_problem(self) -> None:
        loaded = _loaded(1)
        _host, _frontend, _progress, context = self.pair(loaded, ("parts",))
        turn = managed.ManagedTurns.turn

        def no_stored(self: managed.ManagedTurns, *args: Any, **kwargs: Any) -> run.TurnRow:
            return replace(turn(self, *args, **kwargs), stored=None)

        with patch.object(managed.ManagedTurns, "turn", new=no_stored):
            result = lastmile_slice.run_lastmile(loaded, SLICE, context)
        self.assertEqual(result.results[0].metrics, {"problem": "turn-error"})

    def test_managed_problem_codes_and_cleanup_fix_are_preserved(self) -> None:
        loaded = _loaded(1)
        (case_id,) = loaded.active_ids

        def cut() -> None:
            raise owui.OwuiTimeout("Fictitious frontend deadline expired.")

        for problem, detail in (
            ("turn-not-sent", "did not show"),
            ("unverified", "chat was not found"),
            ("cleanup-failed", "while deleting"),
            ("turn-cut", "Fictitious frontend deadline expired."),
        ):
            with self.subTest(problem=problem):
                _, frontend, progress, context = self.pair(loaded, ("parts",))
                if problem == "turn-not-sent":
                    frontend.model_listings = [Response(200, {"data": []})]
                elif problem == "unverified":
                    frontend.modes[case_id] = "nochat"
                elif problem == "cleanup-failed":
                    frontend.refuse_deletion = True
                else:
                    frontend.after_completion = cut
                with patch.object(lastmile_slice, "read_stored") as reader:
                    result = lastmile_slice.run_lastmile(loaded, SLICE, context)
                reader.assert_not_called()
                (row,) = result.results
                self.assertFalse(result.verdict)
                self.assertEqual(row.metrics["problem"], problem)
                self.assertIn(detail, cast(str, row.metrics["detail"]))
                self.assertIn(detail, progress[0])
                fix = managed.cleanup_fix((problem,))
                if fix is not None:
                    self.assertIn(f"Fix: {fix}", result.report)
                else:
                    self.assertNotIn("Fix: ", result.report)
                self.assertEqual(bool(frontend.chats), problem == "cleanup-failed")

    def test_absent_access_or_signin_refusal_uses_no_research_turn(self) -> None:
        loaded = _loaded(2, 1)
        for access_available in (False, True):
            with self.subTest(access=access_available):
                host, frontend, progress, context = self.pair(loaded, ("parts", "whole"))
                frontend.refuse_signin_after = 0
                if not access_available:
                    context = replace(context, turns=None)
                result = lastmile_slice.run_lastmile(loaded, SLICE, context)
                problem = "frontend-signin" if access_available else "turns-unavailable"
                self.assertEqual([row.metrics["problem"] for row in result.results], [problem, problem])
                self.assertEqual([row.provenance_ref for row in result.results], [None, None])
                self.assertFalse(result.verdict)
                self.assertEqual(result.gated_cases, 2)
                self.assertEqual(host.calls + host.requests, [])
                self.assertEqual(frontend.posts, [])
                self.assertEqual(len(frontend.calls), int(access_available))
                if access_available:
                    self.assertIn("Fix: Check Open WebUI availability, then retry.", result.report)
                self.assert_no_text(loaded, result.report, *progress, repr(result))

    def test_unproven_gate_requires_a_comparison_in_each_mode(self) -> None:
        loaded = _loaded(1)
        for mode, missing in (("parts", "whole"), ("whole", "parts")):
            with self.subTest(mode=mode):
                host, _frontend, _progress, context = self.pair(loaded, (cast(lastmile.Mode, mode),))
                result = lastmile_slice.run_lastmile(loaded, SLICE, context)
                self.assertFalse(result.verdict)
                self.assertEqual(result.gated_cases, 1)
                self.assertEqual(result.results[0].verdict, "pass")
                self.assertIn(f"unproven: no {missing} comparison", result.report)
                self.assertNotIn(f"unproven: no {mode} comparison", result.report)
                self.assertEqual(len(host.requests), 1)


class LastMileCommand(unittest.TestCase):
    def invoke(
        self, *, supplied_set: bool, plant: bool = False,
    ) -> tuple[tuple[int, str, str], LastMileHost, LastMileFrontend, list[CaseResult]]:
        checkout = Path(self.enterContext(TemporaryDirectory()))
        set_root = write_set(checkout)
        loaded = command.load_set_with_courts(set_root, court_path=ROOT / "courts.yaml", host=cast(Host, EvalHost())).loaded
        assert loaded is not None
        ids = select_cases(loaded, SLICE).counted
        whole_id, parts_id = ids
        frames = {whole_id: _frames("whole"), parts_id: _frames("parts", statutes=STATUTE_FACTS)}
        host = LastMileHost([stream_envelope(value, 1.0) for value in frames.values()])
        stored = {case_id: render_pipe(value) for case_id, value in frames.items()}
        content, sources = stored[parts_id]
        if plant:
            content = content.rsplit("\n\n> [!IMPORTANT]", 1)[0]
        stored[parts_id] = content, placed(list(reversed(sources)))
        frontend = LastMileFrontend(stored, host)
        argv = ["eval", "run", "--slice", SLICE]
        if supplied_set:
            argv += ["--set", str(set_root)]
        seen: list[CaseResult] = []
        spec = SLICE_RUNNERS[SLICE]

        def runner(eval_set: LoadedSet, slice_name: str, context: RunContext) -> SliceResult:
            result = spec.runner(eval_set, slice_name, context)
            seen.extend(result.results)
            return result

        with (
            patch.dict(SLICE_RUNNERS, {SLICE: replace(spec, runner=runner)}),
            patch.object(command.engine, "resolve_engine_target", return_value=command.engine.EngineTarget(
                "fictitious-profile", "fictitious-model", 1000,
            )),
            patch.object(command.window, "window_judgement", return_value=window.WindowJudgement(
                True, "fictitious open window", NOW, NOW + timedelta(days=1),
            )),
            patch.object(command.access, "read_eval_password", return_value=PASSWORD),
            patch.object(command.access, "make_client_factory", return_value=frontend.factory),
            patch.object(command.door, "probe", return_value=command.door.ProbeResult(True, "ready", None)),
            patch.object(command, "_prepare_research", return_value=(FAKE_HASH, {})),
            patch.object(command, "_compare_reference") as comparison,
        ):
            outcome = _invoke(argv, **_run_kwargs(host, checkout=checkout))
        comparison.assert_not_called()
        return outcome, host, frontend, seen

    def test_set_run_passes_and_skips_the_record_and_provenance(self) -> None:
        (code, stdout, stderr), host, frontend, results = self.invoke(supplied_set=True)
        self.assertEqual((code, stderr), (0, ""), stdout)
        self.assertIn("whole 1, parts 1", stdout)
        self.assertIn(
            f"source sets differed: {results[1].case_id} (shared 2, door-only 0, stored-only 0, reordered 1)", stdout,
        )
        self.assertEqual(results[1].metrics["treatment_panels"], 1)
        self.assertEqual([row.metrics["statute_alerts"] for row in results], [0, 1])
        self.assertIn("statutes", cast(list[str], results[1].metrics["shape"]))
        self.assertIn("record: ok — skipped", stdout)
        self.assertEqual(len(frontend.deleted_chats), len(results))
        self.assertFalse(any(argv[0] == "git" or sql == "SELECT 1;\n" for argv, sql in host.calls))
        self.assertFalse(any("INSERT INTO eval_runs" in (sql or "") for _argv, sql in host.calls))
        self.assertNotIn(PRIVATE, stdout + stderr)

    def test_recorded_metrics_round_trip_lists_null_and_nested_difference(self) -> None:
        (code, stdout, stderr), host, frontend, results = self.invoke(supplied_set=False, plant=True)
        self.assertEqual((code, stderr), (1, ""), stdout)
        self.assertIn("record: ok — run", stdout)
        self.assertEqual(len(frontend.deleted_chats), len(results))
        sql = _write_sql(host)
        self.assertEqual(_binding(sql, "run_verdict"), "fail")
        self.assertEqual(json.loads(_binding(sql, "overrides"))[SLICE][DEFINITION_KEY], "pipe-last-mile@4")
        for index, row in enumerate(results):
            metrics = _result_metrics(sql, index)
            self.assertEqual(metrics, row.metrics)
            self.assertIsInstance(row.metrics["shape"], list)
            self.assertIsInstance(row.metrics["compared"], list)
            self.assertEqual(_binding(sql, f"result_{index}_provenance_ref"), row.provenance_ref)
        self.assertIsNone(results[0].metrics["difference"])
        self.assertEqual([row.metrics["statute_alerts"] for row in results], [0, 1])
        self.assertIs(results[1].metrics["reordered"], True)
        self.assertEqual(results[1].metrics["difference"], {"kind": "footer", "position": 1})
        self.assertNotIn(PRIVATE, stdout + stderr + sql)
