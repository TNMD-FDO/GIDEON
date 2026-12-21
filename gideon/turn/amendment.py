"""The amendment search's trigger, query text, and reserved seat count."""

from collections.abc import Iterable
from typing import Final

from gideon.extraction.contract import ExactObject, ObjectType

AMENDMENT_SENTENCE: Final = "Has Congress amended this statute?"  # E76's starting sentence.
AMENDMENT_SEATS: Final = 3  # E76's starting seat count.
TRIGGER_TYPES: Final[frozenset[ObjectType]] = frozenset({"statute", "appendix_statute", "bare_section"})


def triggered(objects: Iterable[ExactObject]) -> bool:
    """Report whether any extracted object triggers the amendment search."""

    return any(obj.type in TRIGGER_TYPES for obj in objects)


def search_text(message: str) -> str:
    """Append the fixed amendment question to the original message."""

    return f"{message} {AMENDMENT_SENTENCE}"
