"""Draw seeded long-context cases from one production generation under the engine lock."""

import hashlib
import json
import random
import re
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Final, TextIO, cast

from gideon.evaluation import (
    evalset,
    longcontext,
    longcontext_slice,
    sampling,
    synthetic,
)
from gideon.evaluation.segmenter_slice import COURT_TYPES
from gideon.host import backuplock, courts, engine, nogpu, report, stack
from gideon.host.index import record as indexrecord
from gideon.host.index import sample as indexsample
from gideon.host.render.engine import GENERATOR
from gideon.host.render.worker import PIPELINE_VERSION
from gideon.host.sysio import PathLike, RealHost
from gideon.host.worker import bind
from tools import kits, recordread
from tools.kits import DraftError, DraftHost
from tools.longcontext import manifest
from tools.synthetic import draft

# exempt: starting case counts for the full set and its screen
DEFAULT_COUNT: Final[int] = 20
SCREEN_COUNTS: Final[tuple[int, ...]] = (4, 3, 3)
# exempt: an instrument's bound
MIN_OPINION_CHARS: Final[int] = 1000
MAX_OPINION_CHARS: Final[int] = 48_000
# exempt: a draw margin
SURPLUS_SHARE: Final[float] = .15
# exempt: bound the single record reply before collecting spans and duplicate memberships
_POOL_SIZE: Final[int] = 8192
# exempt: the court and decade strata and the case id format
_YEARS_PER_DECADE: Final[int] = 10
_ID_DIGITS: Final[int] = 3
# exempt: center each depth in its interval
_DEPTH_MIDPOINT: Final[float] = .5
# exempt: duplicate clusters shared by distinct opinions
_MIN_DUPLICATE_OPINIONS: Final[int] = 2
CASE_PATH: Final[str] = f"{longcontext.SUITE}/{longcontext.CATEGORY}.jsonl"
_RETRY_FIX: Final[str] = "Run sudo python3 -B -m tools.longcontext.draw with the same flags, then retry."
_SET_FIX: Final[str] = "Restore the checkout's eval set, then retry."

_POOL_SQL: Final[str] = """WITH eligible AS (
    SELECT gd.source_id, gd.canonical_text_sha256 AS sha256, d.doc_id, o.opinion_id,
           o.court, o.case_name, o.decided_date, o.cluster_id,
           row_number() OVER (
               PARTITION BY o.court, extract(year FROM o.decided_date)::int / :decade
               ORDER BY md5(:'seed' || gd.source_id), gd.source_id
           ) AS rank
    FROM generation_documents gd
    JOIN documents d ON d.doc_id = gd.doc_id AND d.profile = 'caselaw'
        AND d.status = 'ready' AND d.superseded_by IS NULL
        AND d.canonical_text_sha256 = gd.canonical_text_sha256
    JOIN opinions o ON o.doc_id = d.doc_id
    WHERE gd.gen_id = :'generation' AND gd.source_id = d.source || ':opinion:' || o.opinion_id::text
      AND o.case_name ~ '[^[:space:]]' AND o.decided_date IS NOT NULL
      AND NOT o.decided_date_is_approximate AND o.decided_date_contradicted IS NOT TRUE
    ORDER BY rank, md5(:'seed' || gd.source_id), gd.source_id LIMIT :pool_size
)
SELECT COALESCE(json_agg(to_json(pool)), '[]'::json)::text FROM (
    SELECT e.*,
      ARRAY(SELECT json_build_array(s.section_type, s.char_start, s.char_end)
            FROM sections s WHERE s.doc_id = e.doc_id AND s.pipeline = :'pipeline') AS sections,
      ARRAY(SELECT json_build_array(c.char_start, c.char_end,
                  CASE WHEN c.cite_type = 'statute' THEN c.key END)
            FROM citations c WHERE c.doc_id = e.doc_id AND c.pipeline = :'pipeline') AS citations,
      ARRAY(SELECT DISTINCT k.cluster_id FROM chunks c
            LEFT JOIN dupe_members m ON m.gen_id = :'generation' AND m.content_hash = c.content_hash
            JOIN dupe_clusters k ON k.gen_id = :'generation'
              AND k.cluster_id = COALESCE(m.cluster_id, c.content_hash)
              AND k.opinion_count >= :duplicate_opinions AND NOT k.boilerplate
            WHERE c.doc_id = e.doc_id AND c.pipeline = :'pipeline') AS duplicates
    FROM eligible e
) pool;
"""


@dataclass(frozen=True, slots=True)
class _Candidate:
    document: synthetic.DrawDocument
    cluster: int
    day: str
    name: str = field(repr=False)
    court_name: str = field(repr=False)
    sections: tuple[tuple[int, int], ...] = field(repr=False)
    spans: tuple[tuple[int, int], ...] = field(repr=False)
    duplicates: frozenset[str] = field(repr=False)

    def reference(self) -> dict[str, str]:
        return {"source_id": self.document.source_id, "sha256": self.document.sha256}


def _pool(io: DraftHost, rendered: PathLike, generation: str, seed: int,
          discards: Counter[str]) -> list[_Candidate]:
    sql = "\n".join((
        bind("generation", generation), bind("pipeline", PIPELINE_VERSION), bind("seed", str(seed)),
        bind("duplicate_opinions", str(_MIN_DUPLICATE_OPINIONS)),
        bind("decade", str(_YEARS_PER_DECADE)), bind("pool_size", str(_POOL_SIZE)), _POOL_SQL,
    ))
    rows = recordread.read_rows(io, rendered, "pool", sql)
    court_map = courts.load_court_map(courts.default_courts_path(), host=io).court_map
    if court_map is None:
        raise DraftError("pool", "court map cannot be loaded", f"{report.apply_fix()} Then retry.")
    candidates = {}
    try:
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError
            source = row["source_id"]
            match = recordread.SOURCE_ID.fullmatch(source)
            if (not match or int(match[2]) != row["opinion_id"] or source in candidates
                    or not kits.is_hex(row["doc_id"]) or not kits.is_hex(row["sha256"]) or type(row["cluster_id"]) is not int
                    or not row["case_name"].strip()):
                raise ValueError
            court = court_map.court(row["court"])
            if court is None:
                discards["court"] += 1
                continue
            decided = date.fromisoformat(row["decided_date"])
            keys = tuple(sorted({key for _, _, key in row["citations"] if key is not None}))
            document = synthetic.DrawDocument(
                source, row["sha256"], row["doc_id"], row["opinion_id"], row["court"],
                decided.year // _YEARS_PER_DECADE * _YEARS_PER_DECADE, keys,
            )
            candidates[source] = _Candidate(
                document, row["cluster_id"], decided.isoformat(), row["case_name"], court.name,
                tuple((left, right) for kind, left, right in row["sections"] if kind in COURT_TYPES),
                tuple((left, right) for left, right, _ in row["citations"]), frozenset(row["duplicates"]),
            )
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise DraftError("pool", "record reply has an unexpected row", recordread.record_fix(rendered)) from error
    order = synthetic.draw_order((item.document for item in candidates.values()), seed)
    return [candidates[item.source_id] for item in order]


def case_identifier(ordinal: int) -> str:
    """Format a suite id shared by the draw and intake."""
    return f"{longcontext.SUITE}-{ordinal:0{_ID_DIGITS}d}"


def _schedule(count: int, rng: random.Random) -> Iterator[tuple[str, float]]:
    per_kind, extra = divmod(count, len(longcontext.KINDS))
    for index, kind in enumerate(longcontext.KINDS):
        size = per_kind + int(index < extra)
        # Spread the screen across the grid before shuffling the two groups separately.
        depths = [(slot + _DEPTH_MIDPOINT) / size for slot in range(size)]
        slots = min(size, SCREEN_COUNTS[index])
        indices = {round(i * (size - 1) / max(1, slots - 1)) for i in range(slots)}
        screen = [depth for i, depth in enumerate(depths) if i in indices]
        depths = [depth for i, depth in enumerate(depths) if i not in indices]
        rng.shuffle(screen)
        rng.shuffle(depths)
        for depth in screen + depths:
            yield kind, depth


def _answer(item: _Candidate, text: str, kind: str, rng: random.Random) -> dict[str, Any] | None:
    if kind == "statute":
        keys = []
        for key in item.document.cites:
            try:
                longcontext.section(key)
            except ValueError:
                continue
            keys.append(key)
        return dict(item.reference(), key=rng.choice(keys)) if keys else None
    offsets = list(longcontext.sentences(text))
    rng.shuffle(offsets)
    for start, end in offsets:
        if not any(left <= start and end <= right for left, right in item.sections):
            continue
        if any(left < end and start < right for left, right in item.spans):
            continue
        quote = text[start:end]
        if text.find(quote) == text.rfind(quote):
            return dict(item.reference(), start=start, end=end)
    return None


def _reject(answer: _Candidate, filler: _Candidate, kind: str, fields: dict[str, Any],
            quote: str, text: str) -> str | None:
    if filler.cluster == answer.cluster:
        return "same-cluster"
    if filler.document.sha256 == answer.document.sha256 or filler.duplicates & answer.duplicates:
        return "duplicate"
    if kind == "date" and filler.day == answer.day:
        return "same-date"
    if quote and quote in text:
        return "same-quote"
    if kind == "statute":
        if fields["key"] in filler.document.cites:
            return "same-key"
        number = longcontext.section(fields["key"]).rsplit(" ", 1)[1]
        if re.search(rf"\b{re.escape(number)}\b", text):
            return "section-number"
    return None


def _cases(pool: list[_Candidate], *, count: int, seed: int, first: int, used: set[str],
           discards: Counter[str], read: Callable[[str], str], measure: Callable[[str], int],
           ) -> Iterator[tuple[dict[str, Any], int]]:
    rng = random.Random(seed)
    counts: dict[str, int] = {}
    threshold = max(longcontext.LENGTHS.values()) * (1 + SURPLUS_SHARE)

    def tokens(item: _Candidate, text: str, label: str) -> int:
        source = item.document.source_id
        if source not in counts:
            opinion = longcontext.Opinion(label, item.name, item.court_name, item.day, text)
            counts[source] = measure(longcontext.block(opinion))
        return counts[source]

    for ordinal, (kind, depth) in enumerate(_schedule(count, rng), first):
        case_id = case_identifier(ordinal)
        for answer in pool:
            cluster = f"opinion-cluster-{answer.cluster}"
            if cluster in used:
                discards["answer-cluster"] += 1
                continue
            text = read(answer.document.sha256)
            if not MIN_OPINION_CHARS <= len(text) <= MAX_OPINION_CHARS:
                discards["opinion-size"] += 1
                continue
            fields = _answer(answer, text, kind, rng)
            if fields is None:
                discards["no-section-key" if kind == "statute" else "no-sentence"] += 1
                continue
            quote = text[fields["start"]:fields["end"]] if kind != "statute" else ""
            label = longcontext.label(case_id, answer.document.source_id)
            total = tokens(answer, text, label)
            labels = {label}
            fillers = []
            for filler in pool:
                if filler is answer:
                    continue
                body = read(filler.document.sha256)
                reason = _reject(answer, filler, kind, fields, quote, body)
                label = longcontext.label(case_id, filler.document.source_id)
                if reason is None and label in labels:
                    reason = "label-collision"
                if reason:
                    discards[reason] += 1
                    continue
                labels.add(label)
                fillers.append(filler.reference())
                total += tokens(filler, body, label)
                if total > threshold:
                    break
            else:
                discards["short-pool"] += 1
                continue
            record = dict(zip(manifest.DRAFT_KEYS, (
                case_id, longcontext.SUITE, longcontext.CATEGORY, "legal", kind, depth, fields, fillers,
                answer.day if kind == "date" else None, ["drawn"], cluster, "",
            ), strict=True))
            longcontext.read_case(record)
            used.add(cluster)
            yield record, total
            break
        else:
            raise DraftError(
                "cases", "the pool holds no eligible answer for a case",
                "Draw with another --seed or a larger generation, then retry.",
            )


def _line(value: dict[str, Any]) -> bytes:
    return (json.dumps(value, separators=(",", ":")) + "\n").encode("ascii")


def _generation(io: DraftHost, rendered_dir: PathLike, name: str | None) -> indexrecord.GenerationRow:
    """Select production's live case-law generation, or a named built or live one."""

    fix = "Name a built or live production caselaw generation with --generation, then retry."
    rows = indexrecord.read_generations(io, rendered_dir, command_path="index report")
    if isinstance(rows, report.Problem):
        raise DraftError("generation", rows.problem, f"{report.apply_fix()} {rows.fix}")
    candidates = [
        row for row in rows if row.collection == "caselaw"
        and not row.gen_id.endswith(f"__{indexsample.SAMPLE_SUFFIX}")
        and (row.state == "live" if name is None else row.gen_id == name and row.state in {"built", "live"})
    ]
    if not candidates:
        raise DraftError("generation", "no eligible production caselaw generation is recorded", fix)
    if len(candidates) > 1:
        raise DraftError("generation", "more than one caselaw generation matches", fix)
    if not candidates[0].corpus_lockfile:
        raise DraftError("generation", "the generation records no corpus lockfile", fix)
    return candidates[0]


def _start(io: DraftHost, checkout: Path, out: Path) -> tuple[tuple[int, str] | None, int, set[str]]:
    if io.geteuid() != 0:
        raise DraftError("start", "root privileges are required", _RETRY_FIX)
    if nogpu.is_no_gpu_host(io):
        raise DraftError("start", "this host has no GPU", sampling.no_gpu_fix("the draw"))
    try:
        kits.check_output(out, checkout)
    except DraftError as error:
        raise DraftError("start", error.problem, error.fix) from error
    if out.exists() or out.is_symlink():
        raise DraftError("start", "output path exists", kits.OUTPUT_FIX)
    root = checkout / evalset.SET_ROOT
    loaded = evalset.load_set(root).loaded
    if loaded is None:
        raise DraftError("start", "evaluation set cannot be loaded", _SET_FIX)
    try:
        pin = kits.pin_file(root / CASE_PATH)
    except OSError as error:
        raise DraftError("start", "case file cannot be read", _SET_FIX) from error
    first = 1 + max((int(key.rsplit("-", 1)[1]) for key in loaded.cases_by_id
                     if key.startswith(longcontext.SUITE + "-")), default=0)
    used = {str(loaded.cases_by_id[key]["cluster_id"]) for key in loaded.active_ids
            if loaded.cases_by_id[key]["suite"] == longcontext.SUITE}
    return pin, first, used


@contextmanager
def engine_stage(
    io: DraftHost, command: str, work: str, *, rendered_dir: PathLike, site_path: PathLike, models_path: PathLike,
    now: Callable[[], datetime], force: bool, sleep: Callable[[float], None], stdout: TextIO,
) -> Iterator[tuple[sampling.CheckedTarget, int]]:
    """Keep the generator locked from the target check through the command's last stage."""
    claim = backuplock.claim(io, command=f"tools.longcontext.{command}", now=now(), lock=backuplock.ENGINE_LOCK)
    if claim.refusal is not None:
        raise DraftError("engine", claim.refusal.detail, claim.refusal.fix)
    try:
        checked = sampling.check_target(
            io, rendered_dir, site_path, models_path,
            tool=work, work=work, instant=now(), force=force, sleep=sleep,
        )
        if isinstance(checked, report.Problem):
            raise DraftError("engine", checked.problem, checked.fix)
        print(f"window: {checked.window_detail}", file=stdout, flush=True)
        window = engine.running_window(io, rendered_dir)
        if isinstance(window, report.Problem):
            raise DraftError("engine", window.problem, window.fix)
        print(f"engine served window {window}", file=stdout, flush=True)
        yield checked, window
    finally:
        backuplock.release_claim(io, claim, lock=backuplock.ENGINE_LOCK)


def _run(io: DraftHost, *, checkout: Path, out: Path, count: int, seed: int, generation: str | None,
         rendered_dir: PathLike, site_path: PathLike, models_path: PathLike, now: Callable[[], datetime],
         force: bool, sleep: Callable[[float], None], stdout: TextIO) -> None:
    pin, first, used = _start(io, checkout, out)
    print(f"start seed={seed} count={count} first={first}", file=stdout, flush=True)
    with engine_stage(
        io, "draw", "the draw", rendered_dir=rendered_dir, site_path=site_path, models_path=models_path,
        now=now, force=force, sleep=sleep, stdout=stdout,
    ) as (checked, window):
        model = checked.target.served_model_name
        selected = _generation(io, rendered_dir, generation)
        print(f"generation {selected.state}", file=stdout, flush=True)
        discards: Counter[str] = Counter()
        pool = _pool(io, rendered_dir, selected.gen_id, seed, discards)
        print(f"pool opinions {len(pool)}", file=stdout, flush=True)
        engine_fix = f"Run {stack.logs_fix(rendered_dir, GENERATOR.service_name)}, then retry."

        def read(digest: str) -> str:
            body = longcontext_slice.read_text(io, digest)
            if isinstance(body, report.Problem):
                raise DraftError("cases", body.problem, body.fix)
            return body

        def measure(block: str) -> int:
            if now() >= checked.end:
                raise DraftError("cases", "the window ended before the draw finished", _RETRY_FIX)
            value, failure = engine.tokenize(
                io, rendered_dir, served_name=model, messages=[{"role": "user", "content": block}],
                engine_fix=engine_fix,
            )
            if failure is not None:
                # The engine's own error text may echo the block, so only a fixed word is printed.
                raise DraftError("cases", "tokenize-failed", failure.fix)
            if value is None or value <= 0:
                raise DraftError("cases", "tokenizer returned no positive count", engine_fix)
            return value

        lines = []
        entries = []
        for case, tokens in _cases(pool, count=count, seed=seed, first=first, used=used,
                                   discards=discards, read=read, measure=measure):
            line = _line(case)
            lines.append(line)
            entries.append(dict(zip(manifest.ENTRY_KEYS, (
                case["id"], case["kind"], len(case["fillers"]) + 1, tokens, hashlib.sha256(line).hexdigest(),
            ), strict=True)))
            print(f"cases {case['id']} {case['kind']} opinions {len(case['fillers']) + 1} tokens {tokens}",
                  file=stdout, flush=True)
        payload = b"".join(lines)
        document = dict(zip(manifest.MANIFEST_KEYS, (
            manifest.MANIFEST_FORMAT, longcontext.DEFINITION_ID, pin, seed, selected.gen_id,
            selected.corpus_lockfile, model, window, entries,
            {key: discards[key] for key in manifest.DISCARD_REASONS}, hashlib.sha256(payload).hexdigest(),
        ), strict=True))
        try:
            owner = kits.owner_of(out)
            kits.make_directory(out, owner)
            kits.write_atomic(out / "drafts.jsonl", payload, owner=owner)
            kits.write_atomic(out / "manifest.json", _line(document), owner=owner)
        except OSError as error:
            raise DraftError("write", "draft cannot be written", kits.OUTPUT_FIX) from error
        refused = " ".join(f"{key} {discards[key]}" for key in manifest.DISCARD_REASONS)
        print(f"write cases {len(entries)} refused {refused}", file=stdout, flush=True)


def main(argv: Sequence[str] | None = None, *, host: DraftHost | None = None,
         root: Path | None = None, rendered_dir: PathLike = draft.RENDERED_DIR,
         site_path: PathLike = draft.SITE_PATH, models_path: PathLike | None = None,
         clock: Callable[[], datetime] | None = None, sleep: Callable[[float], None] = time.sleep,
         stdout: TextIO | None = None, stderr: TextIO | None = None) -> int:
    """Run a production draw with content-free stage rows."""
    output = sys.stdout if stdout is None else stdout
    errors = sys.stderr if stderr is None else stderr
    parser = kits.ArgumentParser("longcontext draw", errors, "start refused invalid-arguments")
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--count", type=int, default=DEFAULT_COUNT)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--generation")
    parser.add_argument("--force", action="store_true", help="start the draw outside the quiet window")
    try:
        args = parser.parse_args(argv)
        if not 0 <= args.seed <= sampling.MAX_SEED or args.count <= 0:
            parser.error("invalid-count-or-seed")
    except SystemExit as error:
        return int(error.code) if isinstance(error.code, int) else 2
    checkout = draft.DEFAULT_ROOT if root is None else root
    try:
        _run(
            cast(DraftHost, RealHost()) if host is None else host, checkout=checkout,
            out=args.out, count=args.count, seed=args.seed, generation=args.generation,
            rendered_dir=rendered_dir, site_path=site_path,
            models_path=checkout / "models.lock" if models_path is None else models_path,
            now=clock or (lambda: datetime.now(UTC)), force=args.force, sleep=sleep, stdout=output,
        )
    except DraftError as error:
        print(f"{error.stage} refused: {error.problem}", file=errors)
        print(f"Fix: {error.fix}", file=errors)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
