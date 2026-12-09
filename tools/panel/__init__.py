"""The synthesis panel kit's packet format and manifest digest for both readers."""

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Final, cast

PACKET_FORMAT: Final[int] = 3  # exempt: a file format's number
DIGEST_PREFIX_LENGTH: Final[int] = 16  # exempt: an identifier's length, the grading kit's

_DIGEST_FIELDS: Final = (
    "packet_format", "kind", "run_id", "run_started_at", "product_version", "stack",
    "kept_pin", "judge_prompt", "reader", "seed", "set_digest", "first_digest", "kept_file_pin",
)
ITEM_KEYS: Final = ("ordinal", "case_id", "repeat", "part", "judge_grade", "arm", "basis", "content_hash")
MANIFEST_KEYS: Final = (*_DIGEST_FIELDS, "items", "asked", "drawn", "digest")


def hash_json(value: object) -> str:
    """Hash compact, key-sorted JSON encoded as UTF-8."""

    payload = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def packet_digest(manifest: Mapping[str, object]) -> str:
    """Recompute the digest of a validated manifest from its bound fields."""

    items = cast(Sequence[Mapping[str, object]], manifest["items"])
    ordered = sorted(items, key=lambda item: cast(int, item["ordinal"]))
    return hash_json({
        **{key: manifest[key] for key in _DIGEST_FIELDS},
        "items": [{key: item[key] for key in ITEM_KEYS} for item in ordered],
    })
