"""Draw a seeded discovery transcription sample and fill passed slots."""

import argparse
import random
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping, Sequence
from itertools import islice, zip_longest
from pathlib import Path
from typing import Final, TextIO

from gideon.evaluation import discovery_marks, evalset
from tools import kits
from tools.discovery import drafts

_PASS_FIX: Final[str] = "Name each passed page of the existing draw once, then retry."


def _orders(
    page_kinds: Mapping[drafts.PageRef, tuple[str, ...]], seed: int,
) -> dict[str, tuple[tuple[drafts.PageRef, ...], ...]]:
    """Order kinds by eligible count and name, and seed each kind's document order.

    Within a document, pages free of the other special marks come first, then
    pages in ascending page order within each preference tier.
    """

    candidates: dict[str, dict[str, list[drafts.PageRef]]] = {
        kind: defaultdict(list) for kind in discovery_marks.SAMPLE_KINDS
    }
    for ref, kinds in sorted(page_kinds.items()):
        for kind in discovery_marks.sample_kinds(kinds):
            candidates[kind][ref[0]].append(ref)
    special = frozenset(discovery_marks.SAMPLE_KINDS).intersection(evalset.DISCOVERY_PAGE_KINDS)
    rng = random.Random(seed)
    orders: dict[str, tuple[tuple[drafts.PageRef, ...], ...]] = {}
    for kind, documents in sorted(candidates.items(), key=lambda item: (sum(map(len, item[1].values())), item[0])):
        ids = sorted(documents)
        rng.shuffle(ids)
        other = special - {kind}
        orders[kind] = tuple(
            tuple(sorted(documents[case_id], key=lambda ref: (bool(other.intersection(page_kinds[ref])), ref[1])))
            for case_id in ids
        )
    return orders


def _rounds(documents: Sequence[Sequence[drafts.PageRef]]) -> Iterator[drafts.PageRef]:
    for row in zip_longest(*documents):
        yield from (ref for ref in row if ref is not None)


def draw(
    page_kinds: Mapping[drafts.PageRef, tuple[str, ...]], seed: int,
    passed: Sequence[drafts.PageRef] = (),
) -> drafts.Sample:
    """Draw up to eight pages per kind, spreading them over eligible documents."""

    pages: list[drafts.SamplePage] = []
    used: set[drafts.PageRef] = set()
    for kind, documents in _orders(page_kinds, seed).items():
        available = tuple(tuple(ref for ref in document if ref not in used) for document in documents)
        for ref in islice(_rounds(available), drafts.PER_KIND):
            pages.append(drafts.SamplePage(*ref, kind))
            used.add(ref)
    sample = drafts.Sample(seed, (), tuple(pages))
    return pass_pages(page_kinds, sample, passed) if passed else sample


def pass_pages(
    page_kinds: Mapping[drafts.PageRef, tuple[str, ...]], sample: drafts.Sample,
    passed: Sequence[drafts.PageRef],
) -> drafts.Sample:
    """Replace only passed slots, in their existing order, from the seeded rounds.

    If a kind has no remaining eligible page, its vacated slot stays empty.
    """

    requested = set(passed)
    occupied = {page.ref for page in sample.pages}
    if len(requested) != len(passed) or not requested <= occupied:
        raise kits.DraftError("pass", "passed page is repeated or is not drawn", _PASS_FIX)
    blocked = occupied | set(sample.passed)
    orders = _orders(page_kinds, sample.seed)
    replacement: list[drafts.SamplePage] = []
    for page in sample.pages:
        if page.ref not in requested:
            replacement.append(page)
            continue
        ref = next((candidate for candidate in _rounds(orders[page.kind]) if candidate not in blocked), None)
        if ref is not None:
            replacement.append(drafts.SamplePage(*ref, page.kind))
            blocked.add(ref)
    return drafts.Sample(sample.seed, (*sample.passed, *passed), tuple(replacement))


def _pass_ref(value: str) -> drafts.PageRef:
    case_id, _, page = value.partition(":")
    if not evalset.DISCOVERY_ID_PATTERN.fullmatch(case_id) or not re.fullmatch(r"[1-9][0-9]*", page):
        raise argparse.ArgumentTypeError("pass must name a case id and positive page")
    try:
        return case_id, int(page)
    except ValueError as error:
        raise argparse.ArgumentTypeError("pass must name a case id and positive page") from error


def write_sample(
    directory: Path, *, seed: int, passed: Sequence[drafts.PageRef], root: Path, stdout: TextIO,
) -> None:
    """Write a first draw or fill only passed slots before the draft is frozen."""

    directory = drafts.check_directory(directory, root)
    if (directory / drafts.MANIFEST_PATH).exists():
        raise kits.DraftError("draw", "draft is frozen by its manifest", "Keep the exported draft and its sample, then retry with an unfrozen draft.")
    path = directory / drafts.SAMPLE_PATH
    exists = path.exists()
    if exists and not passed:
        raise kits.DraftError("draw", "sample already exists", "Keep the existing draw; use --pass to fill a vacated slot.")
    documents = drafts.read_marks(directory, root=root)
    page_kinds = documents.page_kinds
    if exists:
        existing = drafts.read_sample(directory, documents, root=root)
        if existing.seed != seed:
            raise kits.DraftError("pass", "seed differs from the existing sample", "Use the existing sample's seed, then retry.")
        sample = pass_pages(page_kinds, existing, passed)
    else:
        sample = draw(page_kinds, seed, passed)
    if (directory / drafts.MANIFEST_PATH).exists():
        raise kits.DraftError("draw", "draft is frozen by its manifest", "Keep the exported draft and its sample, then retry with an unfrozen draft.")
    try:
        kits.write_atomic(path, drafts.sample_bytes(sample))
    except OSError as error:
        raise kits.DraftError("write", "sample cannot be written", "Make the draft directory writable, then retry.") from error
    for item in sample.pages:
        print(f"{item.case_id}:{item.page} {item.kind}", file=stdout)
    for case_id, page in sample.passed:
        print(f"passed {case_id}:{page}", file=stdout)
    counts = Counter(page.kind for page in sample.pages)
    for kind in discovery_marks.SAMPLE_KINDS:
        short = " short" if counts[kind] < drafts.PER_KIND else ""
        print(f"{kind}: {counts[kind]}/{drafts.PER_KIND}{short}", file=stdout)


def main(argv: Sequence[str] | None = None, *, root: Path | None = None,
         stdout: TextIO | None = None, stderr: TextIO | None = None) -> int:
    """Run the draw or replacement form and return its command status."""

    output = sys.stdout if stdout is None else stdout
    errors = sys.stderr if stderr is None else stderr
    arguments = list(sys.argv[1:] if argv is None else argv)
    replacement = bool(arguments and arguments[0] == "replace")
    if replacement:
        arguments.pop(0)
    parser = kits.ArgumentParser(
        "discovery sample replace" if replacement else "discovery sample", errors,
        ("discovery sample replace: invalid arguments. Fix: Provide a draft directory, --set and --pass case_id:page."
         if replacement else "discovery sample: invalid arguments. Fix: Provide a draft directory, --seed and optional --pass case_id:page."),
        description="Draw a discovery transcription sample or fill passed slots",
    )
    parser.add_argument("directory", type=Path)
    if replacement:
        parser.add_argument("--set", dest="set_root", required=True, type=Path)
    else:
        parser.add_argument("--seed", required=True, type=int)
    parser.add_argument("--pass", dest="passed", action="append", type=_pass_ref, default=[], required=replacement)
    try:
        args = parser.parse_args(arguments)
    except SystemExit as error:
        return int(error.code) if isinstance(error.code, int) else 2
    try:
        checkout = drafts.DEFAULT_ROOT if root is None else root
        if replacement:
            from tools.discovery import supplement

            supplement.replace_pages(args.directory, set_root=args.set_root, passed=args.passed, root=checkout, stdout=output)
        else:
            write_sample(args.directory, seed=args.seed, passed=args.passed, root=checkout, stdout=output)
    except kits.DraftError as error:
        print(f"{error.stage}: refused — {error.problem}. Fix: {error.fix}", file=errors)
        return 1
    except Exception as error:  # noqa: BLE001 - command boundary keeps draft text out of diagnostics
        print(f"discovery sample: internal error ({type(error).__name__}). Fix: Repair the draft inputs or tool, then retry.", file=errors)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
