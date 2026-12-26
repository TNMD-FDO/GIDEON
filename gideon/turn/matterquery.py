"""Build matter queries that require a validated tenant set."""

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Final, Self, final

TENANT_PATTERN: Final = r"(session:)?[A-Za-z0-9_-]{1,128}"
FIELDS: Final = ("chunk_id", "doc_id", "kb_id", "dupe_cluster", "boilerplate", "section_type")


class TenantsRefused(ValueError):
    """A content-free refusal of an invalid tenant set."""

    def __init__(self) -> None:
        super().__init__("A non-empty set of well-formed tenant ids is required.")


@final
@dataclass(frozen=True, slots=True)
class Tenants:
    """The sorted, unique tenant ids required by a matter query."""

    ids: tuple[str, ...]

    @classmethod
    def of(cls, ids: Iterable[str]) -> Self:
        """Build a tenant value from an iterable of ids."""

        if isinstance(ids, str):
            raise TenantsRefused()
        try:
            values = tuple(ids)
        except Exception:  # noqa: BLE001 - a failed iterable cannot supply a validated tenant set.
            raise TenantsRefused() from None
        return cls(values)

    def __post_init__(self) -> None:
        if type(self.ids) is not tuple or not self.ids or any(
            not isinstance(identifier, str) or re.fullmatch(TENANT_PATTERN, identifier) is None
            for identifier in self.ids
        ):
            raise TenantsRefused()
        object.__setattr__(self, "ids", tuple(sorted(set(self.ids))))

    def singles(self) -> tuple["Tenants", ...]:
        """Give each granted tenant its own query filter in id order."""
        return tuple(Tenants((identifier,)) for identifier in self.ids)


def _tenant_ids(tenants: Tenants) -> list[str]:
    if type(tenants) is not Tenants:
        raise TenantsRefused()
    return list(tenants.ids)


def dense_body(vector: Sequence[float], limit: int, *, tenants: Tenants) -> dict[str, object]:
    """Build a vector query filtered to the permitted tenants."""

    ids = _tenant_ids(tenants)
    return {
        "query": list(vector),
        "limit": limit,
        "with_payload": list(FIELDS),
        "with_vector": False,
        "filter": {"must": [{"key": "kb_id", "match": {"any": ids}}]},
    }


def lexical_body(message: str, limit: int, *, tenants: Tenants) -> dict[str, object]:
    """Build a lexical query that filters to the permitted tenants before scoring."""

    ids = _tenant_ids(tenants)
    return {
        "query": {"bool": {
            "must": [{"match": {"text": message}}],
            "filter": [{"terms": {"kb_id": ids}}],
        }},
        "size": limit,
        "_source": list(FIELDS),
    }


def passages_body(chunk_ids: Sequence[str], *, tenants: Tenants) -> dict[str, object]:
    """Read one passage per chunk across the granted tenants."""
    ids = _tenant_ids(tenants)
    chunks = [] if isinstance(chunk_ids, str) else list(dict.fromkeys(chunk_ids))
    if not chunks:
        raise ValueError("A passage read requires at least one chunk id.")
    return {
        "query": {"bool": {"filter": [
            {"terms": {"kb_id": ids}},
            {"terms": {"chunk_id": chunks}},
        ]}},
        "collapse": {"field": "chunk_id"},
        "size": len(chunks),
        "_source": ["text", "section_type", "doc_id", "token_count", "chunk_id", "kb_id"],
    }
