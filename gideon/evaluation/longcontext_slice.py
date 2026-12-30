"""Run the long-context ladder against the production record and served generator."""

import json
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Final, Literal, cast

from gideon.api.priority import EVAL_PRIORITY
from gideon.evaluation import longcontext, record, sampling
from gideon.evaluation.decision import DecisionMetric
from gideon.evaluation.evalset import SHA256_PATTERN, LoadedSet, select_cases
from gideon.evaluation.results import CaseResult, JSONValue, RunContext, SliceResult
from gideon.host import cas, courts, engine, report, stack, worker
from gideon.host.render.engine import GENERATOR
from gideon.host.render.worker import PIPELINE_VERSION
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike, ReadBytesHost

SLICE_NAMES: Final[Mapping[str, int]] = longcontext.LENGTHS
# exempt: an instrument's bound
_FACTS_TIMEOUT_SECONDS: Final[int] = 60
_BASE_LENGTH: Final[int] = longcontext.LENGTHS[longcontext.SUITE]
# exempt: a guard scaled from the needle's bound, unmeasured past the base length
REQUEST_SECONDS: Final[Mapping[int, int]] = {
    length: engine.NEEDLE_TIMEOUT_SECONDS * length // _BASE_LENGTH for length in SLICE_NAMES.values()
}
_MILLISECONDS_PER_SECOND: Final[int] = 1000
_COMPLETIONS: Final[str] = "/v1/chat/completions"
_FINISH_REASONS: Final = frozenset({"stop", "length", "content_filter", "tool_calls", "function_call"})
_FIXES: Final[Mapping[str, str]] = {
    "window-below-length": "Serve the requested length or choose a shorter slice.",
    "answer-dropped": "Restore the committed opinion and its canonical text, then retry.",
    "record-differs": "Check the production record and court map against the committed cases, then retry.",
    "haystack-short": "Run sudo python3 -B -m tools.longcontext.draw --seed <int> --out <dir> and review the draw.",
    "band-unreached": "Check the paragraph cuts with tools.longcontext.assemble at this length.",
    "tokenize-failed": "Inspect the generator tokenizer and retry.",
    "engine-failed": "Check the running generator and retry.",
    "count-differs": "Check that the tokenizer and completion use the same model and chat template.",
    "reply-unread": "Check the generator's non-streaming message content, then retry.",
    "cluster-shared": "Draw replacement cases with distinct answer clusters and repeat intake.",
}
PROBLEMS: Final[frozenset[str]] = frozenset(_FIXES)

_FACTS_SQL: Final[str] = """WITH requested AS (
    SELECT jsonb_array_elements_text(:'source_ids'::jsonb) AS source_id
)
SELECT jsonb_build_object(
    'source_id', r.source_id, 'sha256', d.canonical_text_sha256, 'status', d.status,
    'court', o.court, 'decided_date', o.decided_date,
    'approximate', o.decided_date_is_approximate, 'contradicted', o.decided_date_contradicted,
    'case_name', o.case_name, 'cluster_id', o.cluster_id,
    'keys', CASE WHEN r.source_id IN (SELECT jsonb_array_elements_text(:'statutes'::jsonb)) THEN ARRAY(
        SELECT c.key FROM public.citations c
        WHERE c.doc_id = d.doc_id AND c.pipeline = :'pipeline'
          AND c.cite_type = 'statute' AND c.key IS NOT NULL
    ) ELSE ARRAY[]::text[] END
)::text
FROM requested r
JOIN public.opinions o ON o.opinion_id = substring(r.source_id FROM ':opinion:([0-9]+)$')::bigint
JOIN public.documents d ON d.doc_id = o.doc_id AND d.profile = 'caselaw'
    AND d.source || ':opinion:' || o.opinion_id::text = r.source_id
WHERE d.superseded_by IS NULL;
"""


def _score(metrics: Mapping[str, JSONValue]) -> float | None:
    score = metrics.get("score")
    return float(score) if type(score) is int else None


CORRECT: Final[DecisionMetric] = DecisionMetric("correct", True, _score)


@dataclass(frozen=True, slots=True, repr=False)
class Facts:
    """One record opinion and its current statute keys, without the canonical text."""

    source_id: str
    sha256: str | None
    status: str
    court: str
    decided_date: str
    approximate: bool
    contradicted: bool | None
    case_name: str | None
    cluster_id: int
    keys: tuple[str, ...]

    def __repr__(self) -> str:
        return f"Facts(source_id={self.source_id!r}, cluster_id={self.cluster_id}, keys={len(self.keys)})"


def _facts(row: dict[str, object]) -> Facts | None:
    source_id = row.get("source_id")
    sha256 = row.get("sha256")
    status = row.get("status")
    court = row.get("court")
    decided = row.get("decided_date")
    approximate = row.get("approximate")
    contradicted = row.get("contradicted")
    name = row.get("case_name")
    cluster = row.get("cluster_id")
    keys = row.get("keys")
    if (
        not isinstance(source_id, str) or not isinstance(status, str)
        or (sha256 is not None and (not isinstance(sha256, str) or not SHA256_PATTERN.fullmatch(sha256)))
        or not isinstance(court, str) or not isinstance(decided, str)
        or not isinstance(approximate, bool) or (contradicted is not None and not isinstance(contradicted, bool))
        or (name is not None and not isinstance(name, str)) or type(cluster) is not int
        or not isinstance(keys, list) or not all(isinstance(key, str) for key in keys)
    ):
        return None
    try:
        if date.fromisoformat(decided).isoformat() != decided:
            return None
    except ValueError:
        return None
    return Facts(source_id, sha256, status, court, decided, approximate, contradicted, name, cluster, tuple(keys))


def read_facts(
    host: Host, production_dir: PathLike, source_ids: Collection[str], *, statutes: Collection[str] = (),
) -> dict[str, Facts] | Problem:
    """Read all requested opinions in one metrics-role statement, including changed hashes."""

    if not source_ids:
        return {}
    sql = "\n".join((
        worker.bind("source_ids", json.dumps(sorted(set(source_ids)))),
        worker.bind("statutes", json.dumps(sorted(set(statutes)))),
        worker.bind("pipeline", PIPELINE_VERSION),
        _FACTS_SQL,
    ))
    rows = record.read_json_rows(
        host, production_dir, sql, label="opinion facts", parse=_facts, timeout=_FACTS_TIMEOUT_SECONDS,
    )
    if isinstance(rows, Problem):
        return rows
    by_id = {row.source_id: row for row in rows}
    if len(by_id) != len(rows) or not by_id.keys() <= set(source_ids):
        return Problem("unexpected opinion ids", record.reader_logs_fix(production_dir))
    return by_id


def read_text(host: Host, sha256: str) -> str | Problem:
    """Read and verify one canonical UTF-8 text by its recorded digest."""

    data = cas.get(cast(ReadBytesHost, host), sha256)
    if isinstance(data, Problem):
        return data
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return Problem("invalid canonical text", "Restore the canonical text object and retry.")


def _present(ref: longcontext.OpinionRef, facts: Facts | None) -> bool:
    return facts is not None and facts.status == "ready" and facts.sha256 == ref.sha256


def _opinion(
    host: Host, case_id: str, facts: Facts, court_map: courts.CourtMap,
) -> longcontext.Opinion | None:
    court = court_map.court(facts.court)
    if (court is None or not facts.case_name or facts.approximate or facts.contradicted
            or facts.sha256 is None):
        return None
    text = read_text(host, facts.sha256)
    if isinstance(text, Problem):
        return None
    return longcontext.Opinion(
        longcontext.label(case_id, facts.source_id), facts.case_name, court.name, facts.decided_date, text,
    )


def gather_opinions(
    host: Host, production_dir: PathLike, cases: Sequence[longcontext.Case], eval_set: LoadedSet,
) -> Callable[[longcontext.Case], dict[str, longcontext.Opinion] | str] | str:
    """Check the answer batch, then gather each case's verified opinions on demand."""
    committed = [eval_set.cases_by_id[c.id]["cluster_id"] for c in cases]
    answers = read_facts(
        host, production_dir, [case.answer.source_id for case in cases],
        statutes=[case.answer.source_id for case in cases if case.kind == "statute"],
    )
    if isinstance(answers, Problem):
        return "record-differs"
    clusters = [answers[c.answer.source_id].cluster_id for c in cases if c.answer.source_id in answers]
    if len(set(clusters)) != len(clusters) or len(set(committed)) != len(cases):
        return "cluster-shared"

    problems: dict[str, str] = {}
    for case, cluster in zip(cases, committed, strict=True):
        answer = answers.get(case.answer.source_id)
        if answer is None or not _present(case.answer, answer):
            problems[case.id] = "answer-dropped"
        elif cluster != f"opinion-cluster-{answer.cluster_id}":
            problems[case.id] = "record-differs"

    court_map = None
    if len(problems) < len(cases):
        court_map = courts.load_court_map(courts.default_courts_path(), host=host).court_map
        if court_map is None:
            return "record-differs"

    def gather(case: longcontext.Case) -> dict[str, longcontext.Opinion] | str:
        if case.id in problems:
            return problems[case.id]
        assert court_map is not None
        answer = answers[case.answer.source_id]
        facts = read_facts(host, production_dir, [ref.source_id for ref in case.fillers])
        if isinstance(facts, Problem):
            return "record-differs"
        opinion = _opinion(host, case.id, answer, court_map)
        if opinion is None:
            return "answer-dropped"
        if case.kind == "date" and case.expected != answer.decided_date:
            return "record-differs"
        if case.kind == "statute" and case.key not in answer.keys:
            return "record-differs"
        try:
            longcontext.question(case, opinion.text)
        except ValueError:
            return "record-differs"
        opinions = {answer.source_id: opinion}
        for ref in case.fillers:
            item = facts.get(ref.source_id)
            if item is None or not _present(ref, item):
                continue
            filler = _opinion(host, case.id, item, court_map)
            if filler is not None:
                opinions[ref.source_id] = filler
        return opinions

    return gather


def _failed(case_id: str, code: str) -> CaseResult:
    return CaseResult(case_id, 1, "fail", {"problem": code})


def _complete(
    context: RunContext, case: longcontext.Case, prompt: longcontext.SizedPrompt,
    length: int, window: int, screen: bool,
) -> CaseResult:
    body: Mapping[str, object] = {
        "model": context.served_model_name,
        "messages": prompt.messages,
        "max_tokens": longcontext.ANSWER_RESERVE_TOKENS,
        "temperature": 0,
        "seed": engine.NEEDLE_SEED,
        **sampling.thinking_field(False),
        "priority": EVAL_PRIORITY,
        "stream": False,
    }
    reply = engine.call_model_server(
        context.host, context.production_dir, GENERATOR, path=_COMPLETIONS, body=body,
        max_time=REQUEST_SECONDS[length],
    )
    if reply.problem is not None or reply.status != 200:
        return _failed(case.id, "engine-failed")
    content, finish, tokens, generated = engine.completion_values(reply)
    if content is None and finish != "length":
        return _failed(case.id, "reply-unread")
    if tokens != prompt.tokens:
        return _failed(case.id, "count-differs")
    # A reply that spent its whole budget before any answer text is a cut answer, scored zero.
    content = content or ""
    if case.kind == "date":
        assert case.expected is not None
        reading = longcontext.read_date(content, finish, case.expected)
    else:
        expected = longcontext.label(case.id, case.answer.source_id)
        reading = longcontext.read_label(content, finish, expected, prompt.sent)
    metrics: dict[str, JSONValue] = {
        "score": reading.score, "reading": reading.word, "kind": case.kind,
        "depth": case.depth, "depth_reached": prompt.depth_reached, "length": length, "window": window,
        "prompt_tokens": tokens, "completion_tokens": generated, "fillers_sent": len(prompt.sent) - 1,
        "fillers_skipped": prompt.skipped, "fillers_cut": int(prompt.cut), "rounds": prompt.rounds,
        "finish_reason": finish if finish in _FINISH_REASONS else "unknown", "screen": screen,
    }
    latency = reply.elapsed * _MILLISECONDS_PER_SECOND if reply.elapsed is not None else None
    return CaseResult(case.id, 1, "pass", metrics, latency_ms=latency)


def size_prompt(
    host: Host, production_dir: PathLike, model: str, case: longcontext.Case,
    opinions: Mapping[str, longcontext.Opinion], length: int, window: int, engine_fix: str,
) -> longcontext.SizedPrompt | str:
    """Measure the case with the served tokenizer and the length's request bound."""
    def measure(messages: longcontext.Messages) -> int | Literal["tokenize-failed"]:
        count, problem = engine.tokenize(
            host, production_dir, served_name=model, messages=messages,
            engine_fix=engine_fix, max_time=REQUEST_SECONDS[length],
        )
        if problem is not None or count is None or count <= 0:
            return "tokenize-failed"
        return count

    return longcontext.assemble(
        case, opinions, length, window, measure,
        margin=engine.NEEDLE_SIZING_MARGIN_TOKENS, fill_share=engine.NEEDLE_MIN_FILL,
        round_bound=engine.NEEDLE_SIZING_ROUNDS,
    )


def _run_case(
    context: RunContext, case: longcontext.Case, opinions: dict[str, longcontext.Opinion],
    length: int, window: int, screen: bool, engine_fix: str,
) -> CaseResult:
    model = context.served_model_name
    assert model is not None

    prompt = size_prompt(context.host, context.production_dir, model, case, opinions, length, window, engine_fix)
    if isinstance(prompt, str):
        return _failed(case.id, prompt)
    return _complete(context, case, prompt, length, window, screen)


def _line(row: CaseResult) -> str:
    if row.verdict == "fail":
        return f"{row.case_id}: fail {row.metrics['problem']}"
    m = row.metrics
    length, window = m["length"], m["window"]
    assert type(length) is int and type(window) is int
    floor, target = longcontext.band(
        length, window, margin=engine.NEEDLE_SIZING_MARGIN_TOKENS, fill_share=engine.NEEDLE_MIN_FILL,
    )
    return (
        f"{row.case_id}: {m['kind']} {m['reading']} prompt {m['prompt_tokens']} band {floor}-{target} "
        f"completion {m['completion_tokens']} depth {m['depth']} reached {m['depth_reached']:.3f} "
        f"fillers {m['fillers_sent']} skipped {m['fillers_skipped']} cut {m['fillers_cut']} "
        f"rounds {m['rounds']}"
    )


def _result(
    context: RunContext, cases: tuple[longcontext.Case, ...], screen: frozenset[str],
    length: int, window: int | Problem, rows: tuple[CaseResult, ...], engine_fix: str,
) -> SliceResult:
    right = {row.case_id for row in rows if row.metrics.get("score") == 1}

    def tally(name: str, ids: set[str]) -> str:
        return f"{name}: {len(ids & right)} of {len(ids)} right"

    counted = {row.case_id for row in rows if row.verdict == "pass"}
    lines = [
        f"model {context.served_model_name} length {length} window {window if isinstance(window, int) else 'unknown'}",
        tally("screen list", counted.intersection(screen)),
        tally("whole slice", counted),
    ]
    for kind in longcontext.KINDS:
        lines.append(tally(kind, {case.id for case in cases if case.kind == kind and case.id in counted}))
    lines.extend(_line(row) for row in rows)
    failures: dict[str, list[str]] = {}
    for row in rows:
        if row.verdict == "fail":
            failures.setdefault(str(row.metrics["problem"]), []).append(row.case_id)
    for code, ids in sorted(failures.items()):
        fix = _FIXES[code]
        if code == "window-below-length":
            shorter = [name for name, size in SLICE_NAMES.items() if isinstance(window, int) and size <= window]
            if shorter:
                fix = f"Run --slice {max(shorter, key=SLICE_NAMES.__getitem__)} or serve the requested length."
        elif code == "engine-failed" and (isinstance(window, Problem) or context.served_model_name is None):
            fix = report.apply_fix()
        elif code == "record-differs":
            fix = f"{fix} {record.reader_logs_fix(context.production_dir)}"
        elif code in {"engine-failed", "tokenize-failed", "count-differs", "reply-unread"}:
            fix = f"{fix} {engine_fix}"
        lines.extend(report.failure_lines(fix, f"{code}: {', '.join(ids)}."))
    return SliceResult(bool(rows) and not failures, "\n".join(lines), rows)


def runner_for(length: int) -> Callable[[LoadedSet, str, RunContext], SliceResult]:
    """Build the serial, single-repeat runner for one length."""

    def run(eval_set: LoadedSet, slice_name: str, context: RunContext) -> SliceResult:
        window = engine.running_window(context.host, context.production_dir)
        selected = select_cases(eval_set, slice_name)
        cases = tuple(longcontext.read_case(eval_set.cases_by_id[key]) for key in sorted(selected.counted))
        screen = frozenset(eval_set.slice_lists.get(slice_name, {}).get("screen", ()))
        engine_fix = f"Run {stack.logs_fix(context.production_dir, GENERATOR.service_name)}, then retry."

        def refuse(code: str) -> SliceResult:
            rows = tuple(_failed(case.id, code) for case in cases)
            for row in rows:
                context.progress(_line(row))
            return _result(context, cases, screen, length, window, rows, engine_fix)

        if isinstance(window, Problem) or context.served_model_name is None:
            return refuse("engine-failed")
        if window < length:
            return refuse("window-below-length")
        gathered = gather_opinions(context.host, context.production_dir, cases, eval_set)
        if isinstance(gathered, str):
            return refuse(gathered)
        results = []
        for case in cases:
            context.checkpoint()
            opinions = gathered(case)
            if isinstance(opinions, str):
                row = _failed(case.id, opinions)
            else:
                row = _run_case(context, case, opinions, length, window, case.id in screen, engine_fix)
            results.append(row)
            context.progress(_line(row))
        return _result(context, cases, screen, length, window, tuple(results), engine_fix)

    return run
