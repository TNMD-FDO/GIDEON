"""Read a separate opinion's disposition into its recorded form."""

import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

# exempt: the closed forms come from the corpus-2026-10-13 reading on 2026-12-22,
# with a floor of 20 readings. A change to the list reaches previously read
# sections only by a migration deleting null-form rows, at the developer's ruling.
FORMS: Final = (
    "dissenting",
    "concurring",
    "concurring in the judgment",
    "concurring in part and dissenting in part",
    "concurring in part and concurring in the judgment",
    "concurring in the result",
    "dissenting in part",
    "concurring in part",
    "concurring in the judgment in part and dissenting in part",
    "concurring and dissenting",
    "dissenting in part and concurring in part",
    "concurring specially",
    "concurring in part, concurring in the judgment in part, and dissenting in part",
    "concurring in part and concurring in the result",
)
# Move with any change to the list, the table, or the fold.
FORM_RULE: Final = 1


@dataclass(frozen=True, slots=True)
class SectionFormRow:
    """One section's form reading, including a read with no listed form."""

    section_id: str
    form: str | None


def _wording(disposition: str) -> str:
    letters = "".join(char if char.isalpha() else " " for char in disposition.casefold())
    words = " ".join(letters.split())
    return re.sub(r"\bin (judgment|result)\b", r"in the \1", words)


_FORMS_BY_WORDING: Final = MappingProxyType({
    **{_wording(form): form for form in FORMS},
    "concurring in part dissenting in part": "concurring in part and dissenting in part",
    "dissenting in part concurring in part": "dissenting in part and concurring in part",
})


def fold(disposition: str) -> str | None:
    """Return the listed form of the whole disposition, if it has one."""
    return _FORMS_BY_WORDING.get(_wording(disposition))
