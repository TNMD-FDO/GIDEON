"""Blind pairs order keys, record format and closed vocabularies."""

import re
from collections.abc import Mapping
from typing import Final

from gideon.evaluation.judgments import ATTORNEY_ROLE_PATTERN
from tools.panel import DIGEST_PREFIX_LENGTH, hash_json

KEY_FORMAT: Final[int] = 1  # exempt: a file format's number
RECORD_FORMAT: Final[int] = 1  # exempt: a file format's number
ARMS: Final = ("incumbent", "candidate")
SIDES: Final = ("A", "B")
PREFERENCES: Final = (*SIDES, "same")
POINT_MARKS: Final = ("right", "wrong")
SITTING: Final = "sitting"
REHEARSAL: Final = "rehearsal"
KINDS: Final = (SITTING, REHEARSAL)
SORTS: Final = ("preference", "point")
REASON_CODES: Final = (
    "clearer", "better-organized", "more-complete", "more-accurate", "better-supported", "more-concise",
)
READER_PATTERN: Final = re.compile(rf"(?:{ATTORNEY_ROLE_PATTERN.pattern}|CSA-[1-9][0-9]*)")

ARM_KEYS: Final = (
    "run_id", "run_started_at", "product_version", "stack", "kept_pin", "kept_file_pin",
    "generator_repo", "generator_revision",
)
ITEM_KEYS: Final = ("ordinal", "case_id", "arm_a", "claims", "content_hash")
_DIGEST_FIELDS: Final = (
    "key_format", "kind", "reader", "seed", "cap", *ARMS, "set_digest",
    "pairs", "unpaired", "names_a_model", "items",
)
KEY_KEYS: Final = (*_DIGEST_FIELDS, "digest")


def digest_prefix(digest: str) -> str:
    """The packet identifier on the returned marks file."""

    return digest[:DIGEST_PREFIX_LENGTH]


def key_digest(key: Mapping[str, object]) -> str:
    """Bind the whole ordered deal, including both arms and all item fields."""

    return hash_json({name: key[name] for name in _DIGEST_FIELDS})
