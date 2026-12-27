"""Deal a reader's blind synthesis comparisons and publish the order key separately."""

import argparse
import os
import re
import stat
import sys
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Final, TextIO
from uuid import UUID

from gideon.evaluation import kept_answers, panel_record
from gideon.host import report
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike, RealHost
from tools import kits, ownership
from tools.pairs import (
    ARMS,
    KEY_FORMAT,
    KEY_KEYS,
    POINT_MARKS,
    PREFERENCES,
    READER_PATTERN,
    REASON_CODES,
    REHEARSAL,
    SIDES,
    SITTING,
    digest_prefix,
    key_digest,
)
from tools.panel import _packet, hash_json

DEFAULT_ROOT: Final = Path(__file__).resolve().parents[2]
TEMPLATE_PATH: Final = Path(__file__).with_name("templates") / "packet.html"
_COMMAND: Final = "sudo python3 -B -m tools.pairs.packets"
_KEY_FIX: Final = "Choose a new key file outside the checkout and --out in a directory made by root at mode 0700."
_ARMS_FIX: Final = "Select two distinct synthesis runs, one kept file per arm, then retry."
# exempt: a starting estimate from the panel, corrected by the first rehearsal's time.
_MINUTES_PER_PAIR: Final = (4, 6)
_SENTENCES: Final = (
    "It is easier to understand.",
    "It puts the issues in a more useful order.",
    "It covers more of what the question asks.",
    "It gets the facts or the law right where the other answer slips.",
    "It gives stronger support for its conclusions.",
    "It makes its points in fewer words.",
)


@dataclass(frozen=True, slots=True)
class _Kept:
    header: kept_answers.KeptHeader
    pin: kept_answers.KeptPin
    answers: dict[str, kept_answers.KeptAnswer] = field(repr=False)


def _check_key(key: Path, checkout: Path, out: Path) -> None:
    try:
        if key.is_relative_to(checkout) or key.is_relative_to(out):
            raise kits.DraftError("write", "order key is inside the checkout or packet directory", _KEY_FIX)
        if key.exists() or key.is_symlink():
            raise kits.DraftError("write", "order key already exists", _KEY_FIX)
        directory = key.parent.stat()
        if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != 0 or directory.st_mode & 0o022:
            raise kits.DraftError("write", "order key directory is not controlled by root", _KEY_FIX)
    except OSError as error:
        raise kits.DraftError("write", "order key directory cannot be checked", _KEY_FIX) from error


def _prepare(host: Host, root: Path, options: argparse.Namespace) -> None:
    if host.geteuid() != 0:
        raise kits.DraftError("kept", "root privileges are required", f"Run {_COMMAND} with the packet arguments.")
    if not READER_PATTERN.fullmatch(options.reader):
        raise kits.DraftError("kept", "invalid reader role", "Use an attorney or CSA role id with --reader.")
    if options.pairs is not None and options.pairs < 1:
        raise kits.DraftError("pair", "pair count is below one", "Ask for at least one pair with --pairs.")
    try:
        checkout = root.expanduser().resolve()
        first, second = (getattr(options, arm).expanduser().resolve() for arm in ARMS)
        if first == second or (first.exists() and second.exists() and first.samefile(second)):
            raise kits.DraftError("kept", "both arms name the same file", _ARMS_FIX)
        if first.is_relative_to(checkout) or second.is_relative_to(checkout):
            raise kits.DraftError("kept", "kept input is inside the checkout", "Move the kept files outside the checkout.")
        options.incumbent, options.candidate = first, second
    except (OSError, RuntimeError, ValueError) as error:
        raise kits.DraftError("kept", "kept paths cannot be resolved", _packet.KEPT_FIX) from error
    try:
        options.out = options.out.expanduser().resolve()
        kits.check_output(options.out, checkout)
    except (OSError, RuntimeError, ValueError) as error:
        raise kits.DraftError("write", "output path cannot be resolved", kits.OUTPUT_FIX) from error
    try:
        key = options.key.expanduser()
        options.key = key.parent.resolve() / key.name
        _check_key(options.key, checkout, options.out)
    except (OSError, RuntimeError, ValueError) as error:
        raise kits.DraftError("write", "order key path cannot be resolved", _KEY_FIX) from error


def _read(path: Path) -> _Kept:
    fix = f"Run {report.command(f'eval run --slice {_packet.SLICE} --keep <file>')} from this release, then retry."
    try:
        if not path.is_file():
            raise kits.DraftError("kept", "kept input is not a readable file", fix)
    except OSError as error:
        raise kits.DraftError("kept", "kept input cannot be checked", fix) from error
    result = kept_answers.read(path)
    if result.findings:
        raise kits.DraftError("kept", f"{len(result.findings)} findings in kept file", fix)
    header = result.header
    assert header is not None and result.pin is not None
    if header.slice != _packet.SLICE or header.format != kept_answers.FORMAT:
        raise kits.DraftError("kept", "expected a synthesis file in the support-reading format", fix)
    answers = {answer.case_id: answer for answer in result.answers}
    if len(answers) != len(result.answers):
        raise kits.DraftError("kept", "kept file holds more than one answer for a case", f"{_packet.KEPT_FIX} {fix}")
    return _Kept(header, result.pin, answers)


def _kept(options: argparse.Namespace) -> dict[str, _Kept]:
    files = {arm: _read(getattr(options, arm)) for arm in ARMS}
    first, second = (file.header for file in files.values())
    try:
        if UUID(first.run_id) == UUID(second.run_id):
            raise kits.DraftError("kept", "both files name one run", _ARMS_FIX)
    except ValueError as error:
        raise kits.DraftError("kept", "invalid run id", _packet.RUN_FIX) from error
    if not options.rehearsal and (first.generator_repo, first.generator_revision) == (
        second.generator_repo, second.generator_revision,
    ):
        raise kits.DraftError("kept", "both runs use the same generator", "Select different generators or pass --rehearsal.")
    return files


def _record(host: Host, production_dir: PathLike, file: _Kept, *, rehearsal: bool) -> panel_record.RunGradings:
    run = panel_record.read_gradings(host, production_dir, file.header.run_id)
    if isinstance(run, Problem):
        raise kits.DraftError("record", run.problem, run.fix)
    if run is None or run.slice != file.header.slice:
        raise kits.DraftError("record", "no matching recorded synthesis run", _packet.RUN_FIX)
    _packet.hold_pin(run.kept_pin, file.pin, rehearsal=rehearsal)
    return run


@dataclass(frozen=True, slots=True)
class _Selection:
    cases: list[str]
    unpaired: list[str]
    names_a_model: list[str]

    def detail(self) -> str:
        counts = [f"{len(self.cases)} pairs"]
        for label, excluded in (("unpaired", self.unpaired), ("names-a-model", self.names_a_model)):
            ids = f" ({', '.join(excluded)})" if excluded else ""
            counts.append(f"{label} {len(excluded)}{ids}")
        return ", ".join(counts)


def _pair(files: dict[str, _Kept], seed: int, cap: int | None) -> _Selection:
    left, right = (file.answers for file in files.values())
    cases = sorted(left.keys() & right.keys())
    differing = sum(left[case].question != right[case].question for case in cases)
    if differing:
        raise kits.DraftError("pair", f"{differing} questions differ", "Use runs with identical questions for shared cases.")
    families = {
        match[0] for file in files.values()
        if (match := re.match(r"[A-Za-z]+", file.header.generator_repo.rsplit("/", 1)[-1]))
    }
    # The family word stands alone or before a version, as in Qwen3.8, but never inside a longer word.
    names = [re.compile(rf"(?<![A-Za-z]){family}(?![A-Za-z])", re.IGNORECASE) for family in families]
    disclosed = [
        case for case in cases
        if any(name.search(file.answers[case].answer) for file in files.values() for name in names)
    ]
    eligible = set(cases).difference(disclosed)
    # Draw before the reader-specific shuffle so different caps share the same prefix.
    selected = sorted(eligible, key=lambda case: (hash_json([seed, case]), case))[:cap]
    selection = _Selection(selected, sorted(left.keys() ^ right.keys()), disclosed)
    if not selected:
        raise kits.DraftError(
            "pair", f"no pairs left ({selection.detail()})",
            "Keep runs that share at least one case whose answers name neither model.",
        )
    return selection


def _card(answer: kept_answers.KeptAnswer) -> dict[str, object]:
    """Show claims in point order and just the cited material from this answer."""

    claims = () if answer.support is None else answer.support.claims
    cited = {number for claim in claims for number in claim.passages}
    return {
        "answer": answer.answer,
        "points": [{"text": claim.text, "passages": claim.passages} for claim in claims],
        "passages": [
            {"number": passage.number, "caption": passage.caption, "attribution": passage.attribution, "text": passage.text}
            for passage in answer.passages if passage.number in cited
        ],
    }


def _deal(
    files: dict[str, _Kept], cases: list[str], reader: str, seed: int,
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    items: list[dict[str, object]] = []
    shown: list[dict[str, object]] = []
    ordered = sorted(cases, key=lambda case: hash_json(["order", seed, reader, case]))
    for ordinal, case in enumerate(ordered, 1):
        answers = {arm: file.answers[case] for arm, file in files.items()}
        first = int(hash_json(["side", seed, reader, case]), 16) % len(ARMS)
        order = ARMS[first:] + ARMS[:first]
        pair = {
            "ordinal": ordinal, "question": answers[order[0]].question,
            **{side: _card(answers[arm]) for side, arm in zip(SIDES, order, strict=True)},
        }
        claims = {
            arm: [] if answer.support is None else [claim.ordinal for claim in answer.support.claims]
            for arm, answer in answers.items()
        }
        items.append({
            "ordinal": ordinal, "case_id": case, "arm_a": order[0], "claims": claims, "content_hash": hash_json(pair),
        })
        shown.append(pair)
    return items, shown


def _render(shown: list[dict[str, object]], *, reader: str, rehearsal: bool, digest: str) -> bytes:
    body, rows = _packet.load_template(TEMPLATE_PATH)
    title = "Research Answer Comparison" + (" — Rehearsal" if rehearsal else "")
    count = len(shown)
    low, high = _MINUTES_PER_PAIR
    choices = "".join(
        rows["code"].substitute(CODE=code, SENTENCE=escape(sentence))
        for code, sentence in zip(REASON_CODES, _SENTENCES, strict=True)
    )
    return body.substitute(
        TITLE=title, READER=reader, COUNT=count, MINUTES=f"{count * low} to {count * high}",
        PACKET=_packet.page_json({
            "reader": reader, "digest": digest, "prefix": digest_prefix(digest),
            "pairs": shown, "preferences": PREFERENCES, "codes": REASON_CODES,
            "sides": SIDES, "pointMarks": POINT_MARKS,
        }),
        CHOICES=choices,
        POINT_CHOICES="".join(
            rows["point_choice"].substitute(VALUE=word, LABEL=word.capitalize()) for word in POINT_MARKS
        ),
    ).encode("utf-8")


def _publish(out: Path, key: Path, page: bytes, payload: bytes) -> None:
    owner = ownership.sudo_ids() or kits.owner_of(out)
    missing = [path for path in out.parents if not path.exists()]
    published = False
    try:
        kits.make_directory(out.parent, owner)
        with TemporaryDirectory(prefix=".pairs-", dir=out.parent) as directory:
            staging = Path(directory)
            kits.write_atomic(staging / "packet.html", page, owner=owner, new_mode=0o600)
            # Serialize the absence check with other builders using this key directory.
            with kits.directory_lock(key.parent):
                if key.exists() or key.is_symlink():
                    raise kits.DraftError("write", "order key already exists", _KEY_FIX)
                kits.write_atomic(key, payload, owner=(0, 0), new_mode=0o600)
                try:
                    os.chown(staging, *owner)
                    staging.replace(out)
                    published = True
                finally:
                    if not published:
                        key.unlink()
    finally:
        if not published:
            for path in missing:
                with suppress(OSError):
                    path.rmdir()


def _write(
    options: argparse.Namespace, files: dict[str, _Kept], runs: dict[str, panel_record.RunGradings], selection: _Selection,
) -> str:
    items, shown = _deal(files, selection.cases, options.reader, options.seed)
    key: dict[str, object] = {
        "key_format": KEY_FORMAT, "kind": REHEARSAL if options.rehearsal else SITTING, "reader": options.reader,
        "seed": options.seed, "cap": options.pairs,
    }
    for arm, run in runs.items():
        file = files[arm]
        key[arm] = {
            "run_id": file.header.run_id, "run_started_at": run.started_at.isoformat(),
            "product_version": run.product_version, "stack": run.stack,
            "kept_pin": None if run.kept_pin is None else asdict(run.kept_pin), "kept_file_pin": asdict(file.pin),
            "generator_repo": file.header.generator_repo, "generator_revision": file.header.generator_revision,
        }
    key.update({
        "set_digest": runs[ARMS[0]].set_digest, "pairs": len(items),
        "unpaired": len(selection.unpaired), "names_a_model": len(selection.names_a_model), "items": items,
    })
    digest = key_digest(key)
    key["digest"] = digest
    try:
        page = _render(shown, reader=options.reader, rehearsal=options.rehearsal, digest=digest)
    except (OSError, KeyError, ValueError) as error:
        raise kits.DraftError("write", "packet template cannot be rendered", "Restore the packet template and retry.") from error
    try:
        _publish(options.out, options.key, page, _packet.manifest_bytes(key, KEY_KEYS))
    except (OSError, kits.IntakeError) as error:
        raise kits.DraftError("write", "packet cannot be published", f"{kits.OUTPUT_FIX} {_KEY_FIX}") from error
    return digest


def _run(host: Host, production_dir: PathLike, options: argparse.Namespace, stdout: TextIO) -> None:
    files = _kept(options)
    print("kept: ok → " + ", ".join(f"{len(file.answers)} answers" for file in files.values()), file=stdout)
    runs = {arm: _record(host, production_dir, file, rehearsal=options.rehearsal) for arm, file in files.items()}
    left, right = runs.values()
    if left.set_digest != right.set_digest or left.stack != right.stack:
        raise kits.DraftError("record", "set digests or stacks differ", "Select two runs on the same set and stack.")
    pins = ", ".join("unpinned rehearsal" if run.kept_pin is None else "kept pin matches" for run in runs.values())
    versions = " and ".join(run.product_version for run in runs.values())
    print(f"record: ok → {pins}, product versions {versions}", file=stdout)
    selection = _pair(files, options.seed, options.pairs)
    print(f"pair: ok → {selection.detail()}", file=stdout)
    digest = _write(options, files, runs, selection)
    print(f"write: ok → {options.out / 'packet.html'} and {options.key}, {digest}", file=stdout)


def _parser(errors: TextIO) -> argparse.ArgumentParser:
    parser = kits.ArgumentParser(
        "pairs packets", errors, error_message=f"pairs packets: invalid arguments. Fix: Run {_COMMAND} --help.",
        description="Build a blind comparison packet from two synthesis runs.",
    )
    for arm in ARMS:
        parser.add_argument(f"--{arm}", type=Path, required=True, metavar="KEPT_FILE")
    parser.add_argument("--reader", required=True, metavar="ROLE_ID")
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--pairs", type=int, metavar="N")
    parser.add_argument("--out", required=True, type=Path, metavar="DIR")
    parser.add_argument("--key", required=True, type=Path, metavar="FILE")
    parser.add_argument("--rehearsal", action="store_true")
    return parser


def main(
    argv: Sequence[str] | None = None, *, root: Path | None = None, stdout: TextIO | None = None,
    stderr: TextIO | None = None, host: Host | None = None, production_dir: PathLike = "/etc/gideon/rendered",
) -> int:
    """Build a reader's packet and return the command exit code."""

    output = sys.stdout if stdout is None else stdout
    errors = sys.stderr if stderr is None else stderr
    try:
        options = _parser(errors).parse_args(argv)
    except SystemExit as error:
        return int(error.code) if isinstance(error.code, int) else 2
    io = RealHost() if host is None else host
    try:
        _prepare(io, DEFAULT_ROOT if root is None else root, options)
    except kits.DraftError as error:
        print(f"pairs packets: {error.problem}. Fix: {error.fix}", file=errors)
        return 1
    try:
        _run(io, production_dir, options, output)
    except kits.DraftError as error:
        print(f"{error.stage}: refused — {error.problem.rstrip('.')}. Fix: {error.fix}", file=output)
        return 1
    except Exception as error:  # noqa: BLE001 - packet content stays out of diagnostics
        print(f"pairs packets: internal error ({type(error).__name__}). Fix: Retry from a complete release checkout.", file=errors)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
