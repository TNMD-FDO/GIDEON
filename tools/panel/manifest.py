"""Read and validate a synthesis panel packet's manifest."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final
from uuid import UUID

from gideon.evaluation import panel_record
from gideon.evaluation.judgments import ATTORNEY_ROLE_PATTERN
from gideon.evaluation.kept_answers import KeptPin
from gideon.host.render.ci import CI_STACK, PRODUCTION_STACK
from tools import kits
from tools.panel import ITEM_KEYS, MANIFEST_KEYS, PACKET_FORMAT, packet_digest

_MANIFEST_FIX: Final = "Use the original manifest from the packet build, then retry."
_FORMAT_FIX: Final = "Build the packet again with this release's panel packet builder, then retry."
_PARTS: Final = (panel_record.RANDOM, panel_record.FAILURE_ENRICHED)


@dataclass(frozen=True, slots=True)
class Item:
    ordinal: int
    case_id: str
    repeat: int
    part: str
    judge_grade: int
    arm: str
    basis: str
    content_hash: str


@dataclass(frozen=True, slots=True)
class Manifest:
    kind: str
    run_id: str
    run_started_at: datetime
    product_version: str
    stack: str
    judge_prompt: str
    reader: str
    digest: str
    items: tuple[Item, ...]
    first_digest: str | None
    kept_file_pin: KeptPin
    kept_pin: KeptPin | None
    set_digest: str
    drawn: Mapping[str, int]


class ManifestError(Exception):
    """A content-free manifest refusal and its fix."""

    def __init__(self, problem: str, fix: str) -> None:
        super().__init__(problem)
        self.problem = problem
        self.fix = fix


def _invalid_manifest() -> ManifestError:
    return ManifestError("manifest has an invalid packet shape", _MANIFEST_FIX)


def _identifier(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and not any(character in value for character in "\r\n\x00")


def _counts(value: object) -> bool:
    return (
        isinstance(value, Mapping) and value.keys() == set(_PARTS)
        and all(type(count) is int and count >= 0 for count in value.values())
    )


def _pin(value: object) -> KeptPin:
    if (
        not isinstance(value, dict) or value.keys() != {"lines", "sha256"}
        or type(value["lines"]) is not int or value["lines"] < 1 or not kits.is_hex(value["sha256"])
    ):
        raise _invalid_manifest()
    return KeptPin(value["lines"], value["sha256"])


def _items(value: object) -> tuple[Item, ...]:
    if not isinstance(value, list) or not value:
        raise _invalid_manifest()
    items: list[Item] = []
    identities: set[tuple[str, int]] = set()
    for raw in value:
        if not isinstance(raw, dict) or raw.keys() != set(ITEM_KEYS):
            raise _invalid_manifest()
        ordinal, case_id, repeat, part, grade = (
            raw["ordinal"], raw["case_id"], raw["repeat"], raw["part"], raw["judge_grade"],
        )
        arm, basis, content_hash = raw["arm"], raw["basis"], raw["content_hash"]
        if (
            type(ordinal) is not int or ordinal < 1 or not _identifier(case_id)
            or type(repeat) is not int or repeat < 1 or part not in _PARTS
            or type(grade) is not int or not 0 <= grade <= 3 or not kits.is_hex(content_hash)
            or arm not in panel_record.ARMS or basis not in panel_record.BASES or (case_id, repeat) in identities
        ):
            raise _invalid_manifest()
        items.append(Item(ordinal, case_id, repeat, part, grade, arm, basis, content_hash))
        identities.add((case_id, repeat))
    items.sort(key=lambda item: item.ordinal)
    if any(item.ordinal != ordinal for ordinal, item in enumerate(items, 1)):
        raise _invalid_manifest()
    return tuple(items)


def load_manifest(path: Path) -> Manifest:
    """Read a current-format manifest and verify its packet digest."""

    try:
        manifest = kits.read_manifest(
            path, keys=MANIFEST_KEYS, format_field="packet_format", format_value=PACKET_FORMAT,
            unreadable=lambda: ManifestError("manifest cannot be read as UTF-8", _MANIFEST_FIX),
            not_json=lambda: ManifestError("manifest is not JSON", _MANIFEST_FIX),
            unsupported_format=lambda: ManifestError("unsupported packet format", _FORMAT_FIX),
            invalid_shape=_invalid_manifest,
        )
    except RecursionError as error:
        raise _invalid_manifest() from error
    kind, reader = manifest["kind"], manifest["reader"]
    raw_run, raw_start, stack = manifest["run_id"], manifest["run_started_at"], manifest["stack"]
    version, prompt = manifest["product_version"], manifest["judge_prompt"]
    set_digest, first_digest = manifest["set_digest"], manifest["first_digest"]
    asked, drawn = manifest["asked"], manifest["drawn"]
    if (
        kind not in panel_record.KINDS
        or not isinstance(reader, str) or ATTORNEY_ROLE_PATTERN.fullmatch(reader) is None
        or not isinstance(raw_run, str) or not isinstance(raw_start, str) or stack not in (PRODUCTION_STACK, CI_STACK)
        or not _identifier(version) or not _identifier(prompt)
        or type(manifest["seed"]) is not int or not kits.is_hex(manifest["digest"])
        or not kits.is_hex(set_digest) or not _counts(asked) or not _counts(drawn)
        or (kind == panel_record.SECOND_READER) != (first_digest is not None)
        or (first_digest is not None and (not kits.is_hex(first_digest) or first_digest == manifest["digest"]))
    ):
        raise _invalid_manifest()
    kept_file_pin = _pin(manifest["kept_file_pin"])
    kept_pin = None if manifest["kept_pin"] is None else _pin(manifest["kept_pin"])
    items = _items(manifest["items"])
    if kind == panel_record.SECOND_READER and (
        asked[panel_record.FAILURE_ENRICHED] or drawn[panel_record.FAILURE_ENRICHED]
        or any(item.part != panel_record.RANDOM for item in items)
    ):
        raise _invalid_manifest()
    try:
        run_id = str(UUID(raw_run))
        started = datetime.fromisoformat(raw_start)
        digest = packet_digest(manifest)
    except (ValueError, OverflowError) as error:
        raise _invalid_manifest() from error
    if started.utcoffset() is None:
        raise _invalid_manifest()
    if digest != manifest["digest"]:
        raise ManifestError("packet digest does not match the manifest", _MANIFEST_FIX)
    return Manifest(
        kind, run_id, started, version, stack, prompt, reader, digest, items,
        first_digest, kept_file_pin, kept_pin, set_digest, drawn,
    )
