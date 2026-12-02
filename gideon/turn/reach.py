"""Read whether the question asks for every instance of an authority."""

import re
from typing import Final

EVERY_INSTANCE_RULE: Final = "every-instance@1"

# A court, reporter, or citation abbreviation keeps its clause: a single letter (U.S., S. Ct.),
# a token with an inner period (F.3d), or a listed short form. Its period is dropped before the
# split, so every other period followed by a space or the end still closes a sentence.
_ABBREVIATION = re.compile(
    r"\b(?:[a-z]|[a-z]+\.[a-z0-9.]*"
    r"|cir|ct|app|dist|supp|fed|no|nos|v|vs|ed|civ|crim|stat|ann|rev|div|sup"
    r"|cal|colo|conn|fla|ill|kan|mass|md|mich|minn|miss|mont|neb|nev|okla|pa|tenn|tex|va|wash|wis)\."
)
_CLAUSE_BREAK = re.compile(
    r"\.(?=\s|\Z)|[!?;:,—…]"
    r"|\b(?:and then|but|yet|because|although|whereas|if|unless|whether|while|until|when)\b"
)
_UNIVERSAL = re.compile(r"\b(?:any and all|every|all|each|(?:complete|comprehensive) list|exhaustive|how many)\b")
_AUTHORITY = re.compile(r"\b(?:cases?|decisions?|opinions?|holdings?|authorit(?:y|ies)|courts?|instances?)\b")


def asks_for_every_instance(message: str) -> bool:
    """Find a universal wording followed by an authority noun in one clause."""

    folded = " ".join(message.casefold().split())
    kept = _ABBREVIATION.sub(lambda abbreviation: abbreviation.group(0)[:-1], folded)
    return any(
        (universal := _UNIVERSAL.search(clause)) is not None and _AUTHORITY.search(clause, universal.end()) is not None
        for clause in _CLAUSE_BREAK.split(kept)
    )
