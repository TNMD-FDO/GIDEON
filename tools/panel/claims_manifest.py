"""Read and validate a synthesis panel claims packet's manifest."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final
from uuid import UUID

from gideon.evaluation import panel_record, span_grounding
from gideon.evaluation.judgments import ATTORNEY_ROLE_PATTERN
from gideon.evaluation.kept_answers import KeptPin
from gideon.host.render.ci import CI_STACK, PRODUCTION_STACK
from tools import kits
from tools.panel import (
    CLAIMS_FORMAT,
    CLAIMS_FORMAT_FIELD,
    CLAIMS_ITEM_KEYS,
    CLAIMS_MANIFEST_KEYS,
    claims_digest,
    manifest,
)

_MANIFEST_FIX: Final = "Use the original claims manifest from the packet build, then retry."
_FORMAT_FIX: Final = "Build the claims packet again with this release's panel packet builder, then retry."
_PARTS: Final = (panel_record.RANDOM, panel_record.FAILURE_ENRICHED)


@dataclass(frozen=True, slots=True)
class Item:
    ordinal: int
    case_id: str
    repeat: int
    claim: int
    part: str
    judge_verdict: str
    content_hash: str


@dataclass(frozen=True, slots=True)
class Manifest:
    kind: str
    run_id: str
    run_started_at: datetime
    product_version: str
    stack: str
    support_prompt: str
    reader: str
    digest: str
    items: tuple[Item, ...]
    kept_file_pin: KeptPin
    kept_pin: KeptPin | None
    eligible_claims: int
    unsupported_claims: int
    unkept_claims: int
    drawn: Mapping[str, int]


def _invalid_manifest() -> manifest.ManifestError:
    return manifest.ManifestError("manifest has an invalid claims packet shape", _MANIFEST_FIX)


def _identifier(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and not any(character in value for character in "\r\n\x00")


def _count(value: object) -> bool:
    return type(value) is int and value >= 0


def _counts(value: object) -> bool:
    return isinstance(value, Mapping) and value.keys() == set(_PARTS) and all(_count(count) for count in value.values())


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
    identities: set[tuple[str, int, int]] = set()
    for raw in value:
        if not isinstance(raw, dict) or raw.keys() != set(CLAIMS_ITEM_KEYS):
            raise _invalid_manifest()
        ordinal, case_id, repeat, claim = raw["ordinal"], raw["case_id"], raw["repeat"], raw["claim"]
        part, verdict, content_hash = raw["part"], raw["judge_verdict"], raw["content_hash"]
        if (
            type(ordinal) is not int or ordinal < 1 or not _identifier(case_id)
            or type(repeat) is not int or repeat < 1 or type(claim) is not int or claim < 1
            or part not in _PARTS or not isinstance(verdict, str) or verdict not in span_grounding.VERDICTS
            or not kits.is_hex(content_hash) or (case_id, repeat, claim) in identities
        ):
            raise _invalid_manifest()
        items.append(Item(ordinal, case_id, repeat, claim, part, verdict, content_hash))
        identities.add((case_id, repeat, claim))
    items.sort(key=lambda item: item.ordinal)
    if any(item.ordinal != ordinal for ordinal, item in enumerate(items, 1)):
        raise _invalid_manifest()
    return tuple(items)


def load_manifest(path: Path) -> Manifest:
    """Read a current-format claims manifest and verify its packet digest."""

    try:
        document = kits.read_manifest(
            path, keys=CLAIMS_MANIFEST_KEYS, format_field=CLAIMS_FORMAT_FIELD, format_value=CLAIMS_FORMAT,
            unreadable=lambda: manifest.ManifestError("manifest cannot be read as UTF-8", _MANIFEST_FIX),
            not_json=lambda: manifest.ManifestError("manifest is not JSON", _MANIFEST_FIX),
            unsupported_format=lambda: manifest.ManifestError("unsupported claims packet format", _FORMAT_FIX),
            invalid_shape=_invalid_manifest,
        )
    except manifest.ManifestError as error:
        raise error from None
    except RecursionError:
        raise _invalid_manifest() from None
    kind, reader = document["kind"], document["reader"]
    raw_run, raw_start, stack = document["run_id"], document["run_started_at"], document["stack"]
    version, prompt = document["product_version"], document["support_prompt"]
    eligible, unsupported, unkept = document["eligible_claims"], document["unsupported_claims"], document["unkept_claims"]
    asked, drawn = document["asked"], document["drawn"]
    if (
        kind not in (panel_record.SITTING, panel_record.REHEARSAL)
        or not isinstance(reader, str) or ATTORNEY_ROLE_PATTERN.fullmatch(reader) is None
        or not isinstance(raw_run, str) or not isinstance(raw_start, str) or stack not in (PRODUCTION_STACK, CI_STACK)
        or not _identifier(version) or not _identifier(prompt)
        or type(document["seed"]) is not int or not kits.is_hex(document["digest"])
        or not all(_count(count) for count in (eligible, unsupported, unkept))
        or not _counts(asked) or not _counts(drawn)
    ):
        raise _invalid_manifest()
    kept_file_pin = _pin(document["kept_file_pin"])
    kept_pin = None if document["kept_pin"] is None else _pin(document["kept_pin"])
    items = _items(document["items"])
    try:
        run_id = str(UUID(raw_run))
        started = datetime.fromisoformat(raw_start)
        digest = claims_digest(document)
    except (ValueError, OverflowError):
        raise _invalid_manifest() from None
    if started.utcoffset() is None:
        raise _invalid_manifest()
    if digest != document["digest"]:
        raise manifest.ManifestError("packet digest does not match the manifest", _MANIFEST_FIX)
    return Manifest(
        kind, run_id, started, version, stack, prompt, reader, digest, items,
        kept_file_pin, kept_pin, eligible, unsupported, unkept, drawn,
    )
