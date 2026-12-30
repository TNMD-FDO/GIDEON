"""Ordered keys for a long-context draw and its pinned case lines."""

from typing import Final

# exempt: the draw file format number
MANIFEST_FORMAT: Final[int] = 1
MANIFEST_KEYS: Final[tuple[str, ...]] = (
    "format", "definition", "case_pin", "seed", "generation", "corpus_lockfile",
    "model", "window", "entries", "discards", "draft_sha256",
)
ENTRY_KEYS: Final[tuple[str, ...]] = ("id", "kind", "opinions", "tokens", "draft_sha256")
DRAFT_KEYS: Final[tuple[str, ...]] = (
    "id", "suite", "category", "branch", "kind", "depth", "answer", "fillers",
    "expected", "labels", "cluster_id", "notes",
)
DISCARD_REASONS: Final[tuple[str, ...]] = (
    "court", "answer-cluster", "opinion-size", "no-section-key", "no-sentence",
    "same-cluster", "duplicate", "same-date", "same-quote", "same-key", "section-number",
    "label-collision", "short-pool",
)
