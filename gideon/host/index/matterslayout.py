"""Release store layout for the matters collection."""

from typing import Any, Final

COLLECTION_NAME: Final = "matters"
# exempt: the layout number is an identity, moved with the store bodies.
LAYOUT_NUMBER: Final = 1


# The worker's citation analyzer is shared by contract with the host layout.
_CITATION_FORMS: Final = (
    ("§§", "sections"), ("§", "section"),
    ("U.S.C.", "usc"), ("C.F.R.", "cfr"), ("U.S.S.G.", "ussg"),
    ("Fed. R. Crim. P.", "fedrcrimp"), ("Fed. R. Civ. P.", "fedrcivp"),
    ("Fed. R. App. P.", "fedrappp"), ("Fed. R. Evid.", "fedrevid"),
)
INDEX_BODY: Final[dict[str, Any]] = {
    "settings": {
        "number_of_shards": 1,
        "refresh_interval": "1s",
        "translog.durability": "request",
        "analysis": {
            "char_filter": {"citation_forms": {
                "type": "mapping",
                "mappings": [rf"{form} => \u0020{token}\u0020" for form, token in _CITATION_FORMS],
            }},
            "analyzer": {"citation": {
                "type": "custom", "char_filter": ["citation_forms"],
                "tokenizer": "standard", "filter": ["lowercase"],
            }},
        },
    },
    "mappings": {
        "dynamic": "strict", "_meta": {"layout_number": LAYOUT_NUMBER},
        "properties": {
            "text": {"type": "text", "analyzer": "citation"},
            **{key: {"type": "keyword"} for key in (
                "kb_id", "chunk_id", "doc_id", "content_hash",
                "doc_type", "profile", "section_type", "dupe_cluster",
            )},
            **{key: {"type": "integer"} for key in ("ordinal", "char_start", "char_end", "token_count")},
            "boilerplate": {"type": "boolean"},
        },
    },
}


def collection_body(dimensions: int) -> dict[str, Any]:
    """Create the vector configuration with the profile's vector width."""

    # E78 starting value: per-tenant graphs and an int8 copy in memory.
    return {
        "vectors": {"size": dimensions, "distance": "Cosine", "datatype": "float16", "on_disk": True},
        "hnsw_config": {"m": 0, "payload_m": 16, "ef_construct": 100},
        "quantization_config": {"scalar": {"type": "int8", "always_ram": True}},
    }


PAYLOAD_INDEXES: Final[dict[str, str | dict[str, str | bool]]] = {
    "kb_id": {"type": "keyword", "is_tenant": True},
    **dict.fromkeys(("doc_id", "doc_type", "profile", "section_type", "dupe_cluster"), "keyword"),
}

LEXICAL_FIELDS: Final[tuple[str, ...]] = tuple(INDEX_BODY["mappings"]["properties"])
PAYLOAD_KEYS: Final[tuple[str, ...]] = (*PAYLOAD_INDEXES, "chunk_id", "boilerplate")
