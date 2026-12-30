"""Long-context requests, refusals and paired readings over invented record and engine replies."""

import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
import unittest
from collections.abc import Mapping
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, Final, cast
from unittest.mock import patch

from test_evaluation_record import read_psql_set
from test_evaluation_run import (
    ROOT,
    EvalHost,
    _invoke,
    _run_kwargs,
    fixture_judge_retry,
)
from test_judge import engine_output

from gideon.api.priority import EVAL_PRIORITY
from gideon.evaluation import command, decision, longcontext, longcontext_slice, record
from gideon.evaluation.evalset import SET_ROOT, LoadedSet, load_set
from gideon.evaluation.results import RunContext, SliceResult
from gideon.evaluation.slices import SLICE_RUNNERS
from gideon.host import cas, courts, engine, stack
from gideon.host.render.engine import GENERATOR
from gideon.host.render.worker import PIPELINE_VERSION
from gideon.host.report import Problem
from gideon.host.sysio import Command, Host, PathLike

_PRODUCTION: Final = "/fixture/production"
_MODEL: Final = "invented-model"
_SECRET: Final = "FICTIONAL_PRIVATE_SENTINEL"
_QUOTE: Final = f"{_SECRET} The rose-colored airship delivered a dozen crates of imaginary plums to the court."
_DAY: Final = "2099-05-07"
_KEY: Final = "/us/usc/t99/s9876A"
_BASE: Final = longcontext.LENGTHS[longcontext.SUITE]


def _ref(number: int, body: str = _QUOTE) -> dict[str, str]:
    return {
        "source_id": f"fictional:opinion:{number}",
        "sha256": hashlib.sha256(body.encode()).hexdigest(),
    }


def _case(number: int, kind: str = "source") -> dict[str, Any]:
    answer: dict[str, Any] = dict(_ref(number))
    if kind == "statute":
        answer["key"] = _KEY
    else:
        answer.update(start=0, end=len(_QUOTE))
    return {
        "id": f"long-context-{number:03}", "suite": "long-context", "category": "find", "branch": "legal",
        "kind": kind, "depth": .5, "answer": answer, "fillers": [_ref(800, "Imaginary filler.")],
        "expected": _DAY if kind == "date" else None, "labels": ["drawn"],
        "cluster_id": f"opinion-cluster-{number}", "review": {"by": "CSA-1", "on": "2099-06-01"},
        "notes": _SECRET,
    }


def _loaded(*cases: dict[str, Any]) -> LoadedSet:
    records = {item["id"]: item for item in cases}
    ids = tuple(sorted(records))
    return LoadedSet(
        "eval-v9", {"long-context/find.jsonl": cases}, records, ids,
        dict.fromkeys(longcontext.LENGTHS, ids),
        {name: {"screen": ids[:1], "rest": ids[1:]} for name in longcontext.LENGTHS},
        "fictitious-digest",
    )


def write_longcontext_set(root: Path) -> LoadedSet:
    """Write a fictitious set for driving the registered ladder without the corpus."""
    cases = (_case(1), _case(2, "date"))
    path = root / "long-context" / "find.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("".join(json.dumps(item) + "\n" for item in cases), encoding="utf-8")
    for name in longcontext_slice.SLICE_NAMES:
        lists = root / "slices" / name
        lists.mkdir(parents=True)
        for stem, item in zip(("screen", "rest"), cases, strict=True):
            (lists / f"{stem}.ids").write_text(item["id"] + "\n", encoding="utf-8")
    result = load_set(root)
    assert result.loaded is not None, result.findings
    return result.loaded


def _facts(ref: dict[str, Any], cluster: int) -> dict[str, Any]:
    return {
        "source_id": ref["source_id"], "sha256": ref["sha256"], "status": "ready",
        "court": "scotus", "decided_date": _DAY, "approximate": False, "contradicted": False,
        "case_name": f"Invented v. {_SECRET}", "cluster_id": cluster, "keys": [_KEY],
    }


class OpinionHost(EvalHost):
    """Serve the process argv, record, canonical objects and two generator endpoints."""

    def __init__(self, loaded: LoadedSet) -> None:
        super().__init__()
        self.window = max(longcontext.LENGTHS.values())
        self.length = _BASE
        self.rows: dict[str, dict[str, Any]] = {}
        self.objects = {_ref(1)["sha256"]: _QUOTE.encode(), _ref(800, "Imaginary filler.")["sha256"]: b"Imaginary filler."}
        self.answers: list[str | None] = []
        for index, item in enumerate(loaded.cases_by_id.values(), 1):
            case = longcontext.read_case(item)
            self.rows[case.answer.source_id] = _facts(cast(dict[str, Any], item["answer"]), index)
            for ref in case.fillers:
                self.rows[ref.source_id] = _facts({"source_id": ref.source_id, "sha256": ref.sha256}, 800)
            self.answers.append(case.expected or longcontext.label(case.id, case.answer.source_id))
        self.events: list[str] = []
        self.sql: list[str] = []
        self.requests: list[dict[str, Any]] = []
        self.bounds: list[int] = []
        self.completions = 0
        self.counts: list[int] = []
        self.offset = 0
        self.fail_at = ""
        self.finish = "stop"
        self.lines: list[str] = []
        self.comparand: dict[str, object] | None = None

    def run(
        self, argv: Command, *, check: bool = False, input: str | None = None, cwd: PathLike | None = None,
        env: Mapping[str, str] | None = None, timeout: float | None = None, passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        cmd = tuple(argv)
        if cmd == tuple(stack.exec_argv(_PRODUCTION, GENERATOR.service_name, "cat", "/proc/1/cmdline")):
            event = "window"
            output = f"fixture\0--max-model-len={self.window}\0"
        elif cmd == tuple(record.reader_argv(_PRODUCTION)) and input and "FROM eval_results" in input:
            assert self.comparand is not None
            event = "comparand"
            output = json.dumps(self.comparand) + "\n"
        elif cmd == tuple(record.reader_argv(_PRODUCTION)) and input and "WITH requested AS" in input:
            assert input is not None
            event = "facts"
            self.sql.append(input)
            output = "".join(json.dumps(fact) + "\n" for key, fact in self.rows.items() if f'"{key}"' in input)
        elif len(cmd) >= 3 and cmd[-3].endswith(("/tokenize", "/v1/chat/completions")):
            assert input is not None and _PRODUCTION in " ".join(cmd)
            body = json.loads(input)
            self.requests.append(body)
            self.bounds.append(int(cmd[-2]))
            if cmd[-3].endswith("/tokenize"):
                event = "tokenize"
                count = self.counts.pop(0) if self.counts else self.length
                output = json.dumps({"count": count}) + "\n@gideon-engine-verify http_code=200 time_starttransfer=0.20 time_total=0.30\n"
            else:
                event = "completion"
                content = self.answers[self.completions]
                self.completions += 1
                output = engine_output(
                    content, finish_reason=self.finish, prompt_tokens=self.length + self.offset,
                    completion_tokens=3, elapsed=1.25,
                )
        else:
            return super().run(cmd, check=check, input=input, cwd=cwd, env=env, timeout=timeout, passthrough=passthrough)
        self.events.append(event)
        return subprocess.CompletedProcess(list(cmd), int(self.fail_at == event), output, _SECRET)

    def read_text(self, path: PathLike, *, encoding: str = "utf-8") -> str:
        if Path(path) == courts.default_courts_path():
            fixture = Path(__file__).parent / "fixtures" / "corpus-coverage" / "courts.yaml"
            return fixture.read_text(encoding=encoding)
        return super().read_text(path, encoding=encoding)

    def stat(self, path: PathLike) -> os.stat_result:
        if Path(path) == cas.ROOT:
            return os.stat_result((stat.S_IFDIR | 0o770, 0, 0, 0, 0, 0, 0, 0, 0, 0))
        return super().stat(path)

    def read_bytes(self, path: PathLike) -> bytes:
        if cas.ROOT not in Path(path).parents:
            return super().read_bytes(path)
        self.events.append("text")
        if Path(path).name not in self.objects:
            raise FileNotFoundError(path)
        return self.objects[Path(path).name]


def _run(loaded: LoadedSet, host: OpinionHost) -> SliceResult:
    name = next(key for key, value in longcontext.LENGTHS.items() if value == host.length)
    context = RunContext(
        cast(Host, host), "/fixture/sibling", _PRODUCTION, _MODEL, None, 1, host.lines.append,
        checkpoint=lambda: host.events.append("checkpoint"),
    )
    return SLICE_RUNNERS[name].runner(loaded, name, context)


def _compare(result: SliceResult, loaded: LoadedSet) -> decision.PairedDecision:
    values = decision.per_case_values(
        ((row.case_id, row.repeat, row.metrics) for row in result.results), longcontext_slice.CORRECT,
    )
    return decision.paired_decision(
        values, dict.fromkeys(loaded.active_ids, (0.,)),
        {key: str(row["cluster_id"]) for key, row in loaded.cases_by_id.items()}, longcontext_slice.CORRECT,
        against="fictional", requested_repeats=1, completed_repeats=1, digest_equal=False,
    )


class Runner(unittest.TestCase):
    def test_command_binds_admitted_verdicts_and_pairs_no_window_refusals(self) -> None:
        migration = (ROOT / "migrations" / "0004_eval_runs.sql").read_text(encoding="utf-8")
        table = migration.split("CREATE TABLE eval_results (", 1)[1].split(");", 1)[0]
        constraint = next(line for line in table.splitlines() if "CHECK (verdict IN" in line)
        admitted = set(re.findall(r"'([^']+)'", constraint))
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory)
            loaded = write_longcontext_set(checkout / SET_ROOT)
            against = "22222222-3333-4444-8555-666666666666"
            for refused in (False, True):
                with self.subTest(refused=refused):
                    host = OpinionHost(loaded)
                    flags = ["eval", "run", "--slice", longcontext.SUITE, "--force"]
                    if refused:
                        host.window = _BASE - 1
                        host.comparand = {
                            "run": {
                                "run_id": against, "slice": longcontext.SUITE, "eval_set_version": loaded.version,
                                "set_digest": loaded.digest, "repeats": 1, "kind": "manual", "partial": False,
                                "generation_id": None, "overrides": {}, "stack": "production",
                            },
                            "results": [
                                {"case_id": cid, "repeat": 1, "metrics": {"score": 1}} for cid in loaded.active_ids
                            ],
                        }
                        flags.extend(("--decision", "--against", against))
                    else:
                        host.answers[0] = _SECRET
                    kwargs = _run_kwargs(host, checkout=checkout)
                    kwargs["rendered_dir"] = _PRODUCTION
                    with (
                        patch.object(command.engine, "resolve_engine_target",
                                     return_value=engine.EngineTarget("invented-profile", _MODEL, _BASE)),
                        patch.object(command.sampling, "hold_running", return_value=fixture_judge_retry()),
                    ):
                        code, stdout, stderr = _invoke(flags, **kwargs)
                    self.assertEqual((code, stderr), (int(refused), ""), stdout)
                    write, = (sql for _, sql in host.calls if sql and "INSERT INTO eval_runs" in sql)
                    self.assertNotIn(_SECRET, stdout + stderr + write)
                    bindings = {line.split()[1]: line for line in write.splitlines() if line.startswith("\\set ")}
                    expected = "fail" if refused else "pass"
                    repeats = decision.DECISION_REPEATS if refused else 1
                    ids = [key for key in loaded.active_ids for _ in range(repeats)]
                    self.assertEqual(write.count("INSERT INTO eval_results "), len(ids))
                    for index, case_id in enumerate(ids):
                        prefix = f"result_{index}_"
                        verdict = read_psql_set(bindings[prefix + "verdict"], prefix + "verdict")
                        self.assertIn(verdict, admitted)
                        self.assertEqual(verdict, expected)
                        self.assertEqual(read_psql_set(bindings[prefix + "case_id"], prefix + "case_id"), case_id)
                        metrics = json.loads(read_psql_set(bindings[prefix + "metrics"], prefix + "metrics"))
                        if refused:
                            self.assertEqual(metrics, {"problem": "window-below-length"})
                            self.assertIsNone(longcontext_slice.CORRECT.value(metrics))
                        else:
                            self.assertEqual(metrics["score"], index)
                    if refused:
                        self.assertIn("nothing paired", stdout)
                        self.assertEqual(host.events, ["comparand", *(["window"] * repeats)])
                        paired = json.loads(read_psql_set(bindings["decision"], "decision"))
                        self.assertEqual(paired["paired"], 0)
                        self.assertEqual(paired["verdict"], decision.REFUSED)

    def test_request_reading_report_metrics_and_no_text(self) -> None:
        loaded = _loaded(_case(1), _case(2, "date"), _case(3, "statute"))
        host = OpinionHost(loaded)
        host.answers[1] = _SECRET
        host.rows[_ref(800)["source_id"]]["sha256"] = "d" * 64
        host.counts = [host.length, host.length // 2] * len(loaded.active_ids)
        output = StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            result = _run(loaded, host)
        self.assertTrue(result.verdict, result.report)
        self.assertIsNone(result.gated_cases)
        self.assertEqual([row.case_id for row in result.results], list(loaded.active_ids))
        self.assertEqual([row.verdict for row in result.results], ["pass"] * len(loaded.active_ids))
        self.assertEqual([row.metrics["score"] for row in result.results], [1, 0, 1])
        self.assertIn("screen list: 1 of 1 right", result.report)
        self.assertIn("whole slice: 2 of 3 right", result.report)
        self.assertIn("date: 0 of 1 right", result.report)
        self.assertEqual(len(host.lines), len(loaded.active_ids))
        self.assertEqual(host.events[:4], ["window", "facts", "checkpoint", "facts"])
        self.assertEqual(host.events.count("checkpoint"), len(loaded.active_ids))
        self.assertEqual(len(host.sql), 1 + len(loaded.active_ids))
        for item in loaded.cases_by_id.values():
            self.assertIn(cast(Any, item["answer"])["source_id"], host.sql[0])
        self.assertIn(PIPELINE_VERSION, host.sql[0])
        self.assertIn("citations", host.sql[0])
        self.assertNotIn(_SECRET, output.getvalue() + repr(host.lines) + repr(result))
        row = result.results[0]
        self.assertEqual(set(row.metrics), {
            "score", "reading", "kind", "depth", "depth_reached", "length", "window", "prompt_tokens",
            "completion_tokens", "fillers_sent", "fillers_skipped", "fillers_cut", "rounds", "finish_reason", "screen",
        })
        self.assertEqual(row.latency_ms, 1250)
        self.assertEqual(row.metrics["depth_reached"], .5)
        self.assertEqual(row.metrics["fillers_sent"], 0)
        self.assertEqual(row.metrics["fillers_skipped"], 1)
        self.assertTrue(row.metrics["screen"])
        self.assertFalse(result.results[1].metrics["screen"])
        full, prefix, request = host.requests[:3]
        self.assertIn(_SECRET, full["messages"][1]["content"])
        self.assertNotIn(_SECRET, prefix["messages"][1]["content"])
        self.assertEqual(request, {
            "model": _MODEL, "messages": full["messages"], "max_tokens": longcontext.ANSWER_RESERVE_TOKENS,
            "temperature": 0, "seed": engine.NEEDLE_SEED, "chat_template_kwargs": {"enable_thinking": False},
            "priority": EVAL_PRIORITY, "stream": False,
        })

    def test_each_length_scales_both_routes_and_accepts_its_exact_window(self) -> None:
        loaded = _loaded(_case(1))
        self.assertEqual(longcontext_slice.SLICE_NAMES, longcontext.LENGTHS)
        for length in longcontext.LENGTHS.values():
            with self.subTest(length=length):
                host = OpinionHost(loaded)
                host.length = host.window = length
                host.counts = [length - longcontext.ANSWER_RESERVE_TOKENS - engine.NEEDLE_SIZING_MARGIN_TOKENS]
                host.offset = host.counts[0] - length
                host.finish = "length"
                result = _run(loaded, host)
                self.assertTrue(result.verdict, result.report)
                row, = result.results
                self.assertEqual(row.metrics["reading"], "answer-cut")
                self.assertEqual(row.metrics["score"], 0)
                self.assertEqual(row.metrics["fillers_sent"], 1)
                self.assertEqual(host.bounds, [engine.NEEDLE_TIMEOUT_SECONDS * length // _BASE] * 3)

    def test_problems_stop_at_the_failed_surface_and_do_not_pair(self) -> None:
        loaded = _loaded(_case(1, "date"))
        codes = {
            "window-below-length": "window", "answer-dropped": "facts", "record-differs": "facts",
            "haystack-short": "tokenize", "band-unreached": "tokenize", "tokenize-failed": "tokenize",
            "engine-failed": "completion", "count-differs": "completion", "reply-unread": "completion",
        }
        self.assertEqual(set(codes) | {"cluster-shared"}, longcontext_slice.PROBLEMS)
        for code, last in codes.items():
            with self.subTest(code=code):
                host = OpinionHost(loaded)
                match code:
                    case "window-below-length":
                        host.window = host.length - 1
                    case "answer-dropped":
                        del host.rows[_ref(1)["source_id"]]
                    case "record-differs":
                        host.rows[_ref(1)["source_id"]]["cluster_id"] = 999
                    case "haystack-short":
                        host.counts = [1]
                    case "band-unreached":
                        host.counts = [host.length * 2] * engine.NEEDLE_SIZING_ROUNDS
                    case "tokenize-failed" | "engine-failed":
                        host.fail_at = last
                    case "count-differs":
                        host.offset = 1
                    case "reply-unread":
                        host.answers = [None]
                result = _run(loaded, host)
                self.assertFalse(result.verdict)
                row, = result.results
                self.assertEqual(row.verdict, "fail")
                self.assertEqual(row.metrics, {"problem": code})
                self.assertIsNone(longcontext_slice.CORRECT.value(row.metrics))
                self.assertIn(f"{code}: {row.case_id}.\nFix:", result.report)
                self.assertIn(code, host.lines[0])
                self.assertNotIn(_SECRET, repr(result) + repr(host.lines))
                calls = [event for event in host.events if event != "checkpoint"]
                self.assertEqual(calls[-1], last)
                self.assertEqual(host.events.count(last), 1 if last != "tokenize" or code != "band-unreached" else 2)
                if last == "window":
                    self.assertEqual(host.events, ["window"])
                    self.assertIn("long-context-128k", result.report)
                    self.assertEqual(_compare(result, loaded).paired, 0)

    def test_unavailable_window_record_and_corrupt_answer_stop(self) -> None:
        loaded = _loaded(_case(1))
        for surface, problem in (
            ("window", "engine-failed"), ("facts", "record-differs"), ("text", "answer-dropped"),
        ):
            with self.subTest(surface=surface):
                host = OpinionHost(loaded)
                host.fail_at = surface
                if surface == "text":
                    host.objects[_ref(1)["sha256"]] = b"corrupted"
                result = _run(loaded, host)
                self.assertEqual(host.events[-1], surface)
                self.assertEqual(result.results[0].metrics, {"problem": problem})
                self.assertIn("Fix:", result.report)
                self.assertNotIn(_SECRET, repr(result))

    def test_facts_and_text_reads_refuse_bad_rows_and_bad_bytes(self) -> None:
        loaded = _loaded(_case(1))
        host = OpinionHost(loaded)
        key = _ref(1)["source_id"]
        host.rows[key]["cluster_id"] = True
        facts = longcontext_slice.read_facts(cast(Host, host), _PRODUCTION, [key])
        self.assertIsInstance(facts, Problem)
        self.assertNotIn(_SECRET, repr(facts))
        data = b"\xff"
        digest = hashlib.sha256(data).hexdigest()
        host.objects[digest] = data
        self.assertIsInstance(longcontext_slice.read_text(cast(Host, host), digest), Problem)

    def test_date_flags_key_and_sentence_rechecked_before_tokenization(self) -> None:
        for kind, edits in (
            ("date", {"decided_date": "2099-05-08"}), ("statute", {"keys": []}),
            ("source", {"end": len(_QUOTE) - 1}), ("date", {"approximate": True}),
            ("date", {"contradicted": True}), ("date", {"status": "withdrawn"}),
        ):
            with self.subTest(edits=edits):
                case = _case(1, kind)
                if "end" in edits:
                    case["answer"].update(edits)
                loaded = _loaded(case)
                host = OpinionHost(loaded)
                if "end" not in edits:
                    host.rows[_ref(1)["source_id"]].update(edits)
                result = _run(loaded, host)
                code = "answer-dropped" if {"approximate", "contradicted", "status"} & edits.keys() else "record-differs"
                self.assertEqual(result.results[0].metrics, {"problem": code})
                self.assertFalse(host.requests)

    def test_shared_committed_or_record_cluster_refuses_even_unrelated_rows_before_texts(self) -> None:
        for shared in ("record", "committed", "both"):
            with self.subTest(shared=shared):
                first, second, third = _case(1), _case(2), _case(3)
                if shared != "record":
                    second["cluster_id"] = first["cluster_id"]
                loaded = _loaded(first, second, third)
                host = OpinionHost(loaded)
                if shared != "committed":
                    host.rows[_ref(2)["source_id"]]["cluster_id"] = 1
                result = _run(loaded, host)
                self.assertFalse(result.verdict)
                self.assertEqual(host.events, ["window", "facts"])
                self.assertEqual(len(result.results), len(loaded.active_ids))
                for row in result.results:
                    self.assertEqual(row.metrics, {"problem": "cluster-shared"})
                    self.assertIn(row.case_id, result.report)
                self.assertIn("Fix:", result.report)

    def test_one_changed_answer_leaves_the_other_cases_read_and_paired(self) -> None:
        loaded = _loaded(_case(1), _case(2, "date"))
        host = OpinionHost(loaded)
        host.rows[_ref(1)["source_id"]]["sha256"] = "f" * 64
        host.answers = [_DAY]
        host.finish = _SECRET
        result = _run(loaded, host)
        self.assertFalse(result.verdict)
        failed, read = result.results
        self.assertEqual(failed.metrics, {"problem": "answer-dropped"})
        self.assertEqual(read.verdict, "pass")
        self.assertEqual(read.metrics["score"], 1)
        self.assertEqual(read.metrics["finish_reason"], "unknown")
        self.assertEqual(host.completions, 1)
        self.assertIn("whole slice: 1 of 1 right", result.report)
        self.assertEqual(_compare(result, loaded).paired, 1)
        self.assertNotIn(_SECRET, repr(result) + repr(host.lines))

    def test_a_budget_spent_before_any_answer_text_reads_cut_and_still_pairs(self) -> None:
        loaded = _loaded(_case(1), _case(2, "date"))
        host = OpinionHost(loaded)
        host.answers = [None, None]
        host.finish = "length"
        result = _run(loaded, host)
        self.assertTrue(result.verdict)
        for row in result.results:
            with self.subTest(case_id=row.case_id):
                self.assertEqual(row.verdict, "pass")
                self.assertEqual((row.metrics["reading"], row.metrics["score"]), ("answer-cut", 0))
                self.assertEqual(longcontext_slice.CORRECT.value(row.metrics), 0)
        self.assertIn("whole slice: 0 of 2 right", result.report)
        self.assertEqual(_compare(result, loaded).paired, 2)

    def test_matching_filler_and_missing_filler_change_only_the_sent_label_set(self) -> None:
        loaded = _loaded(_case(1))
        for available in (True, False):
            with self.subTest(available=available):
                host = OpinionHost(loaded)
                case = longcontext.read_case(next(iter(loaded.cases_by_id.values())))
                filler, = case.fillers
                if not available:
                    del host.rows[filler.source_id]
                host.answers = [f"{host.answers[0]} or {longcontext.label(case.id, filler.source_id)}"]
                result = _run(loaded, host)
                self.assertTrue(result.verdict, result.report)
                row, = result.results
                self.assertEqual(row.metrics["score"], int(not available))
                self.assertEqual(row.metrics["fillers_skipped"], int(not available))
                self.assertEqual(row.metrics["fillers_sent"], int(available))

    def test_refused_then_interval_at_the_cluster_floor(self) -> None:
        for size in (decision.CLUSTER_FLOOR - 1, decision.CLUSTER_FLOOR):
            with self.subTest(size=size):
                loaded = _loaded(*(_case(index) for index in range(1, size + 1)))
                host = OpinionHost(loaded)
                host.answers[-1] = _SECRET
                result = _run(loaded, host)
                self.assertTrue(result.verdict, result.report)
                paired = _compare(result, loaded)
                self.assertEqual((paired.paired, paired.clusters), (size, size))
                if size < decision.CLUSTER_FLOOR:
                    self.assertEqual(paired.verdict, decision.REFUSED)
                    self.assertIsNone(paired.ci_low)
                else:
                    self.assertIsNotNone(paired.ci_low)
                    self.assertIsNotNone(paired.ci_high)
                    self.assertNotEqual(paired.verdict, decision.REFUSED)
