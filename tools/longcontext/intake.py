"""Admit a reviewed long-context draw and publish the ladder's shared case lists."""

import hashlib
import json
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Final, TextIO

from gideon.evaluation import evalset, longcontext, sampling
from tools import kits
from tools.kits import IntakeError
from tools.longcontext import draw, manifest

_DRAW_FIX: Final = "Restore the original draw and its manifest together, then retry."
_SET_FIX: Final = "Restore the evaluation set and its lists, then retry."
_REVIEW_FIX: Final = "Check the reviewer, date and draft case fields, then retry."


def _invalid() -> IntakeError:
    return IntakeError("manifest", "the manifest does not describe a complete draw", _DRAW_FIX)


def _read(path: Path) -> tuple[tuple[int, str] | None, list[evalset.Case]]:
    document = kits.read_manifest(
        path, keys=manifest.MANIFEST_KEYS, format_field="format", format_value=manifest.MANIFEST_FORMAT,
        unreadable=lambda: IntakeError("manifest", "the manifest cannot be read", _DRAW_FIX),
        not_json=lambda: IntakeError("manifest", "the manifest is not JSON", _DRAW_FIX),
        unsupported_format=lambda: IntakeError("manifest", "the manifest format is unsupported", _DRAW_FIX),
        invalid_shape=_invalid,
    )
    pin = document["case_pin"]
    entries = document["entries"]
    discards = document["discards"]
    if (document["definition"] != longcontext.DEFINITION_ID
            or not all(isinstance(document[key], str) and document[key].strip()
                       for key in ("generation", "corpus_lockfile", "model"))
            or type(document["seed"]) is not int or not 0 <= document["seed"] <= sampling.MAX_SEED
            or type(document["window"]) is not int or document["window"] <= 0
            or not isinstance(entries, list) or not entries
            or not isinstance(discards, dict) or tuple(discards) != manifest.DISCARD_REASONS
            or any(type(n) is not int or n < 0 for n in discards.values())
            or not kits.is_hex(document["draft_sha256"])):
        raise _invalid()
    prefix = None
    if pin is not None:
        if (not isinstance(pin, list) or len(pin) != 2 or type(pin[0]) is not int
                or pin[0] < 0 or not kits.is_hex(pin[1])):
            raise _invalid()
        prefix = (pin[0], pin[1])
    try:
        raw = path.with_name("drafts.jsonl").read_bytes()
    except OSError as error:
        raise IntakeError("draft", "the draft file cannot be read", _DRAW_FIX) from error
    lines = raw.splitlines(keepends=True)
    if (hashlib.sha256(raw).hexdigest() != document["draft_sha256"]
            or len(lines) != len(entries) or not raw.endswith(b"\n")):
        raise IntakeError("draft", "the draft differs from its manifest", _DRAW_FIX)
    records: list[evalset.Case] = []
    for line, entry in zip(lines, entries, strict=True):
        if (not isinstance(entry, dict) or tuple(entry) != manifest.ENTRY_KEYS
                or type(entry["tokens"]) is not int or entry["tokens"] <= 0
                or type(entry["opinions"]) is not int
                or entry["draft_sha256"] != hashlib.sha256(line).hexdigest()):
            raise _invalid()
        try:
            item = json.loads(line.decode("utf-8"))
        except (ValueError, RecursionError) as error:
            raise IntakeError("draft", "a draft line is not JSON", _DRAW_FIX) from error
        if (not isinstance(item, dict) or tuple(item) != manifest.DRAFT_KEYS
                or item["id"] != entry["id"] or item["kind"] != entry["kind"]
                or not isinstance(item["fillers"], list) or len(item["fillers"]) + 1 != entry["opinions"]):
            raise IntakeError("draft", "a case differs from its manifest entry", _DRAW_FIX)
        records.append(item)
    return prefix, records


def _lists(root: Path, active: Mapping[str, evalset.Case]) -> dict[Path, bytes]:
    counts: Counter[str] = Counter()
    limits = dict(zip(longcontext.KINDS, draw.SCREEN_COUNTS, strict=True))
    groups: dict[str, list[str]] = {"screen": [], "rest": []}
    for key in sorted(active, key=lambda value: int(value.rsplit("-", 1)[1])):
        kind = str(active[key]["kind"])
        counts[kind] += 1
        groups["screen" if counts[kind] <= limits[kind] else "rest"].append(key)
    if not groups["rest"]:
        raise IntakeError("lists", "the rest list would be empty",
                          "Draw enough cases to fill the screen and leave at least one further case.")
    return {
        root / "slices" / name / f"{stem}.ids": "".join(f"{key}\n" for key in keys).encode("ascii")
        for stem, keys in groups.items() for name in longcontext.LENGTHS
    }


def _write(root: Path, files: Mapping[Path, bytes], *, dry_run: bool) -> None:
    previous: dict[Path, bytes | None] = {}
    missing: set[Path] = set()
    try:
        for path in files:
            if any((root / parent).is_symlink() for parent in (path.relative_to(root), *path.relative_to(root).parents)):
                raise IntakeError("write", "a destination is a symbolic link", _SET_FIX)
            previous[path] = path.read_bytes() if path.exists() else None
            missing.update(parent for parent in path.parents if not parent.exists())
    except OSError as error:
        raise IntakeError("write", "a destination cannot be read", _SET_FIX) from error
    if dry_run:
        return
    touched = []
    verified = False
    try:
        for path, payload in files.items():
            touched.append(path)
            kits.write_atomic(path, payload)
        if not evalset.load_set(root).ok:
            raise IntakeError("validate", "the appended set failed validation", _SET_FIX)
        verified = True
    except OSError as error:
        raise IntakeError("write", "the batch cannot be written", "Check set permissions and retry.") from error
    finally:
        if not verified:
            failed = False
            for path in reversed(touched):
                try:
                    original = previous[path]
                    if original is None:
                        path.unlink(missing_ok=True)
                    else:
                        kits.write_atomic(path, original)
                except OSError:
                    failed = True
            for directory in sorted(missing, key=lambda item: len(item.parts), reverse=True):
                try:
                    directory.rmdir()
                except FileNotFoundError:
                    continue
                except OSError:
                    failed = True
            if failed:
                raise IntakeError("write", "the previous files could not all be restored", _SET_FIX)


def _admit(root: Path, pin: tuple[int, str] | None, records: list[evalset.Case], *,
           reviewer: str, on: str, dry_run: bool, stdout: TextIO) -> None:
    path = root / draw.CASE_PATH
    try:
        if not kits.hold_file(path, pin):
            raise IntakeError("set", "the case prefix changed after the draw", _DRAW_FIX)
        prefix = path.read_bytes() if path.exists() else b""
        loaded = evalset.load_set(root).loaded
    except OSError as error:
        raise IntakeError("set", "the set cannot be read", _SET_FIX) from error
    if loaded is None:
        raise IntakeError("set", "the set cannot be loaded", _SET_FIX)
    active = {key: loaded.cases_by_id[key] for key in loaded.active_ids
              if loaded.cases_by_id[key]["suite"] == longcontext.SUITE}
    used = {str(loaded.cases_by_id[key].get("cluster_id")) for key in loaded.active_ids}
    existing = loaded.cases_by_file.get(draw.CASE_PATH, ())
    first = 1 + max((int(str(case["id"]).rsplit("-", 1)[1]) for case in existing), default=0)
    lines = []
    for index, case in enumerate(records):
        key = draw.case_identifier(first + index)
        notes = case.pop("notes")
        case["review"] = {"by": reviewer, "on": on}
        case["notes"] = notes
        if evalset.case_findings(case, draw.CASE_PATH, len(existing) + index + 1):
            raise IntakeError("cases", f"case {key} fails the set shape", _REVIEW_FIX)
        cluster = str(case["cluster_id"])
        if cluster in used:
            raise IntakeError("cases", f"case {key} shares an answer cluster", "Draw distinct answer clusters and retry.")
        if case["id"] != key:
            raise IntakeError("draft", "the next case id differs from the draw", _DRAW_FIX)
        used.add(cluster)
        active[key] = case
        lines.append((json.dumps(case, separators=(",", ":")) + "\n").encode("ascii"))
    files = {path: prefix + b"".join(lines), **_lists(root, active)}
    _write(root, files, dry_run=dry_run)
    print(f"cases accepted {len(lines)} active {len(active)} dry-run {int(dry_run)}", file=stdout)


def main(argv: Sequence[str] | None = None, *, stdout: TextIO | None = None, stderr: TextIO | None = None) -> int:
    """Review and append the pinned draft to the local evaluation set."""
    output = sys.stdout if stdout is None else stdout
    errors = sys.stderr if stderr is None else stderr
    parser = kits.ArgumentParser("longcontext intake", errors, "start refused: invalid intake arguments\nFix: Check the intake flags.")
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--reviewer", required=True)
    parser.add_argument("--on", required=True)
    parser.add_argument("--set", type=Path, default=evalset.SET_ROOT)
    parser.add_argument("--dry-run", action="store_true")
    try:
        args = parser.parse_args(argv)
    except SystemExit as error:
        return int(error.code) if isinstance(error.code, int) else 2
    try:
        pin, records = _read(args.manifest)
        with kits.directory_lock(args.set):
            _admit(args.set, pin, records, reviewer=args.reviewer, on=args.on, dry_run=args.dry_run, stdout=output)
    except IntakeError as error:
        if error.stage == "lock":
            print("lock refused: the set directory cannot be locked", file=errors)
        else:
            print(f"{error.stage} refused: {error.problem}", file=errors)
        print(f"Fix: {error.fix}", file=errors)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
