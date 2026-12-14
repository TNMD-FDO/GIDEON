"""The segmenter leg's wire constants, shared by the host and image.

Keep this module importable where the image's dependencies are absent.
"""

import re
from typing import Final

REQUEST_KEYS: Final[tuple[str, ...]] = ("id", "column", "opinion_type", "per_curiam", "original")
REPLY_KEYS: Final[tuple[str, ...]] = (
    "id", "sha256", "length", "sections", "markers", "pgmap_checked", "pgmap_disagreeing",
)
# The evaluation set's segmenter id rule, restated for the image and held equal by a test.
CASE_ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"segmenter-[0-9]{3,}")
ENTRY_MODULE: Final[str] = "gideon.worker.segmenter_leg"
