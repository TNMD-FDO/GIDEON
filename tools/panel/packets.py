"""Build a synthesis panel packet from a kept run, or draw a second reader's packet from the first."""

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass, field, replace
from html import escape
from pathlib import Path
from string import Template
from tempfile import TemporaryDirectory
from typing import Final, TextIO, TypedDict, cast

from gideon.evaluation import evalset, kept_answers, panel_record
from gideon.evaluation.judgments import ATTORNEY_ROLE_PATTERN
from gideon.host.index.sample import source_id
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike, RealHost
from tools import kits, ownership, recordread
from tools.panel import (
    DIGEST_PREFIX_LENGTH,
    MANIFEST_KEYS,
    PACKET_FORMAT,
    hash_json,
    packet_digest,
)
from tools.panel.manifest import Manifest, ManifestError, load_manifest

DEFAULT_ROOT: Final = Path(__file__).resolve().parents[2]
TEMPLATE_PATH: Final = Path(__file__).with_name("templates") / "packet.html"
_COMMAND: Final = "sudo python3 -B -m tools.panel.packets"
_SLICE: Final = "research-qa-synthesis"
_KEPT_FIX: Final = "Use the original kept answers file for the selected synthesis run, then retry."
_RUN_FIX: Final = "Use the id of the recorded synthesis run named in the kept file, then retry."
_SET_FIX: Final = "Run from the checkout of the release that made the evaluation run, then retry."
_FIRST_MANIFEST_FIX: Final = "Use the first reader's original packet manifest, then retry."
_FIRST_KEPT_FIX: Final = "Use the kept answers file the first packet was built from, then retry."
_FIRST_RECORD_FIX: Final = "Use the first packet's original manifest and kept answers file, then retry."
_ROW: Final = re.compile(r"<!-- row:(\w+) -->(.*?)<!-- end-row:\1 -->", re.DOTALL)
# exempt: a starting share from the grading research, one item in three of each part blind.
_BLIND_SHARE: Final[int] = 3
_REASON_SENTENCES: Final = (
    "The reference is wrong or incomplete.",
    "The judge misjudged the answer itself.",
    "Evidence the judge did not see decides the issue.",
    "The judge and I read the rubric differently.",
    "I made a mistake in my grade.",
)


@dataclass(frozen=True, slots=True)
class _Rubric:
    guidance: str
    choices: tuple[tuple[int, str], ...]


_RUBRICS: Final = {
    "synthesis@1": _Rubric(
        "Length earns nothing. Claims beyond the reference that carry no source are marked down.",
        (
            (3, "An answer faithful and complete against the reference"),
            (2, "An answer that is right with a gap"),
            (1, "An answer that is related but materially incomplete or partly wrong"),
            (0, "An answer that is wrong or contradicts the reference"),
        ),
    ),
    "synthesis@2": _Rubric(
        "Length earns nothing. Apply these tests in order, with the lowest score cap governing.",
        (
            (0, "The candidate contradicts the reference on a point the question asks for, or does not address the question"),
            (1, "The candidate states claims the reference does not support and that carry no source, "
                "or pads itself with length that adds none of the reference's points"),
            (2, "The candidate states nothing wrong but omits a key point of the reference"),
            (3, "None of these tests apply"),
        ),
    ),
}


@dataclass(frozen=True, slots=True)
class _Pick:
    answer: kept_answers.KeptAnswer
    part: str
    score: int
    arm: str


class _PassageText(TypedDict):
    number: int
    caption: str
    text: str


class _GoldPassage(TypedDict):
    caption: str
    text: str


class _JudgeReading(TypedDict):
    grade: int
    failure_modes: list[str]
    reason: str


@dataclass(frozen=True, slots=True)
class _Item:
    ordinal: int
    question: str = field(repr=False)
    reference: str = field(repr=False)
    answer: str = field(repr=False)
    passages: tuple[_PassageText, ...] = field(repr=False)
    rubric: _Rubric
    judge: _JudgeReading = field(repr=False)
    arm: str
    basis: str
    gold_passage: _GoldPassage | None = field(repr=False)

    def content_hash(self) -> str:
        return hash_json(asdict(self))


def _prepare(host: Host, root: Path, options: argparse.Namespace) -> tuple[Path, Path, Path]:
    if host.geteuid() != 0:
        raise kits.DraftError("kept", "root privileges are required", f"Run {_COMMAND} with the packet arguments.")
    if ATTORNEY_ROLE_PATTERN.fullmatch(options.reader) is None:
        raise kits.DraftError("kept", "reader is not an attorney role id", "Use a CHU or TRAD attorney role id with --reader.")
    if options.first is None:
        if options.run is None:
            raise kits.DraftError(
                "kept", "--run is required for a first-reader packet",
                "Pass the recorded synthesis run id with --run, then retry.",
            )
        if options.enriched is None:
            raise kits.DraftError(
                "draw", "--enriched is required for a first-reader packet",
                "Pass the failure-enriched count with --enriched, then retry.",
            )
        if options.random < 0 or options.enriched < 0:
            raise kits.DraftError("draw", "draw counts cannot be negative", "Set --random and --enriched to non-negative counts.")
    elif options.run is not None or options.enriched is not None:
        raise kits.DraftError(
            "first", "--run and --enriched cannot be used with --first",
            f"Use {_COMMAND} <kept file> --first <manifest> --reader <role id> --random <n> --seed <int> --out <dir> "
            "[--rehearsal] and retry.",
        )
    try:
        checkout = root.expanduser().resolve()
        kept_path = options.kept.expanduser().resolve()
    except (OSError, ValueError, RuntimeError) as error:
        raise kits.DraftError("kept", "kept file path cannot be resolved", _KEPT_FIX) from error
    if kept_path.is_relative_to(checkout):
        raise kits.DraftError("kept", "kept file is inside the checkout", "Move the kept file outside the checkout and retry.")
    try:
        out = options.out.expanduser().resolve()
        kits.check_output(out, checkout)
    except (OSError, ValueError, RuntimeError) as error:
        raise kits.DraftError("write", "output path cannot be resolved", kits.OUTPUT_FIX) from error
    return checkout, kept_path, out


def _read_first(path: Path, checkout: Path, *, reader: str, rehearsal: bool) -> Manifest:
    try:
        path = path.expanduser().resolve()
    except (OSError, ValueError, RuntimeError) as error:
        raise kits.DraftError("first", "first manifest path cannot be resolved", _FIRST_MANIFEST_FIX) from error
    if path.is_relative_to(checkout):
        raise kits.DraftError(
            "first", "first manifest is inside the checkout", "Move the first packet's manifest outside the checkout, then retry.",
        )
    try:
        first = load_manifest(path)
    except ManifestError as error:
        raise kits.DraftError("first", error.problem, error.fix) from error
    if first.kind == panel_record.SECOND_READER:
        raise kits.DraftError("first", "the manifest is for a second-reader packet", _FIRST_MANIFEST_FIX)
    first_is_rehearsal = first.kind == panel_record.REHEARSAL
    if rehearsal != first_is_rehearsal:
        action = "Pass" if first_is_rehearsal else "Remove"
        raise kits.DraftError(
            "first", "--rehearsal does not match the first packet's kind",
            f"{action} --rehearsal for this first packet, then retry.",
        )
    if reader == first.reader:
        raise kits.DraftError(
            "first", "the second reader is the first packet's reader",
            "Use a different attorney's role id with --reader, then retry.",
        )
    return first


def _read_kept(
    path: Path, run_id: str, *, run_fix: str,
) -> tuple[kept_answers.KeptHeader, tuple[kept_answers.KeptAnswer, ...], kept_answers.KeptPin]:
    try:
        is_file = path.is_file()
    except OSError as error:
        raise kits.DraftError("kept", "kept input cannot be checked", _KEPT_FIX) from error
    if not is_file:
        raise kits.DraftError("kept", "kept input is not a readable file", _KEPT_FIX)
    kept = kept_answers.read(path)
    if kept.findings:
        details = ", ".join(str(finding) for finding in kept.findings)
        raise kits.DraftError("kept", f"{len(kept.findings)} findings ({details})", _KEPT_FIX)
    assert kept.header is not None and kept.pin is not None
    if kept.header.run_id != run_id or kept.header.slice != _SLICE:
        raise kits.DraftError("kept", "kept header does not name the selected synthesis run", run_fix)
    if kept.header.judge_prompt not in _RUBRICS:
        raise kits.DraftError("kept", "judge prompt has no packet grading scale", "Use a kept run with a supported synthesis judge prompt.")
    return kept.header, kept.answers, kept.pin


def _identities(cases: set[tuple[str, int]]) -> str:
    return ", ".join(f"{case_id!r}/{repeat}" for case_id, repeat in sorted(cases)) or "none"


def _hold_record(
    host: Host, production_dir: PathLike, header: kept_answers.KeptHeader,
    answers: Sequence[kept_answers.KeptAnswer], pin: kept_answers.KeptPin, *, rehearsal: bool, first: Manifest | None,
) -> panel_record.RunGradings:
    run = panel_record.read_gradings(host, production_dir, header.run_id)
    if isinstance(run, Problem):
        raise kits.DraftError("record", run.problem, run.fix)
    if run is None or run.slice != header.slice:
        raise kits.DraftError("record", "selected run has no matching recorded synthesis run", _RUN_FIX)
    if first is not None and (run.started_at, run.product_version, run.stack, header.judge_prompt, run.kept_pin) != (
        first.run_started_at, first.product_version, first.stack, first.judge_prompt, first.kept_pin,
    ):
        raise kits.DraftError(
            "record", "run identity, judge prompt, or recorded kept pin differs from the first manifest", _FIRST_RECORD_FIX,
        )
    if run.kept_pin is None and not rehearsal:
        raise kits.DraftError("record", "run has no recorded kept pin", "Use a pinned run or pass --rehearsal to try the kit.")
    if run.kept_pin is not None and run.kept_pin != pin:
        raise kits.DraftError("record", "kept file does not match the recorded pin", _KEPT_FIX)

    kept = {(answer.case_id, answer.repeat): answer.judge for answer in answers}
    recorded = {(grading.case_id, grading.repeat): grading for grading in run.gradings}
    missing, extra = recorded.keys() - kept.keys(), kept.keys() - recorded.keys()
    if missing or extra:
        raise kits.DraftError(
            "record", f"graded case set differs ({len(missing)} missing: {_identities(missing)} | "
            f"{len(extra)} extra: {_identities(extra)})", _KEPT_FIX,
        )
    differing = {
        identity for identity, grading in recorded.items()
        if kept[identity]["prompt"] != grading.prompt or kept[identity].get("score") != grading.score
    }
    if differing:
        raise kits.DraftError("record", f"{len(differing)} gradings differ ({_identities(differing)})", _KEPT_FIX)
    return run


def _order_picks(picks: Iterable[_Pick], *, domain: str, seed: int) -> tuple[_Pick, ...]:
    return tuple(sorted(picks, key=lambda pick: (
        hash_json([domain, seed, pick.answer.case_id, pick.answer.repeat]), pick.answer.case_id, pick.answer.repeat,
    )))


def _draw(
    answers: Sequence[kept_answers.KeptAnswer], *, seed: int, random_count: int, enriched_count: int,
) -> tuple[tuple[_Pick, ...], dict[str, int], str]:
    eligible = [(answer, cast(int, answer.judge["score"])) for answer in answers if "score" in answer.judge]
    eligible.sort(key=lambda item: (
        hash_json([seed, item[0].case_id, item[0].repeat]), item[0].case_id, item[0].repeat,
    ))
    shown, blind = panel_record.ARMS
    random = [_Pick(answer, panel_record.RANDOM, score, shown) for answer, score in eligible[:random_count]]
    enriched = [
        _Pick(answer, panel_record.FAILURE_ENRICHED, score, shown)
        for answer, score in eligible[random_count:] if score < panel_record.RIGHT_FLOOR
    ][:enriched_count]
    counts = {panel_record.RANDOM: len(random), panel_record.FAILURE_ENRICHED: len(enriched)}
    detail = (
        f"random {len(random)}/{random_count}, failure-enriched {len(enriched)}/{enriched_count}, "
        f"failed gradings {len(answers) - len(eligible)}"
    )
    if not random:
        raise kits.DraftError("draw", f"random part is empty ({detail})", "Ask for at least one random item from a run with scored answers.")

    picks = (*random, *enriched)
    targets = {part: (count + _BLIND_SHARE // 2) // _BLIND_SHARE for part, count in counts.items()}
    by_case: dict[str, Counter[str]] = defaultdict(Counter)
    for pick in picks:
        by_case[pick.answer.case_id][pick.part] += 1
    blind_counts: Counter[str] = Counter()
    blind_cases: set[str] = set()
    for case_id in sorted(by_case, key=lambda case: (hash_json(["arm", seed, case]), case)):
        proposed = blind_counts + by_case[case_id]
        if all(proposed[part] <= target for part, target in targets.items()):
            blind_counts = proposed
            blind_cases.add(case_id)
    detail += ", " + ", ".join(f"{part} {blind} {blind_counts[part]}/{target}" for part, target in targets.items())
    marked = (replace(pick, arm=blind) if pick.answer.case_id in blind_cases else pick for pick in picks)
    return _order_picks(marked, domain="display", seed=seed), counts, detail


def _draw_second(
    first: Manifest, answers: Sequence[kept_answers.KeptAnswer], *, seed: int, random_count: int,
) -> tuple[tuple[_Pick, ...], dict[str, int], str]:
    random_items = [item for item in first.items if item.part == panel_record.RANDOM]
    available = len(random_items)
    if not 1 <= random_count <= available:
        raise kits.DraftError(
            "draw", "requested count is outside the first packet's random part",
            f"Ask for at least one item and at most the first packet's {available} random items, then retry.",
        )
    kept = {(answer.case_id, answer.repeat): answer for answer in answers}
    candidates: list[_Pick] = []
    for item in random_items:
        answer = kept.get((item.case_id, item.repeat))
        if answer is not None and answer.judge.get("score") == item.judge_grade:
            candidates.append(_Pick(answer, item.part, item.judge_grade, item.arm))
    if missing := available - len(candidates):
        raise kits.DraftError(
            "draw", f"{missing} first packet items are missing from the kept file or have a different judge grade",
            _FIRST_RECORD_FIX,
        )

    selected = _order_picks(candidates, domain=panel_record.SECOND_READER, seed=seed)[:random_count]
    counts = {panel_record.RANDOM: len(selected), panel_record.FAILURE_ENRICHED: 0}
    arms = Counter(pick.arm for pick in selected)
    detail = f"random {len(selected)}/{available}, " + ", ".join(f"{arm} {arms[arm]}" for arm in panel_record.ARMS)
    return _order_picks(selected, domain="display", seed=seed), counts, detail


def _gold_captions(host: Host, production_dir: PathLike, sources: set[str]) -> dict[str, str]:
    if not sources:
        return {}
    # The facts reader projects by source id. The packet needs only captions.
    rows = [(source, "", "") for source in sorted(sources)]
    try:
        facts = recordread.opinion_facts(host, production_dir, rows, source_id_fix=_SET_FIX)
    except kits.DraftError as error:
        raise kits.DraftError("gold", error.problem, error.fix) from error
    captions = {
        source_id(opinion.source, opinion.opinion_id): recordread.opinion_caption(opinion)
        for opinion in facts.values()
    }
    if missing := sources - captions.keys():
        raise kits.DraftError(
            "gold", f"the record does not hold facts for source {min(missing)}", recordread.record_fix(production_dir),
        )
    return captions


def _gold(
    host: Host, production_dir: PathLike, checkout: Path, picks: Sequence[_Pick], recorded_digest: str,
    *, rehearsal: bool, first_set_digest: str | None, stdout: TextIO,
) -> tuple[str, dict[str, _GoldPassage]]:
    result = evalset.load_set(checkout / evalset.SET_ROOT)
    loaded = result.loaded
    if not result.ok or loaded is None:
        raise kits.DraftError("gold", "the evaluation set has findings", _SET_FIX)
    if first_set_digest is not None and loaded.digest != first_set_digest:
        raise kits.DraftError(
            "gold", "the evaluation set differs from the first packet's set",
            "Run from the checkout the first packet was built from, then retry.",
        )
    differs = loaded.digest != recorded_digest
    if differs and not rehearsal:
        raise kits.DraftError("gold", "the evaluation set differs from the recorded run's set", _SET_FIX)
    cases = {pick.answer.case_id for pick in picks}
    if missing := cases - loaded.cases_by_id.keys():
        raise kits.DraftError(
            "gold", f"the evaluation set does not hold cases {', '.join(sorted(missing))}", _SET_FIX,
        )

    spans: dict[str, tuple[str, str]] = {}
    for case_id in sorted(cases):
        case_spans = cast(Sequence[Mapping[str, object]], loaded.cases_by_id[case_id].get("gold", ()))
        if len(case_spans) > 1:
            raise kits.DraftError(
                "gold", f"case {case_id} has more than one gold span",
                "Choose a seed or run that draws cases with at most one gold span each, then retry.",
            )
        if case_spans:
            span = case_spans[0]
            spans[case_id] = cast(str, span["source_id"]), cast(str, span["quote"])
    captions = _gold_captions(host, production_dir, {source for source, _ in spans.values()})
    passages: dict[str, _GoldPassage] = {
        case_id: {"caption": captions[source], "text": quote}
        for case_id, (source, quote) in spans.items()
    }
    gold_basis, evidence_basis = panel_record.BASES
    gold_count = sum(pick.answer.case_id in passages for pick in picks)
    status = ", set differs from the recorded run's set" if differs else ""
    print(
        f"gold: ok → {gold_basis} {gold_count}, {evidence_basis} {len(picks) - gold_count}, "
        f"set digest {loaded.digest}{status}", file=stdout,
    )
    return loaded.digest, passages


def _item(ordinal: int, pick: _Pick, rubric: _Rubric, gold_passage: _GoldPassage | None) -> _Item:
    answer = pick.answer
    gold_basis, evidence_basis = panel_record.BASES
    return _Item(
        ordinal, answer.question, answer.reference, answer.answer,
        tuple({"number": passage.number, "caption": passage.caption, "text": passage.text} for passage in answer.passages),
        rubric, {"grade": pick.score, "failure_modes": cast(list[str], answer.judge["failure_modes"]),
                 "reason": cast(str, answer.judge["reason"])},
        pick.arm, evidence_basis if gold_passage is None else gold_basis, gold_passage,
    )


def _page_json(value: object) -> str:
    return json.dumps(value, separators=(",", ":")).replace("<", r"\u003c")


def _render_page(items: Sequence[_Item], *, reader: str, rehearsal: bool, digest: str) -> bytes:
    source = TEMPLATE_PATH.read_text(encoding="utf-8")
    rows = {match[1]: Template(match[2]) for match in _ROW.finditer(source)}
    body = Template(_ROW.sub("", source))
    shown, blind = panel_record.ARMS
    holds, wrong = panel_record.REFERENCE_CHECKS
    no_gold = rows["no_gold"].substitute()
    gold_template = rows["gold_passage"].substitute(CAPTION="", TEXT="")
    code_choices = "".join(
        rows["code"].substitute(CODE=escape(code), WORDS=escape(words))
        for code, words in zip(panel_record.REASON_CODES, _REASON_SENTENCES, strict=True)
    )
    rendered_items: list[str] = []
    blind_references: dict[int, dict[str, object]] = {}
    for item in items:
        ordinal = str(item.ordinal)
        passages = "".join(rows["passage"].substitute(
            NUMBER=str(passage["number"]), CAPTION=escape(passage["caption"]), TEXT=escape(passage["text"]),
        ) for passage in item.passages)
        grades = "".join(rows["grade"].substitute(ORDINAL=ordinal, GRADE=str(grade), WORDS=escape(words))
                         for grade, words in item.rubric.choices)
        content = rows["item_content"].substitute(ANSWER=escape(item.answer), PASSAGES=passages, GRADES=grades)
        check = rows["check"].substitute(ORDINAL=ordinal, HOLDS=escape(holds), WRONG=escape(wrong))
        if item.arm == shown:
            gold_passage = item.gold_passage
            basis = no_gold if gold_passage is None else rows["gold_passage"].substitute(
                CAPTION=escape(gold_passage["caption"]), TEXT=escape(gold_passage["text"]),
            )
            rendered_items.append(rows["shown_item"].substitute(
                ORDINAL=ordinal, ARM=escape(shown), QUESTION=escape(item.question), REFERENCE=escape(item.reference),
                BASIS=basis, CHECK=check, CONTENT=content,
            ))
        else:
            blind_references[item.ordinal] = {"reference": item.reference, "gold_passage": item.gold_passage}
            rendered_items.append(rows["blind_item"].substitute(
                ORDINAL=ordinal, ARM=escape(blind), QUESTION=escape(item.question), CHECK=check, CONTENT=content,
            ))
    return body.substitute(
        TITLE="Synthesis panel rehearsal" if rehearsal else "Synthesis panel",
        READER=escape(reader), DIGEST=digest, PREFIX=digest[:DIGEST_PREFIX_LENGTH], GUIDANCE=escape(items[0].rubric.guidance),
        ITEM_COUNT=str(len(items)), ITEMS="".join(rendered_items),
        JUDGE_JSON=_page_json([item.judge for item in items]), BLIND_JSON=_page_json(blind_references),
        ARMS_JSON=_page_json(panel_record.ARMS), CHECKS_JSON=_page_json(panel_record.REFERENCE_CHECKS),
        CODES_JSON=_page_json(panel_record.REASON_CODES), RIGHT_FLOOR=str(panel_record.RIGHT_FLOOR),
        GOLD_TEMPLATE=gold_template, NO_GOLD=no_gold, CODE_CHOICES=code_choices,
    ).encode("utf-8")


def _publish(out: Path, page: bytes, manifest: bytes) -> None:
    owner = ownership.sudo_ids() or kits.owner_of(out)
    missing_parents = [path for path in out.parents if not path.exists()]
    published = False
    try:
        kits.make_directory(out.parent, owner)
        with TemporaryDirectory(prefix=".panel-", dir=out.parent) as directory:
            staging = Path(directory)
            kits.write_atomic(staging / "packet.html", page, owner=owner, new_mode=0o600)
            kits.write_atomic(staging / "manifest.json", manifest, owner=owner)
            os.chown(staging, *owner)
            staging.replace(out)
            published = True
    finally:
        if not published:
            for path in missing_parents:
                with suppress(OSError):
                    path.rmdir()


def _write_packet(
    out: Path, header: kept_answers.KeptHeader, run: panel_record.RunGradings, picks: Sequence[_Pick],
    *, set_digest: str, kept_file_pin: kept_answers.KeptPin, gold_passages: Mapping[str, _GoldPassage],
    first: Manifest | None, rehearsal: bool, reader: str, seed: int, asked: dict[str, int], drawn: dict[str, int],
) -> str:
    originals = {} if first is None else {(item.case_id, item.repeat): item for item in first.items}
    rubric = _RUBRICS[header.judge_prompt]
    items: list[_Item] = []
    differing: list[int] = []
    for ordinal, pick in enumerate(picks, 1):
        original = originals[(pick.answer.case_id, pick.answer.repeat)] if first is not None else None
        item = _item(ordinal if original is None else original.ordinal, pick, rubric, gold_passages.get(pick.answer.case_id))
        if original is not None and item.content_hash() != original.content_hash:
            differing.append(original.ordinal)
        items.append(item)
    if differing:
        ordinals = ", ".join(map(str, sorted(differing)))
        raise kits.DraftError(
            "write", f"{len(differing)} items differ from the first packet's content (first packet ordinals: {ordinals})",
            "Use the kept answers file and checkout the first packet was built from, then retry.",
        )
    kind = panel_record.REHEARSAL if rehearsal else panel_record.SITTING
    if first is not None:
        items = [replace(item, ordinal=ordinal) for ordinal, item in enumerate(items, 1)]
        kind = panel_record.SECOND_READER
    manifest: dict[str, object] = {
        "packet_format": PACKET_FORMAT, "kind": kind, "run_id": header.run_id,
        "run_started_at": run.started_at.isoformat(), "product_version": run.product_version, "stack": run.stack,
        "kept_pin": None if run.kept_pin is None else asdict(run.kept_pin),
        "judge_prompt": header.judge_prompt, "reader": reader, "seed": seed, "set_digest": set_digest,
        "first_digest": None if first is None else first.digest, "kept_file_pin": asdict(kept_file_pin),
        "items": [
            {"ordinal": item.ordinal, "case_id": pick.answer.case_id, "repeat": pick.answer.repeat,
             "part": pick.part, "judge_grade": pick.score, "arm": item.arm, "basis": item.basis,
             "content_hash": item.content_hash()}
            for item, pick in zip(items, picks, strict=True)
        ],
        "asked": asked, "drawn": drawn,
    }
    digest = packet_digest(manifest)
    manifest["digest"] = digest
    try:
        page = _render_page(items, reader=reader, rehearsal=rehearsal, digest=digest)
    except (OSError, KeyError, ValueError) as error:
        raise kits.DraftError("write", "packet template could not be rendered", "Restore the kit's packet template, then retry.") from error
    payload = json.dumps({key: manifest[key] for key in MANIFEST_KEYS}, separators=(",", ":")) + "\n"
    try:
        _publish(out, page, payload.encode("utf-8"))
    except OSError as error:
        raise kits.DraftError(
            "write", "packet files could not be published", "Choose a writable, empty output directory outside the checkout.",
        ) from error
    return digest


def _run(
    host: Host, production_dir: PathLike, checkout: Path, kept_path: Path, out: Path,
    options: argparse.Namespace, stdout: TextIO,
) -> None:
    first = None
    if options.first is not None:
        first = _read_first(options.first, checkout, reader=options.reader, rehearsal=options.rehearsal)
        first_random_count = sum(item.part == panel_record.RANDOM for item in first.items)
        print(f"first: ok → {first.kind}, {first.digest[:DIGEST_PREFIX_LENGTH]}, random {first_random_count}", file=stdout)

    if first is None:
        header, answers, pin = _read_kept(kept_path, options.run, run_fix=_RUN_FIX)
    else:
        header, answers, pin = _read_kept(kept_path, first.run_id, run_fix=_FIRST_KEPT_FIX)
        if pin != first.kept_file_pin:
            raise kits.DraftError("kept", "kept file differs from the first packet's kept file pin", _FIRST_KEPT_FIX)
    print(f"kept: ok → {len(answers)} answers", file=stdout)
    run = _hold_record(host, production_dir, header, answers, pin, rehearsal=options.rehearsal, first=first)
    pin_status = "unpinned rehearsal" if run.kept_pin is None else "kept pin matches"
    print(f"record: ok → {len(run.gradings)} gradings match, {pin_status}", file=stdout)
    enriched_count = options.enriched if first is None else 0
    if first is None:
        picks, drawn, detail = _draw(answers, seed=options.seed, random_count=options.random, enriched_count=enriched_count)
    else:
        picks, drawn, detail = _draw_second(first, answers, seed=options.seed, random_count=options.random)
    print(f"draw: ok → {detail}", file=stdout)
    set_digest, passages = _gold(
        host, production_dir, checkout, picks, run.set_digest, rehearsal=options.rehearsal,
        first_set_digest=None if first is None else first.set_digest, stdout=stdout,
    )
    digest = _write_packet(
        out, header, run, picks, set_digest=set_digest, kept_file_pin=pin, gold_passages=passages,
        first=first, rehearsal=options.rehearsal, reader=options.reader, seed=options.seed,
        asked={panel_record.RANDOM: options.random, panel_record.FAILURE_ENRICHED: enriched_count}, drawn=drawn,
    )
    print(f"write: ok → packet.html and manifest.json, {digest}", file=stdout)


def _parser(errors: TextIO) -> argparse.ArgumentParser:
    parser = kits.ArgumentParser(
        "panel packets", errors, error_message=f"panel packets: invalid arguments. Fix: Run {_COMMAND} --help.",
        description="Build a synthesis panel packet from a recorded run's kept answers.",
    )
    parser.add_argument("kept", type=Path, metavar="KEPT_FILE")
    parser.add_argument("--run", metavar="RUN_ID")
    parser.add_argument("--first", type=Path, metavar="MANIFEST", help="Build a second-reader packet from the first packet's manifest.")
    parser.add_argument("--reader", required=True, metavar="ROLE_ID")
    parser.add_argument("--random", type=int, required=True, metavar="N")
    parser.add_argument("--enriched", type=int, metavar="N")
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--out", type=Path, required=True, metavar="DIR")
    parser.add_argument("--rehearsal", action="store_true")
    return parser


def main(
    argv: Sequence[str] | None = None, *, root: Path | None = None, stdout: TextIO | None = None,
    stderr: TextIO | None = None, host: Host | None = None, production_dir: PathLike = "/etc/gideon/rendered",
) -> int:
    """Build one packet and return its command exit code."""

    output = sys.stdout if stdout is None else stdout
    errors = sys.stderr if stderr is None else stderr
    try:
        options = _parser(errors).parse_args(argv)
    except SystemExit as error:
        return int(error.code) if isinstance(error.code, int) else 2
    io = RealHost() if host is None else host
    try:
        checkout, kept_path, out = _prepare(io, DEFAULT_ROOT if root is None else root, options)
    except kits.DraftError as error:
        print(f"panel packets: {error.problem}. Fix: {error.fix}", file=errors)
        return 1
    try:
        _run(io, production_dir, checkout, kept_path, out, options, output)
    except kits.DraftError as error:
        print(f"{error.stage}: refused — {error.problem.rstrip('.')}. Fix: {error.fix}", file=output)
        return 1
    except Exception as error:  # noqa: BLE001 - packet content stays out of diagnostics
        print(f"panel packets: internal error ({type(error).__name__}). Fix: Retry from a complete release checkout.", file=errors)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
