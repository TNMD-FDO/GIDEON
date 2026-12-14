"""Build a span-grounding claims packet from a kept synthesis run."""

from argparse import Namespace
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from html import escape
from pathlib import Path
from typing import Final, TextIO, TypedDict

from gideon.evaluation import kept_answers, panel_claims, panel_record, span_grounding
from gideon.evaluation.evalset import RESEARCH_QA_ID_PATTERN
from gideon.host import report
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike
from tools import kits
from tools.panel import (
    CLAIMS_FORMAT,
    CLAIMS_FORMAT_FIELD,
    CLAIMS_MANIFEST_KEYS,
    DIGEST_PREFIX_LENGTH,
    _packet,
    claims_digest,
    hash_json,
)

TEMPLATE_PATH: Final = Path(__file__).with_name("templates") / "claims.html"
_VERDICT_WORDING: Final = {
    span_grounding.PROMPT_ID: (
        (span_grounding.SUPPORTED, "The passages together state or directly entail everything the claim asserts about them."),
        (span_grounding.UNSUPPORTED, "Any part goes beyond the passages, including an overstated holding."),
    ),
}


@dataclass(frozen=True, slots=True)
class _Pick:
    answer: kept_answers.KeptAnswer
    claim: kept_answers.KeptClaim
    part: str


@dataclass(frozen=True, slots=True)
class _Draw:
    picks: tuple[_Pick, ...]
    drawn: dict[str, int]
    eligible_claims: int
    unsupported_claims: int
    detail: str


class _PassageText(TypedDict):
    number: int
    attribution: str | None
    text: str


@dataclass(frozen=True, slots=True)
class _Item:
    ordinal: int
    claim_text: str = field(repr=False)
    passages: tuple[_PassageText, ...] = field(repr=False)
    judge_verdict: str

    def content_hash(self) -> str:
        return hash_json({"claim": self.claim_text, "passages": self.passages})


def _keep_fix() -> str:
    return f"Run {report.command(f'eval run --slice {_packet.SLICE} --keep <file>')} from this release, then retry."


def _support_prompt(answers: Sequence[kept_answers.KeptAnswer]) -> str:
    prompts = {answer.support.prompt for answer in answers if answer.support is not None}
    if not prompts:
        raise kits.DraftError("kept", "kept file has no span-grounding support readings", _keep_fix())
    if len(prompts) != 1:
        raise kits.DraftError("kept", f"kept file has {len(prompts)} support prompts", _keep_fix())
    prompt, = prompts
    if prompt not in _VERDICT_WORDING:
        raise kits.DraftError("kept", "support prompt has no packet verdict wording", _keep_fix())
    return prompt


def _matches_support(answer: kept_answers.KeptAnswer, reading: span_grounding.Reading | None) -> bool:
    support = answer.support
    if support is None or reading is None:
        return support is None and reading is None
    if (
        support.definition != span_grounding.DEFINITION_ID or support.prompt != span_grounding.PROMPT_ID
        or len(support.claims) != len(reading.claims)
    ):
        return False
    chunks = {passage.number: passage.chunk_id for passage in answer.passages}
    return all(
        (claim.ordinal, claim.passages, tuple(chunks[number] for number in claim.passages), claim.result)
        == (recorded.ordinal, recorded.passages, recorded.chunk_ids, recorded.result)
        for claim, recorded in zip(support.claims, reading.claims, strict=True)
    )


def _hold_record(
    host: Host, production_dir: PathLike, header: kept_answers.KeptHeader,
    kept: Mapping[tuple[str, int], kept_answers.KeptAnswer], pin: kept_answers.KeptPin, *, rehearsal: bool,
) -> tuple[panel_claims.RunSupport, int]:
    run = panel_claims.read_run_support(host, production_dir, header.run_id)
    if isinstance(run, Problem):
        raise kits.DraftError("record", run.problem, run.fix)
    if run is None or run.slice != header.slice:
        raise kits.DraftError("record", "selected run has no matching recorded synthesis run", _packet.RUN_FIX)
    _packet.hold_pin(run.kept_pin, pin, rehearsal=rehearsal)

    recorded = {(row.case_id, row.repeat): row for row in run.rows}
    differing = {
        identity for identity, answer in kept.items()
        if identity not in recorded or not _matches_support(answer, recorded[identity].support)
    }
    if differing:
        raise kits.DraftError(
            "record", f"{len(differing)} support readings differ ({_packet.identities(differing)})", _packet.KEPT_FIX,
        )

    unkept_by_case: Counter[str] = Counter()
    for identity, row in recorded.items():
        if identity not in kept and not row.problem and row.support is not None:
            unkept_by_case[row.case_id] += sum(claim.result in span_grounding.VERDICTS for claim in row.support.claims)
    unkept = unkept_by_case.total()
    if unkept and not rehearsal:
        case_ids = ", ".join(sorted(
            case_id for case_id, count in unkept_by_case.items() if count and (
                RESEARCH_QA_ID_PATTERN.fullmatch(case_id) or kept_answers.SYNTHETIC_SYNTHESIS_ID_PATTERN.fullmatch(case_id)
            )
        ))
        detail = f" (cases: {case_ids})" if case_ids else ""
        raise kits.DraftError(
            "record", f"{unkept} recorded eligible claims are absent from the kept file{detail}",
            "Use a kept run in which every counted synthesis case has a reference, then retry.",
        )
    return run, unkept


def _draw_key(
    seed: int, answer: kept_answers.KeptAnswer, claim: kept_answers.KeptClaim, *, display: bool = False,
) -> tuple[str, tuple[str, int, int]]:
    identity = (answer.case_id, answer.repeat, claim.ordinal)
    fields = ["display", seed, *identity] if display else [seed, *identity]
    return hash_json(fields), identity


def _draw(
    kept: Mapping[tuple[str, int], kept_answers.KeptAnswer], rows: Sequence[span_grounding.Row],
    *, seed: int, random_count: int, enriched_count: int,
) -> _Draw:
    # The left-out counts cover every recorded row, a claim the file does not keep included.
    counts = span_grounding.count(rows)
    problem_claims = sum(len(row.support.claims) for row in rows if row.problem and row.support is not None)
    kept_rows = tuple(row for row in rows if (row.case_id, row.repeat) in kept)
    eligible: list[tuple[kept_answers.KeptAnswer, kept_answers.KeptClaim]] = []
    for row in kept_rows:
        answer = kept[row.case_id, row.repeat]
        if not row.problem and answer.support is not None:
            eligible.extend((answer, claim) for claim in answer.support.claims if claim.result in span_grounding.VERDICTS)
    eligible.sort(key=lambda pair: _draw_key(seed, *pair))
    random = [_Pick(answer, claim, panel_record.RANDOM) for answer, claim in eligible[:random_count]]
    enriched = [
        _Pick(answer, claim, panel_record.FAILURE_ENRICHED)
        for answer, claim in eligible[random_count:] if claim.result == span_grounding.UNSUPPORTED
    ][:enriched_count]
    drawn = {panel_record.RANDOM: len(random), panel_record.FAILURE_ENRICHED: len(enriched)}
    failed = sum(count for _, count in counts.failed)
    detail = (
        f"random {len(random)}/{random_count}, failure-enriched {len(enriched)}/{enriched_count}, "
        f"failed gradings {failed}, passage-missing {counts.passage_missing}, "
        f"attribution-missing {counts.attribution_missing}, claims on problem rows {problem_claims}"
    )
    if not random:
        raise kits.DraftError(
            "draw", f"random part is empty ({detail})", "Ask for at least one random item from a run with eligible claims.",
        )
    picks = tuple(sorted((*random, *enriched), key=lambda pick: _draw_key(seed, pick.answer, pick.claim, display=True)))
    unsupported = sum(claim.result == span_grounding.UNSUPPORTED for _, claim in eligible)
    return _Draw(picks, drawn, len(eligible), unsupported, detail)


def _item(ordinal: int, pick: _Pick) -> _Item:
    passages = {passage.number: passage for passage in pick.answer.passages}
    tagged = (passages[number] for number in pick.claim.passages)
    return _Item(ordinal, pick.claim.text, tuple(
        {"number": passage.number, "attribution": passage.attribution, "text": passage.text} for passage in tagged
    ), pick.claim.result)


def _render_page(items: Sequence[_Item], *, prompt: str, reader: str, rehearsal: bool, digest: str) -> bytes:
    body, rows = _packet.load_template(TEMPLATE_PATH)
    wording = _VERDICT_WORDING[prompt]
    rendered = []
    for item in items:
        ordinal = str(item.ordinal)
        passages = "".join(rows["passage"].substitute(
            NUMBER=passage["number"],
            ATTRIBUTION="" if passage["attribution"] is None else " · " + escape(passage["attribution"]),
            TEXT=escape(passage["text"]),
        ) for passage in item.passages)
        choices = "".join(rows["verdict"].substitute(ORDINAL=ordinal, VERDICT=verdict, WORDS=escape(words))
                          for verdict, words in wording)
        rendered.append(rows["item"].substitute(ORDINAL=ordinal, CLAIM=escape(item.claim_text), PASSAGES=passages, CHOICES=choices))
    return body.substitute(
        TITLE="Span-grounding panel rehearsal" if rehearsal else "Span-grounding panel",
        READER=escape(reader), DIGEST=digest, PREFIX=digest[:DIGEST_PREFIX_LENGTH], ITEM_COUNT=len(items),
        ITEMS="".join(rendered), VERDICTS_JSON=_packet.page_json([verdict for verdict, _ in wording]),
        JUDGE_JSON=_packet.page_json([item.judge_verdict for item in items]),
    ).encode("utf-8")


def _write(
    out: Path, header: kept_answers.KeptHeader, run: panel_claims.RunSupport, draw: _Draw,
    options: Namespace, *, prompt: str, pin: kept_answers.KeptPin, unkept: int, publish: Callable[[Path, bytes, bytes], None],
) -> str:
    items = [_item(ordinal, pick) for ordinal, pick in enumerate(draw.picks, 1)]
    manifest: dict[str, object] = {
        CLAIMS_FORMAT_FIELD: CLAIMS_FORMAT,
        "kind": panel_record.REHEARSAL if options.rehearsal else panel_record.SITTING,
        "run_id": header.run_id, "run_started_at": run.started_at.isoformat(),
        "product_version": run.product_version, "stack": run.stack,
        "kept_pin": None if run.kept_pin is None else asdict(run.kept_pin),
        "support_prompt": prompt, "reader": options.reader, "seed": options.seed, "kept_file_pin": asdict(pin),
        "eligible_claims": draw.eligible_claims, "unsupported_claims": draw.unsupported_claims, "unkept_claims": unkept,
        "items": [
            {"ordinal": item.ordinal, "case_id": pick.answer.case_id, "repeat": pick.answer.repeat,
             "claim": pick.claim.ordinal, "part": pick.part, "judge_verdict": item.judge_verdict,
             "content_hash": item.content_hash()}
            for item, pick in zip(items, draw.picks, strict=True)
        ],
        "asked": {panel_record.RANDOM: options.random, panel_record.FAILURE_ENRICHED: options.enriched},
        "drawn": draw.drawn,
    }
    digest = claims_digest(manifest)
    manifest["digest"] = digest
    try:
        page = _render_page(items, prompt=prompt, reader=options.reader, rehearsal=options.rehearsal, digest=digest)
    except (OSError, KeyError, ValueError) as error:
        raise kits.DraftError("write", "claims template could not be rendered", "Restore the kit's claims template, then retry.") from error
    try:
        publish(out, page, _packet.manifest_bytes(manifest, CLAIMS_MANIFEST_KEYS))
    except OSError as error:
        raise kits.DraftError(
            "write", "packet files could not be published", "Choose a writable, empty output directory outside the checkout.",
        ) from error
    return digest


def build(
    host: Host, production_dir: PathLike, kept_path: Path, out: Path, options: Namespace, stdout: TextIO,
    *, publish: Callable[[Path, bytes, bytes], None],
) -> None:
    """Build one claims packet after the panel command's shared preparation."""

    header, answers, pin = _packet.read_kept(kept_path, options.run, run_fix=_packet.RUN_FIX)
    prompt = _support_prompt(answers)
    print(f"kept: ok → {len(answers)} answers", file=stdout)
    kept = {(answer.case_id, answer.repeat): answer for answer in answers}
    run, unkept = _hold_record(host, production_dir, header, kept, pin, rehearsal=options.rehearsal)
    pin_status = "unpinned rehearsal" if run.kept_pin is None else "kept pin matches"
    print(f"record: ok → {len(answers)} support readings match, {pin_status}, unkept eligible claims {unkept}", file=stdout)
    draw = _draw(kept, run.rows, seed=options.seed, random_count=options.random, enriched_count=options.enriched)
    print(f"draw: ok → {draw.detail}", file=stdout)
    digest = _write(out, header, run, draw, options, prompt=prompt, pin=pin, unkept=unkept, publish=publish)
    print(f"write: ok → packet.html and manifest.json, {digest}", file=stdout)
