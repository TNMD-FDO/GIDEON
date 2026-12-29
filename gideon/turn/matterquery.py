"""Build matter queries that require a validated tenant set."""

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Final, Self, final

TENANT_PATTERN: Final = r"(session:)?[A-Za-z0-9_-]{1,128}"
FIELDS: Final = ("chunk_id", "doc_id", "kb_id", "dupe_cluster", "boilerplate", "section_type")

type Restriction = tuple[str, tuple[str, ...]]


class TenantsRefused(ValueError):
    """A content-free refusal of an invalid tenant set."""

    def __init__(self) -> None:
        super().__init__("A non-empty set of well-formed tenant ids is required.")


@final
@dataclass(frozen=True, slots=True, repr=False)
class Tenants:
    """The sorted, unique tenant ids required by a matter query."""

    ids: tuple[str, ...]
    restriction: Restriction | None = None

    @classmethod
    def of(cls, ids: Iterable[str], *, restriction: Restriction | None = None) -> Self:
        """Build a tenant value from an iterable of ids."""

        if isinstance(ids, str):
            raise TenantsRefused()
        try:
            values = tuple(ids)
        except Exception:  # noqa: BLE001 - a failed iterable cannot supply a validated tenant set.
            raise TenantsRefused() from None
        return cls(values, restriction)

    def __post_init__(self) -> None:
        if type(self.ids) is not tuple or not self.ids or any(
            not isinstance(identifier, str) or re.fullmatch(TENANT_PATTERN, identifier) is None
            for identifier in self.ids
        ):
            raise TenantsRefused()
        object.__setattr__(self, "ids", tuple(sorted(set(self.ids))))
        if self.restriction is None:
            return
        if type(self.restriction) is not tuple or len(self.restriction) != 2:
            raise TenantsRefused()
        tenant, documents = self.restriction
        if (
            not isinstance(tenant, str) or tenant not in self.ids or type(documents) is not tuple or not documents
            or any(not isinstance(doc, str) or re.fullmatch(r"[0-9a-f]{64}", doc) is None for doc in documents)
        ):
            raise TenantsRefused()
        object.__setattr__(self, "restriction", (tenant, tuple(sorted(set(documents)))))

    def permits(self, kb_id: object, doc_id: object) -> bool:
        """Check both fields because a granted chat can hold documents absent from this turn."""
        if kb_id not in self.ids or not isinstance(doc_id, str) or not doc_id:
            return False
        if self.restriction is None:
            return True
        tenant, documents = self.restriction
        return kb_id != tenant or doc_id in documents

    def singles(self) -> tuple["Tenants", ...]:
        """Give each granted tenant its own query filter in id order."""
        restricted = self.restriction[0] if self.restriction else None
        return tuple(Tenants((kb,), self.restriction if kb == restricted else None) for kb in self.ids)


def _tenant_ids(tenants: Tenants) -> list[str]:
    if type(tenants) is not Tenants or tenants.restriction is not None:
        raise TenantsRefused()
    return list(tenants.ids)


def _grants(tenants: Tenants) -> tuple[list[str], Restriction | None]:
    """Separate whole grants so their alternative cannot admit the restricted tenant."""
    if type(tenants) is not Tenants:
        raise TenantsRefused()
    if tenants.restriction is None:
        return _tenant_ids(tenants), None
    restriction = tenants.restriction
    return [kb for kb in tenants.ids if kb != restriction[0]], restriction


def _dense_filter(tenants: Tenants) -> dict[str, object]:
    ids, restriction = _grants(tenants)
    whole = {"key": "kb_id", "match": {"any": ids}}
    if restriction is None:
        return {"must": [whole]}
    kb_id, documents = restriction
    limited: dict[str, object] = {"must": [
        {"key": "kb_id", "match": {"any": [kb_id]}},
        {"key": "doc_id", "match": {"any": list(documents)}},
    ]}
    return {"should": [whole, limited]} if ids else limited


def _lexical_filter(tenants: Tenants) -> list[dict[str, object]]:
    ids, restriction = _grants(tenants)
    whole: dict[str, object] = {"terms": {"kb_id": ids}}
    if restriction is None:
        return [whole]
    kb_id, documents = restriction
    limited: list[dict[str, object]] = [{"terms": {"kb_id": [kb_id]}}, {"terms": {"doc_id": list(documents)}}]
    if not ids:
        return limited
    return [{"bool": {"should": [whole, {"bool": {"filter": limited}}], "minimum_should_match": 1}}]


def dense_body(vector: Sequence[float], limit: int, *, tenants: Tenants) -> dict[str, object]:
    """Build a vector query filtered to the permitted tenants."""

    return {
        "query": list(vector),
        "limit": limit,
        "with_payload": list(FIELDS),
        "with_vector": False,
        "filter": _dense_filter(tenants),
    }


def lexical_body(message: str, limit: int, *, tenants: Tenants) -> dict[str, object]:
    """Build a lexical query that filters to the permitted tenants before scoring."""

    return {
        "query": {"bool": {
            "must": [{"match": {"text": message}}],
            "filter": _lexical_filter(tenants),
        }},
        "size": limit,
        "_source": list(FIELDS),
    }


_PASSAGE_FIELDS = ("text", "section_type", "doc_id", "token_count", "chunk_id", "kb_id")


def _chunk_read(chunk_ids: Sequence[str], filters: list[dict[str, object]], fields: Sequence[str]) -> dict[str, object]:
    chunks = [] if isinstance(chunk_ids, str) else list(dict.fromkeys(chunk_ids))
    if not chunks:
        raise ValueError("A passage read requires at least one chunk id.")
    return {
        "query": {"bool": {"filter": [
            *filters,
            {"terms": {"chunk_id": chunks}},
        ]}},
        "collapse": {"field": "chunk_id"},
        "size": len(chunks),
        "_source": list(fields),
    }


def passages_body(chunk_ids: Sequence[str], *, tenants: Tenants) -> dict[str, object]:
    """Read one passage per chunk across the granted tenants."""
    return _chunk_read(chunk_ids, _lexical_filter(tenants), _PASSAGE_FIELDS)


def carry_body(chunk_ids: Sequence[str], *, tenants: Tenants) -> dict[str, object]:
    """Read granted passages with the fields needed for carry selection."""
    return _chunk_read(chunk_ids, _lexical_filter(tenants), (*_PASSAGE_FIELDS, "dupe_cluster", "boilerplate"))
