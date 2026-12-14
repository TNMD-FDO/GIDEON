"""Shared kept-file and page helpers for the panel packet builders."""

import json
import re
from collections.abc import Mapping
from pathlib import Path
from string import Template
from typing import Final

from gideon.evaluation import kept_answers
from tools import kits

SLICE: Final = "research-qa-synthesis"
KEPT_FIX: Final = "Use the original kept answers file for the selected synthesis run, then retry."
RUN_FIX: Final = "Use the id of the recorded synthesis run named in the kept file, then retry."
_ROW: Final = re.compile(r"<!-- row:(\w+) -->(.*?)<!-- end-row:\1 -->", re.DOTALL)


def read_kept(
    path: Path, run_id: str, *, run_fix: str,
) -> tuple[kept_answers.KeptHeader, tuple[kept_answers.KeptAnswer, ...], kept_answers.KeptPin]:
    try:
        is_file = path.is_file()
    except OSError as error:
        raise kits.DraftError("kept", "kept input cannot be checked", KEPT_FIX) from error
    if not is_file:
        raise kits.DraftError("kept", "kept input is not a readable file", KEPT_FIX)
    kept = kept_answers.read(path)
    if kept.findings:
        details = ", ".join(str(finding) for finding in kept.findings)
        raise kits.DraftError("kept", f"{len(kept.findings)} findings ({details})", KEPT_FIX)
    assert kept.header is not None and kept.pin is not None
    if kept.header.run_id != run_id or kept.header.slice != SLICE:
        raise kits.DraftError("kept", "kept header does not name the selected synthesis run", run_fix)
    return kept.header, kept.answers, kept.pin


def hold_pin(recorded: kept_answers.KeptPin | None, pin: kept_answers.KeptPin, *, rehearsal: bool) -> None:
    if recorded is None and not rehearsal:
        raise kits.DraftError("record", "run has no recorded kept pin", "Use a pinned run or pass --rehearsal to try the kit.")
    if recorded is not None and recorded != pin:
        raise kits.DraftError("record", "kept file does not match the recorded pin", KEPT_FIX)


def identities(cases: set[tuple[str, int]]) -> str:
    return ", ".join(f"{case_id!r}/{repeat}" for case_id, repeat in sorted(cases)) or "none"


def page_json(value: object) -> str:
    return json.dumps(value, separators=(",", ":")).replace("<", r"\u003c")


def load_template(path: Path) -> tuple[Template, dict[str, Template]]:
    source = path.read_text(encoding="utf-8")
    return Template(_ROW.sub("", source)), {match[1]: Template(match[2]) for match in _ROW.finditer(source)}


def manifest_bytes(manifest: Mapping[str, object], keys: tuple[str, ...]) -> bytes:
    return (json.dumps({key: manifest[key] for key in keys}, separators=(",", ":")) + "\n").encode("utf-8")
