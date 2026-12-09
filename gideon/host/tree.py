"""Paths in the running GIDEON tree."""

from pathlib import Path
from typing import Final

START_HERE_CARD: Final = "docs/runbooks/start-here.md"


def tree_root() -> Path:
    """Return the root of the tree containing this module."""
    return Path(__file__).parents[2]
