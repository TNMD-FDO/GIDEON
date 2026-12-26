"""The passage value shared by retrieved and frozen turns, free of the store client.

The eval reads frozen evidence on the bare host, which has no ``httpx``, so the
value lives apart from the lexical store's reader.
"""

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class Passage:
    """One ranked chunk and its text from the lexical serving copy."""

    chunk_id: str
    pool_rank: int
    section_type: str
    text: str = field(repr=False)
    doc_id: str
    section_id: str
    token_count: int


@dataclass(frozen=True, slots=True)
class MatterPassage:
    """One ranked upload chunk and its text from the tenant-filtered read."""

    chunk_id: str
    pool_rank: int
    section_type: str = field(repr=False)
    text: str = field(repr=False)
    doc_id: str
    token_count: int
