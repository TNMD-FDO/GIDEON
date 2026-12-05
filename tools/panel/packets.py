"""Build a blind synthesis panel packet from a kept run and its recorded grades."""

import argparse
import json
import os
import re
import sys
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from html import escape
from pathlib import Path
from string import Template
from tempfile import TemporaryDirectory
from typing import Final, TextIO, TypedDict, cast

from gideon.evaluation import kept_answers, panel_record
from gideon.evaluation.judgments import ATTORNEY_ROLE_PATTERN
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike, RealHost
from tools import kits, ownership
from tools.panel import (
    DIGEST_PREFIX_LENGTH,
    MANIFEST_KEYS,
    PACKET_FORMAT,
    hash_json,
    packet_digest,
)

DEFAULT_ROOT: Final = Path(__file__).resolve().parents[2]
TEMPLATE_PATH: Final = Path(__file__).with_name("templates") / "packet.html"
_COMMAND: Final = "sudo python3 -B -m tools.panel.packets"
_SLICE: Final = "research-qa-synthesis"
_KEPT_FIX: Final = "Use the original kept answers file for the selected synthesis run, then retry."
_RUN_FIX: Final = "Use the id of the recorded synthesis run named in the kept file, then retry."
_ROW: Final = re.compile(r"<!-- row:(\w+) -->(.*?)<!-- end-row:\1 -->", re.DOTALL)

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


class _PassageText(TypedDict):
    number: int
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

    def content_hash(self) -> str:
        return hash_json(asdict(self))


def _prepare(host: Host, root: Path, options: argparse.Namespace) -> tuple[Path, Path]:
    if host.geteuid() != 0:
        raise kits.DraftError("kept", "root privileges are required", f"Run {_COMMAND} with the packet arguments.")
    if ATTORNEY_ROLE_PATTERN.fullmatch(options.reader) is None:
        raise kits.DraftError("kept", "reader is not an attorney role id", "Use a CHU or TRAD attorney role id with --reader.")
    if options.random < 0 or options.enriched < 0:
        raise kits.DraftError("draw", "draw counts cannot be negative", "Set --random and --enriched to non-negative counts.")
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
    return kept_path, out


def _read_kept(path: Path, run_id: str) -> tuple[kept_answers.KeptHeader, tuple[kept_answers.KeptAnswer, ...], kept_answers.KeptPin]:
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
        raise kits.DraftError("kept", "kept header does not name the selected synthesis run", _RUN_FIX)
    if kept.header.judge_prompt not in _RUBRICS:
        raise kits.DraftError("kept", "judge prompt has no packet grading scale", "Use a kept run with a supported synthesis judge prompt.")
    return kept.header, kept.answers, kept.pin


def _identities(cases: set[tuple[str, int]]) -> str:
    return ", ".join(f"{case_id!r}/{repeat}" for case_id, repeat in sorted(cases)) or "none"


def _hold_record(
    host: Host, production_dir: PathLike, header: kept_answers.KeptHeader,
    answers: Sequence[kept_answers.KeptAnswer], pin: kept_answers.KeptPin, *, rehearsal: bool,
) -> panel_record.RunGradings:
    run = panel_record.read_gradings(host, production_dir, header.run_id)
    if isinstance(run, Problem):
        raise kits.DraftError("record", run.problem, run.fix)
    if run is None or run.slice != header.slice:
        raise kits.DraftError("record", "selected run has no matching recorded synthesis run", _RUN_FIX)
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


def _draw(
    answers: Sequence[kept_answers.KeptAnswer], *, seed: int, random_count: int, enriched_count: int,
) -> tuple[tuple[_Pick, ...], dict[str, int], str]:
    eligible = [(answer, cast(int, answer.judge["score"])) for answer in answers if "score" in answer.judge]
    eligible.sort(key=lambda item: (
        hash_json([seed, item[0].case_id, item[0].repeat]), item[0].case_id, item[0].repeat,
    ))
    random = [_Pick(answer, panel_record.RANDOM, score) for answer, score in eligible[:random_count]]
    enriched = [
        _Pick(answer, panel_record.FAILURE_ENRICHED, score)
        for answer, score in eligible[random_count:] if score < panel_record.RIGHT_FLOOR
    ][:enriched_count]
    counts = {panel_record.RANDOM: len(random), panel_record.FAILURE_ENRICHED: len(enriched)}
    detail = (
        f"random {len(random)}/{random_count}, failure-enriched {len(enriched)}/{enriched_count}, "
        f"failed gradings {len(answers) - len(eligible)}"
    )
    if not random:
        raise kits.DraftError("draw", f"random part is empty ({detail})", "Ask for at least one random item from a run with scored answers.")
    display = sorted((*random, *enriched), key=lambda item: (
        hash_json(["display", seed, item.answer.case_id, item.answer.repeat]), item.answer.case_id, item.answer.repeat,
    ))
    return tuple(display), counts, detail


def _item(ordinal: int, pick: _Pick, rubric: _Rubric) -> _Item:
    answer = pick.answer
    return _Item(
        ordinal, answer.question, answer.reference, answer.answer,
        tuple({"number": passage.number, "caption": passage.caption, "text": passage.text} for passage in answer.passages),
        rubric, {"grade": pick.score, "failure_modes": cast(list[str], answer.judge["failure_modes"]),
                 "reason": cast(str, answer.judge["reason"])},
    )


def _render_page(items: Sequence[_Item], *, reader: str, kind: str, digest: str) -> bytes:
    source = TEMPLATE_PATH.read_text(encoding="utf-8")
    rows = {match[1]: Template(match[2]) for match in _ROW.finditer(source)}
    body = Template(_ROW.sub("", source))
    rendered_items: list[str] = []
    for item in items:
        passages = "".join(rows["passage"].substitute(
            NUMBER=str(passage["number"]), CAPTION=escape(passage["caption"]), TEXT=escape(passage["text"]),
        ) for passage in item.passages)
        grades = "".join(rows["grade"].substitute(ORDINAL=str(item.ordinal), GRADE=str(grade), WORDS=escape(words))
                         for grade, words in item.rubric.choices)
        rendered_items.append(rows["item"].substitute(
            ORDINAL=str(item.ordinal), QUESTION=escape(item.question), REFERENCE=escape(item.reference),
            ANSWER=escape(item.answer), PASSAGES=passages, GRADES=grades,
        ))
    judge_json = json.dumps([item.judge for item in items], separators=(",", ":"))
    return body.substitute(
        TITLE="Synthesis panel rehearsal" if kind == panel_record.REHEARSAL else "Synthesis panel",
        READER=escape(reader), DIGEST=digest, PREFIX=digest[:DIGEST_PREFIX_LENGTH], GUIDANCE=escape(items[0].rubric.guidance),
        ITEM_COUNT=str(len(items)), ITEMS="".join(rendered_items), JUDGE_JSON=judge_json.replace("<", r"\u003c"),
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
    *, kind: str, reader: str, seed: int, asked: dict[str, int], drawn: dict[str, int],
) -> str:
    items = tuple(_item(ordinal, pick, _RUBRICS[header.judge_prompt]) for ordinal, pick in enumerate(picks, 1))
    manifest: dict[str, object] = {
        "packet_format": PACKET_FORMAT, "kind": kind, "run_id": header.run_id,
        "run_started_at": run.started_at.isoformat(), "product_version": run.product_version, "stack": run.stack,
        "kept_pin": None if run.kept_pin is None else {"lines": run.kept_pin.lines, "sha256": run.kept_pin.sha256},
        "judge_prompt": header.judge_prompt, "reader": reader, "seed": seed,
        "items": [
            {"ordinal": item.ordinal, "case_id": pick.answer.case_id, "repeat": pick.answer.repeat,
             "part": pick.part, "judge_grade": pick.score, "content_hash": item.content_hash()}
            for item, pick in zip(items, picks, strict=True)
        ],
        "asked": asked, "drawn": drawn,
    }
    digest = packet_digest(manifest)
    manifest["digest"] = digest
    try:
        page = _render_page(items, reader=reader, kind=kind, digest=digest)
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
    host: Host, production_dir: PathLike, kept_path: Path, out: Path, options: argparse.Namespace, stdout: TextIO,
) -> None:
    header, answers, pin = _read_kept(kept_path, options.run)
    print(f"kept: ok → {len(answers)} answers", file=stdout)
    run = _hold_record(host, production_dir, header, answers, pin, rehearsal=options.rehearsal)
    pin_status = "unpinned rehearsal" if run.kept_pin is None else "kept pin matches"
    print(f"record: ok → {len(run.gradings)} gradings match, {pin_status}", file=stdout)
    picks, drawn, detail = _draw(answers, seed=options.seed, random_count=options.random, enriched_count=options.enriched)
    print(f"draw: ok → {detail}", file=stdout)
    kind = panel_record.REHEARSAL if options.rehearsal else panel_record.SITTING
    digest = _write_packet(
        out, header, run, picks, kind=kind, reader=options.reader, seed=options.seed,
        asked={panel_record.RANDOM: options.random, panel_record.FAILURE_ENRICHED: options.enriched}, drawn=drawn,
    )
    print(f"write: ok → packet.html and manifest.json, {digest}", file=stdout)


def _parser(errors: TextIO) -> argparse.ArgumentParser:
    parser = kits.ArgumentParser(
        "panel packets", errors, error_message=f"panel packets: invalid arguments. Fix: Run {_COMMAND} --help.",
        description="Build a synthesis panel packet from a recorded run's kept answers.",
    )
    parser.add_argument("kept", type=Path, metavar="KEPT_FILE")
    parser.add_argument("--run", required=True, metavar="RUN_ID")
    parser.add_argument("--reader", required=True, metavar="ROLE_ID")
    parser.add_argument("--random", type=int, required=True, metavar="N")
    parser.add_argument("--enriched", type=int, required=True, metavar="N")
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
        kept_path, out = _prepare(io, DEFAULT_ROOT if root is None else root, options)
    except kits.DraftError as error:
        print(f"panel packets: {error.problem}. Fix: {error.fix}", file=errors)
        return 1
    try:
        _run(io, production_dir, kept_path, out, options, output)
    except kits.DraftError as error:
        print(f"{error.stage}: refused — {error.problem.rstrip('.')}. Fix: {error.fix}", file=output)
        return 1
    except Exception as error:  # noqa: BLE001 - packet content stays out of diagnostics
        print(f"panel packets: internal error ({type(error).__name__}). Fix: Retry from a complete release checkout.", file=errors)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
