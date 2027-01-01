"""Read display references from extraction keys and assemble Legal's search facts.

A keyed reference shows only the fields its section-level key holds, and a case
citation only its corrected reporter cite. Every other reference shows by kind,
and no typed text is read. Whether every search missed is read before the display
lists are capped.
"""

import re
from collections.abc import Sequence

from gideon.extraction import contract
from gideon.turn import notice

# One anchored pattern per key shape the extraction contract declares. A named
# ``form`` group picks the rule set's display form.
_KEY_PATTERNS: dict[str, re.Pattern[str]] = {
    obj_type: re.compile(pattern) for obj_type, pattern in {
        "statute": r"/us/usc/t(?P<title>[^/]+)/s(?P<section>[^/]+)",
        "guideline": r"ussg/(?P<id>[^/]+)",
        "court_rule": r"/us/usc/t(?:18a/courtRules/(?P<crim>Crim)|28a/courtRules/(?P<form>Civil|App|Evid))"
                      r"/rule(?P<number>[^/]+)",
        "regulation": r"cfr/(?P<title>[^/]+)/(?P<regulation>[^/]+)",
        "habeas_rule": r"rules/(?P<form>225[45])/rule(?P<number>[^/]+)",
        "scotus_rule": r"rules/scotus/rule(?P<integer>[^/]+)",
        "appendix_statute": r"/us/usc/t[0-9]+a/pl/[0-9]+/[0-9]+/s[^/]+",
    }.items()
}


def _keyed_item(obj: contract.ExactObject) -> notice.LookedForItem:
    match = _KEY_PATTERNS[obj.type].fullmatch(obj.key or "")
    if match is None:
        raise ValueError("invalid reference key")
    if obj.type == "appendix_statute":
        return notice.LookedForItem(obj.type)
    fields = {name: value for name, value in match.groupdict().items() if value is not None}
    form = fields.pop("form", None) or fields.pop("crim", None) or obj.type
    return notice.LookedForItem(form, notice.REFERENCE_FORMS[form].format(**fields))


def _case_item(indexed_spelling: str | None) -> notice.LookedForItem:
    # The reporter vocabulary is the citation library's and open, so a cite outside the form shows by kind.
    if indexed_spelling is not None:
        try:
            return notice.LookedForItem("case_cite", indexed_spelling)
        except ValueError:
            pass
    return notice.LookedForItem("case_cite")


def looked_for_item(obj: contract.ExactObject, indexed_spelling: str | None) -> notice.LookedForItem | None:
    """Show a key's section-level form, a corrected cite, or a fixed kind; a party name shows nothing."""

    if obj.type in contract.PLAN_GUARD_TYPES:
        return None
    if obj.type == "case_cite":
        return _case_item(indexed_spelling)
    if obj.type in contract.KEYED_TYPES:
        return _keyed_item(obj)
    return notice.LookedForItem(obj.type)


def _count_kinds(items: Sequence[notice.LookedForItem]) -> tuple[notice.LookedForItem, ...]:
    """Keep each kind once at its first place, counting every reference of it."""

    ordered: list[notice.LookedForItem] = []
    positions: dict[str, int] = {}
    for item in items:
        if item.text is not None:
            ordered.append(item)
        elif item.form in positions:
            index = positions[item.form]
            ordered[index] = notice.LookedForItem(item.form, count=ordered[index].count + item.count)
        else:
            positions[item.form] = len(ordered)
            ordered.append(item)
    return tuple(ordered)


def looked_for_facts(
    references: Sequence[tuple[notice.LookedForItem, int | None, bool]], *, recognized: bool, scoped: bool,
) -> notice.LookedForFacts:
    """Assemble the facts from (item, search owner, not found) in message order; no owner means no search."""

    searched: dict[int, notice.LookedForItem] = {}
    missing: set[int] = set()
    unsearched = []
    for item, owner, not_found in references:
        if owner is None:
            unsearched.append(item)
            continue
        # A repeated reference shares its owner's leg and is one item.
        searched.setdefault(owner, item)
        if not_found:
            missing.add(owner)

    items = _count_kinds(tuple(searched.values()))
    misses = _count_kinds(tuple(item for owner, item in searched.items() if owner in missing))
    return notice.LookedForFacts(
        recognized=recognized,
        items=items[:notice.LOOKED_FOR_CAP],
        others=len(items) > notice.LOOKED_FOR_CAP,
        not_found=misses[:notice.LOOKED_FOR_CAP],
        not_found_others=len(misses) > notice.LOOKED_FOR_CAP,
        every_missed=bool(missing) and missing == searched.keys(),
        not_searched=_count_kinds(unsearched),
        scoped=scoped,
    )
