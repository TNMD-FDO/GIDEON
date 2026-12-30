"""Encoding facts shared by parse wires and the versioned plain text wire."""

import json
from dataclasses import asdict
from typing import Final

from .encoding import EncodingFacts, Reading

__all__ = ["TEXT_WIRE_VERSION", "EncodingFacts", "Reading", "TextWireError", "facts_object", "read_facts",
           "read_text", "write_text"]

# exempt: wire identity.
TEXT_WIRE_VERSION: Final = 1


class TextWireError(ValueError):
    """The encoding facts or the text wire are invalid."""


def facts_object(facts: EncodingFacts) -> dict[str, object]:
    return asdict(facts)


def read_facts(value: object) -> EncodingFacts:
    if not isinstance(value, dict) or value.keys() != {"word", "assumed", "replaced"}:
        raise TextWireError
    try:
        return EncodingFacts(**value)
    except ValueError:
        raise TextWireError from None


def write_text(reading: Reading) -> bytes:
    header = {"version": TEXT_WIRE_VERSION, "facts": facts_object(reading.facts)}
    return json.dumps(header).encode("ascii") + b"\n" + reading.text.encode("utf-8")


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise TextWireError
    return result


def read_text(wire: bytes) -> Reading:
    header, separator, body = wire.partition(b"\n")
    if not separator:
        raise TextWireError
    try:
        value = json.loads(header.decode("utf-8"), object_pairs_hook=_unique)
        if not isinstance(value, dict) or value.keys() != {"version", "facts"}:
            raise TextWireError
        if type(value["version"]) is not int or value["version"] != TEXT_WIRE_VERSION:
            raise TextWireError
        return Reading(body.decode("utf-8"), read_facts(value["facts"]))
    except (ValueError, RecursionError):
        raise TextWireError from None
