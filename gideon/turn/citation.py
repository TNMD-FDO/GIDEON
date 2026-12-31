"""Resolve streamed source tags and render citations from recorded hit facts."""

import re
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from copy import copy
from dataclasses import dataclass, field, replace
from datetime import date
from itertools import groupby, pairwise, repeat
from types import MappingProxyType
from typing import Final, Literal

from gideon.turn import partynames
from gideon.turn.events import insert_at_offsets
from gideon.turn.notice import MATTER_DOCUMENT, UNPINCITEABLE_LINE
from gideon.turn.scope import STATE_NAMES
from gideon.turn.tier import AuthorityTier

# Bump when rendered citation text, the section forms, or the choice of full and short forms changes.
CITATION_FORMAT: Final = 20

SECTION_LABELS: Final[Mapping[str, str]] = MappingProxyType({
    "syllabus": "(syllabus — not the opinion of the Court)",
    "headmatter": "(headmatter — not the opinion of the Court)",
    "majority": "",
    "plurality": "(plurality opinion)",
    "per_curiam": "(per curiam)",
    "concurrence": "(concurring opinion)",
    "dissent": "(dissenting opinion)",
    "concurrence_dissent": "(opinion concurring in part and dissenting in part)",
    "footnote": "",
    "appendix": "(appendix)",
    "order": "(order)",
    "unknown": "(section not identified)",
})
UPLOAD_SECTION_TYPES: Final = frozenset({"heading", "body", "table", "caption", "footnote", "unknown"})
LABELLED_SECTIONS: Final = frozenset({
    "concurrence", "dissent", "concurrence_dissent", "plurality", "syllabus", "headmatter",
})
NAMED_SECTIONS: Final[Mapping[str, str]] = MappingProxyType({
    "concurrence": "concurring",
    "dissent": "dissenting",
    "concurrence_dissent": "concurring in part and dissenting in part",
})
SECTION_FORMS: Final = (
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
# exempt: a closed list of the title words the dump writes where a separate opinion's
# author should be, read from the installed courts' values; a change moves CITATION_FORMAT.
_AUTHOR_TITLE_WORDS: Final = frozenset({"justice", "judge", "chief", "court", "the", "mr"})
STATUS_BADGES: Final[Mapping[str, str]] = MappingProxyType({
    "published": "",
    "unpublished": "[unpublished]",
    "unknown": "[publication status unknown]",
})
_TIER_BADGES: Final[Mapping[str, str]] = MappingProxyType({"persuasive": "[persuasive]"})
BADGE_KEYS: Final = frozenset(_TIER_BADGES) | frozenset(status for status, badge in STATUS_BADGES.items() if badge)
_RESERVED_TIERS: Final = frozenset({"authority"})
SIGNAL_WORDS: Final[Mapping[str, str]] = MappingProxyType({
    "overruled": "overruled",
    "abrogated": "abrogated",
    "superseded": "superseded",
    "reversed": "reversed",
    "vacated": "vacated",
    "disapproved": "disapproved",
})
QUALIFIER_WORDS: Final[Mapping[str, str]] = MappingProxyType({
    "in_part": "in part",
    "on_other_grounds": "on other grounds",
    "none": "",
})

# Compare reporter names without periods or spaces and render the stored cite whole.
_REPORTER_PREFERENCE: Final = (
    "us", "sct", "led2d", "led", "f4th", "f3d", "f2d", "f", "fsupp3d", "fsupp2d", "fsupp", "fapp'x",
)
_VENDOR_REPORTERS: Final = frozenset({"wl", "lexis", "bl"})
# The Supreme Court's citation form is empty; a citation by docket names the court with this.
_SCOTUS_DOCKET_COURT: Final = "U.S."
_MONTHS: Final = (
    "Jan.", "Feb.", "Mar.", "Apr.", "May", "June", "July", "Aug.", "Sept.", "Oct.", "Nov.", "Dec.",
)
_GOVERNMENT_PARTIES: Final = frozenset({"united states", "state", "commonwealth", "people"})

# The shapes the caption step reads in a recorded case name, in the order it reads them.
CAPTION_SHAPES: Final = (
    "revision label", "dangling v.", "in re adversary", "in re opening", "in re party",
    "designation", "designation, an unlisted word beside a listed one", "designation, no comma before it",
    "united states of america",
)
_LABEL: Final = re.compile(r"\s+Revisions:\s*\d{1,2}/\d{1,2}/\d{2}(?:\d{2})?\s*$")
_DANGLING: Final = re.compile(r"\s+v\.\s*$")
_IN_RE: Final = re.compile(r"in\s*re(?![^\W\d_])\s*:?\s*", re.IGNORECASE)
_LATER_IN_RE: Final = re.compile(r"(?<![^\W\d_])in\s+re(?![^\W\d_])", re.IGNORECASE)
_COMPOUND: Final = r"[A-Za-z]+(?:\s*[-/]\s*[A-Za-z]+)*"
# A designation stands alone before the next comma, the side's end, or a later ``v.``.
_SEGMENT: Final = re.compile(rf",\s*(?:and\s+)?({_COMPOUND})\.?(?:(?=\s*(?:,|$))|,?(?=\s+v\.\s))")
# A compound of two or more words may close a side with no comma before it.
_CLOSING: Final = re.compile(r"\s+([A-Za-z]+(?:\s*[-/]\s*[A-Za-z]+)+)\.?$")
_UNITED_STATES: Final = frozenset({"united states of america", "the united states of america"})

# The readings that explain the party shown in a source name.
PARTY_READINGS: Final = (
    "company named for a person",
    "proceeding", "ampersand", "alias", "mark or digit", "comma", "connective", "entity word",
    "place name", "lower-case word", "capitals", "contraction or possessive", "abbreviated last word",
    "long", "family name first", "descriptive first word", "particle after two names", "second name",
    "no given name", "one word", "surname alone", "reduced", "suffix dropped",
    "reduced, a title first", "reduced, the United States opposite", "first named, alias",
    "first named, inverted", "first named, comma", "first named, and", "first named, docket numbers",
    "first named, lost commas", "first named, ampersand",
    "reduced, the reporter's capitals",
    "first named, run together",
    "first named, the reporter's capitals",
)
# exempt: the closed readings that keep a possibly personal party whole.
_FAMILY_NAME_READINGS: Final = frozenset({"no given name", "entity word", "family name first", "second name", "long"})
# Roles that show a person beside the name. ``united`` opens a description and a company alike.
_PERSON_ROLES: Final = partynames.ROLE_WORDS - {"united"}
_COMPANY_PHRASES_BY_FIRST: Final = {
    first: tuple(phrases)
    for first, phrases in groupby(
        (tuple(phrase.split()) for phrase in sorted(partynames.COMPANY_PHRASES)),
        key=lambda words: words[0],
    )
}
_PARTICLE_WORDS: Final = frozenset(word for particle in partynames.PARTICLES for word in particle)
_SPLITTABLE: Final = frozenset({"alias", "mark or digit", "comma", "connective", "ampersand"})
_EDGE: Final = ".,;:()[]'\"’“”"
_INITIAL: Final = re.compile(r"(?:[A-Z]\.){1,3}")
_CONTRACTION: Final = re.compile(r"^[^\W\d_]{2,}['’][a-z]{1,3}\.?$")
_PLACES: Final = re.compile(
    r"(?<![^\W\d_])(?:"
    + "|".join(re.escape(name) for name in sorted(STATE_NAMES, key=len, reverse=True))
    + r")(?![^\W\d_])"
)
_ALIAS_SPLIT: Final = re.compile(
    r"(?:,\s*|\s+)(?:a/k/a|aka|d/b/a|dba|f/k/a|fka|n/k/a|nka|also known as|alias)(?=[\s,]|$)",
    re.IGNORECASE,
)
# Parenthesized docket numbers can close a party in a consolidated caption.
_DOCKETS: Final = re.compile(
    r"\(\s*(?:Nos?\.?\s*)?\d{2}-\d{2,5}(?:\s*[/,;&]\s*(?:\d{2}-)?\d{2,5})*\s*\)", re.IGNORECASE,
)
# A generational suffix can stand inside a run of names as a word of its own.
_SUFFIX_WORD: Final = re.compile(r"(?:Jr\.?|Sr\.?|II|III|IV),?", re.IGNORECASE)
_INVERTED: Final = re.compile(r"([^()]+?)\s*\(([^()]*)\)")
_SUFFIX_NEXT: Final = re.compile(r"\s*(?:Jr\.?|Sr\.?|II|III|IV)\s*(?:,|$)", re.IGNORECASE)
_AND_SPLIT: Final = re.compile(r"\s+(?:and|et)\s+", re.IGNORECASE)
_TAIL_SPLIT: Final = re.compile(r"[\s,]+")

# exempt: a rendered label's bound, in characters.
FOOTNOTE_LABEL_LIMIT: Final = 16
# exempt: a held candidate's bound, including its opening and closing characters.
TAG_LENGTH_LIMIT: Final = 32
# exempt: bounds the row's per-tag entries.
TAG_ENTRY_LIMIT: Final = 128

_TAG_OPENING: Final = "[SRC:"
# Check 4 in freeform.py reads the same bare marker pattern as the renderer.
BARE_MARKER: Final = re.compile(r"\[[0-9]+\]")
_TAG_NUMBER: Final = re.compile(r"[1-9][0-9]*")

RiskState = Literal["negative", "caution"]
CitationForm = Literal["full", "short"]
PinciteWord = Literal["found", "unavailable", "none"]
PinciteState = Literal["pinned", "ranged", "unpinciteable"]
PinciteCause = Literal["no_reporter", "no_anchor", "unbound", "uncovered"]
PinciteBasis = Literal["quotation", "passage", "span"]
type FamilyNames = tuple[str | None, str | None]


def read_family_names(value: object) -> FamilyNames | None:
    """Validate the record's nullable pair of caption-side family names."""

    if value is None:
        return None
    if isinstance(value, list) and len(value) == 2:
        first, second = value
        if (first is not None or second is not None) and all(
            name is None or isinstance(name, str) and name.strip() for name in (first, second)
        ):
            return first, second
    raise ValueError("invalid caption family names")


@dataclass(frozen=True, slots=True)
class RiskSignal:
    """The recorded signal and attribution for a full citation's parenthetical.

    For an actor, the name, court form, and year belong to the decision that acted.
    """

    state: RiskState
    source: Literal["pattern", "list"]
    signal: str
    qualifier: str
    name: str | None = field(repr=False)
    court_form: str | None = field(repr=False)
    year: int | None = field(repr=False)
    actor: bool = False
    family_names: FamilyNames | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class CanonicalSpan:
    """A chunk's text and code-point offsets in its canonical document."""

    chunk_id: str
    doc_id: str
    char_start: int = field(repr=False)
    char_end: int = field(repr=False)
    text: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class PageRow:
    """A printed page label and its half-open canonical offsets."""

    label: str = field(repr=False)
    char_start: int = field(repr=False)
    char_end: int = field(repr=False)


@dataclass(frozen=True, slots=True)
class PageFacts:
    """The chunk's page rows in offset order and its document's pagination facts."""

    rows: tuple[PageRow, ...] = field(repr=False)
    scheme_count: int
    lowest_numeric_label: int | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class MentionPincite:
    """The page reading for one resolved tag in a sentence."""

    state: PinciteState
    cause: PinciteCause | None
    basis: PinciteBasis
    pages: str | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class CitationHit:
    """One final-set hit's ids, citation facts, and attribution."""

    number: int
    chunk_id: str
    doc_id: str
    case_name: str | None = field(repr=False)
    reporter_cites: tuple[str, ...] = field(repr=False)
    docket: str | None = field(repr=False)
    court_form: str | None = field(repr=False)
    decided_date: date | None = field(repr=False)
    section_type: str
    footnote_label: str | None = field(repr=False)
    authority_tier: AuthorityTier
    precedential: str
    section_author: str | None = field(default=None, repr=False)
    en_banc: bool | None = field(default=None, repr=False)
    risk: RiskSignal | None = None
    span: CanonicalSpan | None = field(default=None, repr=False)
    page_facts: PageFacts | None = field(default=None, repr=False)
    case_key: str | None = None
    parent_section_type: str | None = field(default=None, repr=False)
    parent_section_author: str | None = field(default=None, repr=False)
    section_form: str | None = field(default=None, repr=False)
    parent_section_form: str | None = field(default=None, repr=False)
    family_names: FamilyNames | None = field(default=None, repr=False)
    own_cites: tuple[str, ...] = field(default=(), repr=False)

    @property
    def case(self) -> str:
        """Return the case key, falling back to the document id."""

        return self.doc_id if self.case_key is None else self.case_key


def is_vendor_reporter(reporter_tokens: Sequence[str]) -> bool:
    """Recognize a vendor reporter from the tokens between volume and page."""

    return bool(reporter_tokens) and reporter_tokens[-1].rstrip(".").casefold() in _VENDOR_REPORTERS


def shown_cite(hit: CitationHit) -> str | None:
    """Select the reporter cite shown for a hit."""

    return select_reporter_cite(hit.reporter_cites)


def select_reporter_cite(reporter_cites: tuple[str, ...]) -> str | None:
    """Select a stored reporter cite by preference, with ties in record order."""

    by_reporter: dict[str, str] = {}
    fallback = None
    for cite in reporter_cites:
        tokens = cite.split()
        if not tokens:
            continue
        reporter_tokens = tokens[1:-1]
        if is_vendor_reporter(reporter_tokens):
            continue
        by_reporter.setdefault(_reporter_key(reporter_tokens), cite)
        if fallback is None:
            fallback = cite
    return next((by_reporter[reporter] for reporter in _REPORTER_PREFERENCE if reporter in by_reporter), fallback)


def _reporter_key(reporter_tokens: Sequence[str]) -> str:
    return "".join(reporter_tokens).replace(".", "").replace("’", "'").casefold()


def reporter_rank(reporter_cites: tuple[str, ...]) -> int:
    """Rank the shown reporter, with record-order fallbacks next and no cite last."""

    cite = select_reporter_cite(reporter_cites)
    if cite is None:
        return len(_REPORTER_PREFERENCE) + 1
    reporter = _reporter_key(cite.split()[1:-1])
    try:
        return _REPORTER_PREFERENCE.index(reporter)
    except ValueError:
        return len(_REPORTER_PREFERENCE)


def _folded_side(side: str) -> str:
    return " ".join(side.casefold().removeprefix("the ").split())


def _government(side: str) -> bool:
    """Recognize one side of a caption as a government party."""

    party = _folded_side(side)
    return party in STATE_NAMES or party.partition(" of ")[0] in _GOVERNMENT_PARTIES


def _split_party(name: str) -> tuple[str, bool]:
    """Pick the short-form party and report whether the United States was dropped."""

    first, versus, second = name.partition(" v. ")
    if versus and _government(first):
        return second, _folded_side(first).startswith("united states") and second.strip() != first.strip()
    return first, False


def short_name(name: str) -> str:
    """Pick the whole named party for the nested-case check and treatment panel."""

    party, _ = _split_party(name)
    return party


def read_party(party: str, united_states: bool, family_name: str | None = None) -> tuple[str, str]:
    """Return the party as shown in a source name and the reason for that reading."""

    shown, why = _read_party(party, united_states, stripped=False)
    if not family_name or _government(party):
        return shown, why
    if why in _FAMILY_NAME_READINGS:
        found = _reporter_name(party, family_name, why)
        if found is not None:
            return found, "reduced, the reporter's capitals"
    elif why in {"comma", "first named, run together"}:
        split = _first_named(party, False)
        if split is not None and split[1] == "comma":
            head = split[0]
            guard, _ = _guard(head, united_states)
            if guard in _FAMILY_NAME_READINGS:
                found = _reporter_name(head, family_name, guard)
                if found is not None:
                    return found, "first named, the reporter's capitals"
    return shown, why


def _reporter_name(text: str, family_name: str, why: str) -> str | None:
    """Find the reporter's family name in the recorded words of a party or its first segment."""

    words = partynames.SUFFIX.sub("", text).split()
    folds = [_fold(word) for word in words]
    wanted = [_fold(word) for word in family_name.split()]
    if wanted and all(wanted):
        for start in range(len(words) - len(wanted) + 1):
            end = start + len(wanted)
            if folds[start:end] == wanted:
                # A name written family name first stays whole, and so does one behind a listed
                # particle, which the reporters' capitals sometimes leave out of the family name.
                if start == 0 or _particle(words[:start + 1]) > 1 or not _reads_person(words, start, end, why):
                    return None
                return " ".join(words[start:end])
    return None


def _reads_person(words: list[str], start: int, end: int, why: str) -> bool:
    """Say whether the words around the capitals are a person's, since reporters capitalize companies too."""

    folds = [_fold(word) for word in words]
    if _spaced_designator(words) or any(word.replace(".", "") in partynames.DESIGNATORS for word in folds):
        return False
    if start > 1 and (folds[start - 1] in partynames.FAMILY_BEFORE or folds[start - 1] in folds[:start - 1]):
        # A person of two family names is cited by both, whichever the reporter capitalizes, and a
        # name carried twice before the capitals is one such family name.
        return False
    if why != "entity word":
        return True
    offices = [_title(word) or fold in _PERSON_ROLES for word, fold in zip(words, folds, strict=True)]
    return (
        end - start == 1
        and any(_given(fold) or office for fold, office in zip(folds[:start], offices, strict=False))
        and not any(
            fold in partynames.ENTITY_WORDS and not offices[index]
            for index, fold in enumerate(folds) if not start <= index < end
        )
    )


def _read_party(party: str, united_states: bool, *, stripped: bool) -> tuple[str, str]:
    kept, evidence = _guard(party, united_states)
    if kept is None:
        return _reduce(party, evidence)
    docket = _DOCKETS.search(party) if not stripped else None
    if docket is not None and kept in {"ampersand", "alias", "mark or digit"}:
        # The first docket number closes the first-named party, which is read by itself.
        first = party[:docket.start()].strip(" ,")
        if first:
            shown, why = _read_party(first, united_states, stripped=True)
            if why.startswith(("reduced", "first named", "suffix dropped")) or why in {"one word", "surname alone"}:
                return shown, "first named, docket numbers"
    if kept in _SPLITTABLE and (found := _first_named(party, kept == "ampersand")) is not None:
        head, kind, after = found
        head_kept, _ = _guard(head, united_states)
        if head_kept is None:
            result, why = _reduce(head, "reduced")
            if kept == "ampersand":
                if why in {"reduced", "suffix dropped"} or len(head.split()) == 1:
                    return result, "first named, ampersand"
            elif kind != "and" or why in {"reduced", "suffix dropped"}:
                return result, f"first named, {kind}"
        elif head_kept in {"long", "second name"}:
            person = _leading_person(head, after if kind == "comma" else None, united_states)
            if person is not None:
                return _reduce(person, "reduced")[0], "first named, lost commas"
            if kept == "comma" and kind == "comma" and not stripped:
                person = _first_person(head, united_states)
                if person is not None:
                    return _reduce(person, "reduced")[0], "first named, run together"
    if kept in {"long", "second name"}:
        person = _leading_person(partynames.SUFFIX.sub("", party), None, united_states)
        if person is not None:
            return _reduce(person, "reduced")[0], "first named, lost commas"
    return party, kept


def caption_step(name: str) -> tuple[str, tuple[str, ...]]:
    """Return the caption for party reading and the shapes recognized in the name.

    Adversary proceedings and names with no recognized shape keep their recorded text.
    """

    caption, shapes = _rewritten(name)
    if not shapes or shapes == ("in re adversary",):
        return name, shapes
    return caption, shapes


def _rewritten(name: str) -> tuple[str, tuple[str, ...]]:
    shapes: list[str] = []
    caption = name.strip()
    for pattern, shape in ((_LABEL, "revision label"), (_DANGLING, "dangling v.")):
        cut = pattern.sub("", caption)
        if cut and cut != caption:
            caption = cut
            shapes.append(shape)
    opening = _IN_RE.match(caption)
    if opening is not None and caption[opening.end():].strip():
        rest = caption[opening.end():].strip()
        if " v. " in rest or rest.startswith("v. "):
            # An adversary proceeding keeps its caption even when the first party is absent.
            return name, ("in re adversary",)
        if opening.group(0) != "In re ":
            shapes.append("in re opening")
        side = _read_side(rest, shapes)
        shown = read_party(side, False)[0]
        if shown != side:
            shapes.append("in re party")
        return f"In re {shown}", tuple(shapes)
    head, versus, tail = caption.partition(" v. ")
    if versus and _LATER_IN_RE.search(caption):
        # Reporter text can precede the same kind of adversary proceeding.
        return name, ("in re adversary",)
    if versus and head.strip() and tail.strip():
        return f"{_read_side(head, shapes)} v. {_read_side(tail, shapes)}", tuple(shapes)
    return _read_side(caption, shapes), tuple(shapes)


def _read_side(side: str, shapes: list[str]) -> str:
    side = _drop_designations(side, shapes)
    if " ".join(side.casefold().rstrip(".").split()) in _UNITED_STATES:
        shapes.append("united states of america")
        return "United States"
    return side


def _drop_designations(side: str, shapes: list[str]) -> str:
    found_shapes: list[str] = []

    def cut(found: re.Match[str]) -> str:
        if not _designation(found.group(1)):
            return found.group(0)
        found_shapes.append("designation" if _all_listed(found.group(1)) else "designation, an unlisted word beside a listed one")
        return ""

    kept = side.strip()
    while True:
        # A cut can leave another designation at the end of the side.
        before = len(found_shapes)
        passed = _SEGMENT.sub(cut, kept).strip().rstrip(",").strip()
        closing = _CLOSING.search(passed)
        # Without a comma, require listed words or prefixes throughout the compound.
        if (
            closing is not None and _designation(closing.group(1)) and _all_listed(closing.group(1))
            and passed[:closing.start()].strip(" ,")
        ):
            passed = passed[:closing.start()].strip().rstrip(",").strip()
            found_shapes.append("designation, no comma before it")
        if len(found_shapes) == before:
            break
        kept = passed
    if not found_shapes or not kept:
        return side.strip()
    shapes.append("designation")
    shapes.extend(shape for shape in dict.fromkeys(found_shapes) if shape != "designation")
    return kept


def _designation(compound: str) -> bool:
    """Recognize a listed word alone or in a hyphen or slash compound."""

    return any(word in partynames.PARTY_DESIGNATIONS for word in _words(compound))


def _all_listed(compound: str) -> bool:
    return all(
        word in partynames.PARTY_DESIGNATIONS or word in partynames.DESIGNATION_PREFIXES
        for word in _words(compound)
    )


def _words(compound: str) -> list[str]:
    return [word.strip().casefold() for word in re.split(r"[-/]", compound)]


def source_party(case_name: str, family_names: FamilyNames | None = None) -> str:
    """Return the short-form party in the form used by a source name."""

    caption, _ = caption_step(case_name)
    selected, united_states = _split_party(caption)
    party = selected.strip()
    family_name = None
    if family_names is not None:
        head, versus, tail = caption.partition(" v. ")
        if versus and head.strip() and tail.strip():
            family_name = family_names[1 if _government(head) else 0]
    return read_party(party, united_states, family_name)[0] if party else ""


def _read_caption(name: str, family_names: FamilyNames | None = None) -> tuple[str, str]:
    """Return the shown full caption and the party named in short form."""

    name, _ = caption_step(name)
    head, versus, tail = name.partition(" v. ")
    first, second = head.strip(), tail.strip()
    if not versus or not first or not second:
        return name, short_name(name)

    # The side the short form names keeps the United States evidence; the other side is read with none.
    party = source_party(name, family_names)
    if _government(head):
        return f"{first} v. {second if _government(tail) else party}", party
    other = second if _government(tail) else read_party(second, False, family_names[1] if family_names else None)[0]
    return f"{party} v. {other}", party


def _fold(word: str) -> str:
    return word.casefold().strip(_EDGE)


def _holds_company_phrase(party: str) -> bool:
    """Say whether the party holds a listed company phrase as whole consecutive words."""

    folds = tuple(fold for fold in map(_fold, party.split()) if fold)
    return any(
        folds[index:index + len(phrase)] == phrase
        for index, fold in enumerate(folds)
        for phrase in _COMPANY_PHRASES_BY_FIRST.get(fold, ())
    )


def _title(word: str) -> bool:
    fold = _fold(word)
    if fold in partynames.TITLES:
        return True
    return fold in partynames.RANKS_AND_OFFICES or (fold in partynames.DOTTED_TITLES and word.endswith("."))


def _given(fold: str) -> bool:
    return fold in partynames.GIVEN_NAMES


def _starts(word: str) -> bool:
    """Say whether a given name, initial, or title can open a person's name."""

    return _given(_fold(word)) or bool(_INITIAL.fullmatch(word)) or _title(word)


def _spaced_designator(words: list[str]) -> bool:
    """Say whether a run of single letters among the words spells a designator."""

    run = ""
    for word in words:
        letter = word.strip(".,")
        if len(letter) == 1 and letter.isalpha():
            run += letter.casefold()
            # A designator may end a longer run of letters (``M. D., P. C.``).
            if any(run[start:] in partynames.DESIGNATORS for start in range(len(run) - 1)):
                return True
        else:
            run = ""
    return False


def _first_named(party: str, ampersand: bool) -> tuple[str, str, list[str]] | None:
    """Return the first-named party's text, the split's kind, and the words after it, or None."""

    if ("&" in party and not ampersand) or any(mark.isdigit() for mark in party):
        return None
    found = _ALIAS_SPLIT.search(party)
    if found is not None:
        head, tail, kind = party[:found.start()], party[found.end():], "alias"
    elif (inverted := _INVERTED.fullmatch(party)) is not None:
        head, tail, kind = inverted.group(1), inverted.group(2), "inverted"
    else:
        comma = next(
            (mark for mark in re.finditer(",", party) if not _SUFFIX_NEXT.match(party, mark.end())), None,
        )
        if comma is not None:
            head, tail, kind = party[:comma.start()], party[comma.end():], "comma"
        elif (joined := _AND_SPLIT.search(party)) is not None:
            head, tail, kind = party[:joined.start()], party[joined.end():], "and"
        else:
            return None
    head = head.strip().rstrip(",").strip()
    # A comma separates words even where no space follows it (``D.D.S.,P.L.L.C.``).
    after = [word for word in _TAIL_SPLIT.split(tail) if word]
    if not head or _spaced_designator(after) or any(
        _fold(word).replace(".", "") in partynames.DESIGNATORS for word in after
    ):
        return None
    if kind == "and" and any(_fold(word) in partynames.ENTITY_WORDS for word in after):
        return None
    first = after[0] if after else ""
    fold = _fold(first)
    single = len(partynames.SUFFIX.sub("", head).split()) == 1
    if "&" in party:
        # A comma must separate the first name from the ampersand list. One word
        # needs a role word after it. Several words can also precede a description or another name.
        if kind != "comma" or "&" in head:
            return None
        if single and fold not in partynames.ROLE_WORDS:
            return None
        if not single and not (
            first[:1].islower() or fold in partynames.ROLE_WORDS or _starts(first)
        ):
            return None
    elif kind == "comma" and single and not (first[:1].islower() or fold in partynames.ROLE_WORDS or _given(fold)):
        return None
    return head, kind, after


def _after_title(party: str, words: list[str], united_states: bool) -> bool:
    """Say whether the words after a title are one person's name."""

    rest = words[1:]
    if len(rest) > partynames.HEAD_LIMIT or any(
        _title(word) or _fold(word) in partynames.ROLE_WORDS for word in rest
    ):
        return False
    if len(rest) == 1:
        return not _given(_fold(rest[0]))
    kept, _ = _guard(party.split(None, 1)[1], united_states)
    return kept is None or (kept == "no given name" and len(rest) == 2)


def _guard(party: str, united_states: bool) -> tuple[str | None, str]:
    """Return the guard that keeps the party whole or the evidence for reducing it."""

    if _holds_company_phrase(party):
        return "company named for a person", ""
    folded = party.casefold()
    if folded.startswith(partynames.PROCEEDINGS):
        return "proceeding", ""
    if "&" in party:
        return "ampersand", ""
    padded = f" {folded} "
    if any(f" {alias} " in padded or f" {alias}, " in padded for alias in partynames.ALIASES):
        return "alias", ""
    if any(mark in partynames.MARKS for mark in party) or any(mark.isdigit() for mark in party):
        return "mark or digit", ""
    bare = partynames.SUFFIX.sub("", party)
    if "," in bare:
        return "comma", ""
    words = bare.split()
    folds = [_fold(word) for word in words]
    if any(word in partynames.CONNECTIVES for word in folds):
        return "connective", ""
    if any(word in partynames.ENTITY_WORDS for word in folds):
        return "entity word", ""
    if _PLACES.search(folded):
        return "place name", ""
    if any(word[:1].islower() and word.casefold() not in _PARTICLE_WORDS for word in words):
        return "lower-case word", ""
    if len(words) > 1 and any(
        len(word.strip(_EDGE)) > 1 and word.strip(_EDGE).isupper() and "." not in word.strip(_EDGE) for word in words
    ):
        return "capitals", ""
    if any(_CONTRACTION.match(word) for word in words):
        return "contraction or possessive", ""
    if len(words) > 1 and (words[-1].endswith(".") or len(words[-1].strip(_EDGE)) < 2):
        return "abbreviated last word", ""
    if len(words) > 1 and _title(words[0]) and _after_title(party, words, united_states):
        return None, "reduced, a title first"
    take = _particle(words)
    head = words[:-take]
    if len(head) > partynames.HEAD_LIMIT:
        return "long", ""
    if len(words) > 1 and (
        folds[0] in partynames.FAMILY_FIRST or any(word in partynames.FAMILY_BEFORE for word in folds[:-1])
    ):
        return "family name first", ""
    if len(words) > 1 and folds[0] in partynames.DESCRIPTIVE_FIRST:
        return "descriptive first word", ""
    if take > 1 and head:
        if folds[-1] in partynames.FAMILY_AFTER_MIDDLE:
            head = words[:-1]
        elif sum(1 for word in head if len(word.strip(_EDGE)) > 1) > 1:
            return "particle after two names", ""
    if not head:
        return None, "reduced"
    named = [
        _given(fold) or bool(_INITIAL.fullmatch(word))
        for word, fold in zip(head, folds, strict=False)
    ]
    if len(head) > 2 and folds[0] in _PARTICLE_WORDS and named[1]:
        named[0] = True
    if len(head) == partynames.HEAD_LIMIT and not named[1]:
        return "second name", ""
    if len(head) == partynames.HEAD_LIMIT and all(_given(fold) for fold in folds[:len(head)]):
        # Three given names before the last word may be two people since a given name can be a surname.
        return "second name", ""
    if named[0] or bare != party or (
        len(head) < partynames.HEAD_LIMIT and any(_INITIAL.fullmatch(word) for word in head)
    ):
        return None, "reduced"
    if folds[0] in partynames.TITLES:
        return None, "reduced, a title first"
    if united_states and folds[0] not in partynames.ORGANIZATION_FIRST:
        return None, "reduced, the United States opposite"
    return "no given name", ""


def _leading_person(head: str, tail: list[str] | None, united_states: bool) -> str | None:
    """Return the first person of a run of names written without commas, or None.

    A title, given names or initials, and a surname with its particle can make one name.
    The next word must open another name. A four-word run needs additional evidence,
    such as a recurring surname, a marked initial or title, or a further person after the comma.
    """

    words = head.split()
    count = len(words)
    titled = 1 if _title(words[0]) else 0
    run = 0
    while titled + run < count and run <= partynames.HEAD_LIMIT - 1 and (
        _given(_fold(words[titled + run])) or _INITIAL.fullmatch(words[titled + run])
    ):
        run += 1
    if count == 4 and run and not titled and _fold(words[1]) == _fold(words[3]) and _starts(words[2]):
        # A repeated surname in the second and fourth positions identifies two people.
        person = " ".join(words[:2])
        return person if _guard(person, united_states)[0] is None else None
    if count < 4 or run > partynames.HEAD_LIMIT - 1 or not (titled or run):
        return None
    end = titled + run + 1
    for particle in partynames.PARTICLES:
        size = len(particle)
        if tuple(word.casefold() for word in words[end - 1:end - 1 + size]) == particle:
            end += size
            break
    start = end + 1 if end < count and _SUFFIX_WORD.fullmatch(words[end]) else end
    if start > count - 2:
        return None
    opener = words[start]
    # A lone initial opens a second person only after a first person written with an initial.
    initial = _INITIAL.fullmatch(opener)
    plain = bool(initial) and len(opener) == 2 and not _INITIAL.fullmatch(words[titled])
    # After an initial and a given name, the next word may be the second person's given name.
    doubtful = bool(initial) and run == 2 and not _INITIAL.fullmatch(words[titled + 1])
    marked = (bool(initial) and not plain and not doubtful) or _title(opener)
    if not (marked or _given(_fold(opener))) or (not run and _INITIAL.fullmatch(opener)):
        return None
    later = {_fold(word) for word in words[start + 1:]}
    if not marked and _fold(opener) in later:
        return None
    further = tail is not None and bool(tail) and (
        _starts(tail[0]) or (len(tail) > 1 and bool(_SUFFIX_WORD.fullmatch(tail[0])) and _starts(tail[1]))
    )
    if not (_fold(words[end - 1]) in later or marked or count > partynames.HEAD_LIMIT + 1 or further):
        return None
    person = " ".join(words[:end])
    return person if _guard(person, united_states)[0] is None else None


def _first_person(head: str, united_states: bool) -> str | None:
    """Read one person before the start of another in a run-together segment."""

    words = head.split()
    # exempt: one or two opening words, a family name, an opener and a following word.
    for size in (1, 2):
        if len(words) < size + 3:
            break
        opening = words[:size]
        named = [_given(_fold(word)) or bool(_INITIAL.fullmatch(word)) for word in opening]
        if not (all(named) or (_title(opening[0]) and all(named[1:]))):
            continue
        family, opener = words[size], words[size + 1]
        fold = _fold(family)
        if (
            _INITIAL.fullmatch(family) or _title(family) or fold in _PARTICLE_WORDS
            or _SUFFIX_WORD.fullmatch(family) or _given(fold)
        ):
            continue
        if not _starts(opener):
            continue
        person = " ".join(words[:size + 1])
        return person if _guard(person, united_states)[0] is None else None
    return None


def _particle(words: list[str]) -> int:
    """Count the words in the surname including any preceding particle."""

    for particle in partynames.PARTICLES:
        size = len(particle)
        if len(words) > size and tuple(word.casefold() for word in words[-size - 1:-1]) == particle:
            return size + 1
    return 1


def _reduce(party: str, evidence: str) -> tuple[str, str]:
    bare = partynames.SUFFIX.sub("", party)
    words = bare.split()
    if len(words) < 2:
        return (bare, "suffix dropped") if bare != party else (party, "one word")
    take = _particle(words)
    if take > 1 and len(words) > take and _fold(words[-1]) in partynames.FAMILY_AFTER_MIDDLE:
        take = 1
    if take == 1 and len(words) > 2 and _fold(words[-1]) in partynames.SURNAME_TAILS:
        take = 2
    result = " ".join(words[-take:])
    if result == party:
        return party, "surname alone"
    return result, evidence


def render_risk(risk: RiskSignal) -> str:
    """Render a treatment parenthetical, omitting absent source facts."""

    if risk.state == "caution" and risk.source == "list":
        raise ValueError("a list risk signal cannot be caution")
    if risk.actor and risk.state == "caution":
        raise ValueError("a caution risk signal cannot name an actor")
    if risk.actor and risk.source == "list":
        raise ValueError("a list risk signal cannot name an actor")
    signal = SIGNAL_WORDS.get(risk.signal)
    qualifier = QUALIFIER_WORDS.get(risk.qualifier)
    if signal is None or qualifier is None:
        raise ValueError("unsupported risk signal or qualifier")

    name = _read_caption(risk.name, risk.family_names)[1] if risk.name else ""
    year = str(risk.year) if risk.year is not None else ""
    court = risk.court_form if risk.source == "pattern" else None
    court_year = " ".join(part for part in (court, year) if part)
    source = ", ".join(part for part in (name, court_year) if part)
    if risk.state == "caution":
        return f"(negative cite: {source} — check)" if source else "(negative cite — check)"
    label = " ".join(part for part in (signal, qualifier) if part)
    if source:
        connector = "by" if risk.source == "list" or risk.actor else "— see"
        label = f"{label} {connector} {source}"
    return f"({label})"


def _bounded_footnote_label(label: str | None) -> str | None:
    if label and label.startswith("[") and label.endswith("]"):
        label = label[1:-1]
    if not label or "[" in label or "]" in label:
        return None
    return label if len(label) <= FOOTNOTE_LABEL_LIMIT else None


def _is_cased(name: str) -> bool:
    """Check for a leading capital, a lowercase letter, and no adjacent capitals."""
    return (
        bool(name)
        and name[0].isupper()
        and any(character.islower() for character in name)
        and not any(left.isupper() and right.isupper() for left, right in pairwise(name))
    )


def single_name(value: str | None) -> str | None:
    """Return a cased author name with letters and internal name punctuation."""

    if value is None or not _is_cased(value) or value.casefold() in _AUTHOR_TITLE_WORDS:
        return None
    if all(part.isalpha() for part in re.split(r"['’-]", value)):
        return value
    return None


def shown_section_attribution(hit: CitationHit) -> tuple[str | None, str | None]:
    """Return the footnote label and section author shown in the citation."""

    if hit.section_type == "footnote":
        return _bounded_footnote_label(hit.footnote_label), None
    return None, single_name(hit.section_author) if hit.section_type in NAMED_SECTIONS else None


def writing_attribution(hit: CitationHit) -> tuple[str, str | None]:
    """Return the writing's section type and shown author, including for a footnote."""

    if (
        hit.section_type == "footnote" and hit.parent_section_type is not None
        and hit.parent_section_type in LABELLED_SECTIONS
    ):
        hit = replace(hit, section_type=hit.parent_section_type, section_author=hit.parent_section_author)
    return hit.section_type, shown_section_attribution(hit)[1]


def writing_form(hit: CitationHit) -> str | None:
    """Return the form shown in the writing's label, including for a footnote."""

    if hit.section_type == "footnote":
        return hit.parent_section_form if hit.parent_section_type in NAMED_SECTIONS else None
    return hit.section_form if hit.section_type in NAMED_SECTIONS else None


def _writing_section_label(section_type: str, author: str | None, form: str | None) -> str:
    label = SECTION_LABELS.get(section_type)
    if label is None:
        raise ValueError("unsupported citation section type")
    if author:
        return f"({author}, J., {form or NAMED_SECTIONS[section_type]})"
    if form is not None:
        return f"({form} opinion)" if form in ("concurring", "dissenting") else f"(opinion {form})"
    return label


def writing_label(hit: CitationHit) -> str | None:
    """Return the citation's writing label for a labelled writing."""

    section_type, author = writing_attribution(hit)
    return _writing_section_label(section_type, author, writing_form(hit)) if section_type in LABELLED_SECTIONS else None


def _section_label(hit: CitationHit) -> str:
    if hit.section_type == "footnote":
        footnote, _ = shown_section_attribution(hit)
        mark = f"[fn {footnote}]" if footnote else "[fn]"
        label = writing_label(hit)
        return f"{label} {mark}" if label else mark
    return _writing_section_label(*writing_attribution(hit), writing_form(hit))


def matter_name(name: str) -> str:
    """Keep a file name distinct from citation markers, badges, and heading separators."""

    return " ".join(name.translate(str.maketrans("[]|", "()/")).split())


def _badges(hit: CitationHit) -> dict[str, str]:
    if hit.authority_tier == "matter":
        return {}
    status_badge = STATUS_BADGES.get(hit.precedential)
    if status_badge is None:
        raise ValueError("unsupported citation publication status")
    badges: dict[str, str] = {}
    if tier_badge := _TIER_BADGES.get(hit.authority_tier):
        badges[hit.authority_tier] = tier_badge
    if status_badge:
        badges[hit.precedential] = status_badge
    return badges


def _writes_unpinciteable_line(cite: str | None, short: bool, pincite: MentionPincite | None) -> bool:
    return not short and cite is not None and pincite is not None and pincite.state == "unpinciteable"


def _pincite_word(cite: str | None, pincite: MentionPincite | None) -> PinciteWord:
    # The same condition that writes a page into the rendered string, so a page is sent exactly when one is shown.
    if cite is None or pincite is None:
        return "none"
    if pincite.state == "unpinciteable":
        return "unavailable"
    return "found" if pincite.pages else "none"


@dataclass(frozen=True, slots=True)
class CitationParts:
    """A citation's rendered parts in display order."""

    lead: str = field(repr=False)
    line: str | None = field(repr=False)
    risk: str | None = field(repr=False)
    section: str = field(repr=False)
    badges: Mapping[str, str] = field(repr=False)
    marker: str = field(repr=False)

    @property
    def whole(self) -> str:
        """Return the full display string with all rendered parts."""

        parts = (self.lead, self.line, self.risk, self.section, *self.badges.values(), self.marker)
        return " ".join(part for part in parts if part)

    @property
    def bare(self) -> str:
        """Return the lead and section label."""

        return " ".join(part for part in (self.lead, self.section) if part)

    @property
    def badge_keys(self) -> tuple[str, ...]:
        """Return the badge keys in display order."""

        return tuple(self.badges)


def build_citation_parts(
    hit: CitationHit, *, short: bool = False, pincite: MentionPincite | None = None,
) -> CitationParts:
    """Build the rendered parts for one hit and its optional mention pincite."""

    if hit.authority_tier in _RESERVED_TIERS:
        raise ValueError("reserved citation authority tier")
    if hit.authority_tier == "matter":
        if hit.section_type not in UPLOAD_SECTION_TYPES:
            raise ValueError("unsupported citation section type")
        return CitationParts(
            lead=hit.case_name or MATTER_DOCUMENT,
            line=None,
            risk=None,
            section="[matter]",
            badges=MappingProxyType({}),
            marker=f"[{hit.number}]",
        )
    badges = _badges(hit)

    name = hit.case_name
    if name:
        caption, party = _read_caption(name, hit.family_names)
        name = party if short else caption
    cite = shown_cite(hit)
    reference = cite
    court = hit.court_form
    if cite and pincite is not None and pincite.pages:
        pages = pincite.pages
        reference = f"{cite.rsplit(maxsplit=1)[0]} at {pages}" if short else f"{cite}, {pages}"
    if cite is None and hit.docket:
        reference = hit.docket if hit.docket.startswith(("No.", "Nos.")) else f"No. {hit.docket}"
        if court == "":
            court = _SCOTUS_DOCKET_COURT

    head = ", ".join(part for part in (name, reference) if part)
    lead = [head]
    if head and not short:
        decided = ""
        if day := hit.decided_date:
            decided = str(day.year) if cite else f"{_MONTHS[day.month - 1]} {day.day}, {day.year}"
        court_date = " ".join(part for part in (court, decided) if part)
        if court_date:
            lead.append(f"({court_date})")
        if hit.en_banc:
            lead.append("(en banc)")
    line = UNPINCITEABLE_LINE if _writes_unpinciteable_line(cite, short, pincite) else None
    risk = render_risk(hit.risk) if hit.risk is not None else None
    return CitationParts(
        lead=" ".join(lead),
        line=line,
        risk=None if short else risk,
        section=_section_label(hit),
        badges=MappingProxyType(badges),
        marker=f"[{hit.number}]",
    )


def render_citation(hit: CitationHit, *, short: bool = False, pincite: MentionPincite | None = None) -> str:
    """Render one hit, with the caller choosing short form for a case already cited.

    Supply a decision date only when exact. The Supreme Court's citation form is empty.
    A full docket citation in that form names the court as U.S.
    """

    return build_citation_parts(hit, short=short, pincite=pincite).whole


TagFailureReason = Literal["outside_final_set", "malformed"]


@dataclass(frozen=True, slots=True)
class TagEntry:
    """One counted candidate's position, tag number, resolution, and rendered risk."""

    ordinal: int
    number: int | None
    chunk_id: str | None = None
    reason: TagFailureReason | None = None
    risk: RiskState | None = None


@dataclass(frozen=True, slots=True)
class BareMarkerEntry:
    """One typed bare marker's position, bounded number, and final-set chunk id."""

    ordinal: int
    number: int | None
    chunk_id: str | None


@dataclass(frozen=True, slots=True)
class PinciteHitCounts:
    """One displayed hit's identity and counts by state or cause."""

    number: int
    chunk_id: str
    counts: Mapping[str, int]


SeparatorRunKind = Literal["punctuation", "word"]


@dataclass(frozen=True, slots=True)
class SeparatorRunCounts:
    """Counts of separator runs left in shown text."""

    punctuation: int = 0
    word: int = 0

    def __add__(self, other: "SeparatorRunCounts") -> "SeparatorRunCounts":
        return SeparatorRunCounts(self.punctuation + other.punctuation, self.word + other.word)


_SEPARATOR_AND: Final = re.compile("and", re.ASCII | re.IGNORECASE)


def classify_separator_run(text: str) -> SeparatorRunKind | None:
    """Classify kept text made up of commas, semicolons, whole words `and`, and whitespace."""

    kind: SeparatorRunKind | None = None
    for delimiter, chars in groupby(text, lambda char: char.isspace() or char in ",;"):
        if delimiter:
            if kind is None and any(char in ",;" for char in chars):
                kind = "punctuation"
        else:
            if not _SEPARATOR_AND.fullmatch("".join(chars)):
                return None
            kind = "word"
    return kind


@dataclass(frozen=True, slots=True)
class GateReport:
    """A content-free snapshot of tag resolution, bare markers, citations, and separator runs."""

    citation_format: int
    tags: int
    resolved: int
    outside_final_set: int
    malformed: int
    full: int
    short: int
    sections: Mapping[str, int]
    badges: Mapping[str, int]
    footnotes_unnumbered: int
    docket_form: int
    entries: tuple[TagEntry, ...]
    entries_truncated: bool
    risk: Mapping[str, int] = field(default_factory=lambda: MappingProxyType({}))
    pincites: Mapping[str, int] = field(default_factory=lambda: MappingProxyType({}))
    pincite_basis: Mapping[str, int] = field(default_factory=lambda: MappingProxyType({}))
    unpinciteable_lines: int = 0
    pincite_hits: tuple[PinciteHitCounts, ...] = ()
    bare_markers: int = 0
    bare_marker_entries: tuple[BareMarkerEntry, ...] = ()
    bare_marker_entries_truncated: bool = False
    bare_markers_removed: int = 0
    separator_runs: SeparatorRunCounts = SeparatorRunCounts()


@dataclass(frozen=True, slots=True)
class TextPiece:
    """One run of the model's text outside counted tags."""

    text: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class ResolvedTag:
    """One source tag with its resolved hit and adjacency."""

    text: str = field(repr=False)
    hit: CitationHit
    entry: TagEntry
    joins_previous: bool


@dataclass(frozen=True, slots=True)
class FailedTag:
    """One source tag with its counted failure."""

    text: str = field(repr=False)
    entry: TagEntry


type Piece = TextPiece | ResolvedTag | FailedTag


@dataclass(frozen=True, slots=True)
class TextRun:
    """Adjacent text pieces with bare marker spans relative to the joined text."""

    text: str = field(repr=False)
    markers: tuple[tuple[int, int], ...]


def read_text_runs(pieces: Iterable[Piece]) -> Iterator[TextRun | ResolvedTag | FailedTag]:
    """Read the sentence's text runs and pass its tags through in place."""

    for plain, run in groupby(pieces, lambda piece: isinstance(piece, TextPiece)):
        if plain:
            text = "".join(piece.text for piece in run)
            yield TextRun(text, tuple(match.span() for match in BARE_MARKER.finditer(text)))
        else:
            yield from (piece for piece in run if not isinstance(piece, TextPiece))


@dataclass(frozen=True, slots=True)
class MarkerCut:
    """A text run with its bare markers cut, and its kept text and cut lengths in typed order."""

    text: str = field(repr=False)
    removed: int
    segments: tuple[str | int, ...] = field(repr=False)


def remove_bare_markers(run: TextRun) -> MarkerCut:
    """Cut each marker and its preceding spaces and tabs from the run.

    A cut can join a bracket and digits into a new marker, as in ``[2 [7]]``, so the text is read
    again until it holds none; each pass shortens it, so the loop ends.
    """

    if not run.markers:
        return MarkerCut(run.text, 0, (run.text,) if run.text else ())
    text, markers, removed = run.text, run.markers, 0
    # The run's index of each code point still in the text.
    origin = list(range(len(text)))
    while markers:
        kept: list[str] = []
        kept_origin: list[int] = []
        cursor = 0
        for start, end in markers:
            while start > cursor and text[start - 1] in " \t":
                start -= 1
            kept.append(text[cursor:start])
            kept_origin.extend(origin[cursor:start])
            cursor = end
        kept.append(text[cursor:])
        kept_origin.extend(origin[cursor:])
        text, origin, removed = "".join(kept), kept_origin, removed + len(markers)
        markers = tuple(match.span() for match in BARE_MARKER.finditer(text))
    segments: list[str | int] = []
    start = expected = 0
    for index, source in enumerate(origin):
        if source != expected:
            if index > start:
                segments.append(text[start:index])
            segments.append(source - expected)
            start = index
        expected = source + 1
    if len(text) > start:
        segments.append(text[start:])
    if len(run.text) > expected:
        segments.append(len(run.text) - expected)
    return MarkerCut(text, removed, tuple(segments))


class TagReader:
    """Recognize and resolve source tags without changing the model's text."""

    def __init__(self, hits: Iterable[CitationHit]) -> None:
        self._hits = {hit.number: hit for hit in hits}
        # Refuse an unrenderable record before accepting any answer text.
        for hit in self._hits.values():
            render_citation(hit)
        self._held = ""
        self._after_tag = False
        self._ordinal = 0

    def feed(self, text: str) -> tuple[Piece, ...]:
        """Read complete pieces and retain a possible tag at the end of the delta."""

        pieces: list[Piece] = []
        plain: list[str] = []
        for char in text:
            if len(self._held) >= len(_TAG_OPENING):
                self._held += char
                if char == "]" or len(self._held) == TAG_LENGTH_LIMIT:
                    if plain:
                        pieces.append(TextPiece("".join(plain)))
                        plain.clear()
                    pieces.append(self._complete_candidate())
                continue

            if self._held:
                if _TAG_OPENING.startswith(self._held + char):
                    self._held += char
                    continue
                plain.append(self._held)
                self._after_tag = False
                self._held = ""
            if char == _TAG_OPENING[0]:
                self._held = char
            else:
                plain.append(char)
                if not char.isspace():
                    self._after_tag = False
        if plain:
            pieces.append(TextPiece("".join(plain)))
        return tuple(pieces)

    def finish(self) -> tuple[Piece, ...]:
        """Return any unfinished candidate as uncounted text."""

        held = self._held
        self._held = ""
        self._after_tag = False
        return (TextPiece(held),) if held else ()

    def look_ahead(self, text: str) -> tuple[Piece, ...]:
        """Read complete pieces ahead without advancing the reader."""

        return copy(self).feed(text)

    def _complete_candidate(self) -> ResolvedTag | FailedTag:
        candidate = self._held
        self._held = ""
        digits = candidate[len(_TAG_OPENING):-1]
        number = int(digits) if candidate.endswith("]") and _TAG_NUMBER.fullmatch(digits) else None
        hit = self._hits.get(number) if number is not None else None
        self._ordinal += 1
        joins_previous = self._after_tag
        self._after_tag = hit is not None
        if hit is not None:
            return ResolvedTag(candidate, hit, TagEntry(self._ordinal, number, hit.chunk_id), joins_previous)
        reason: TagFailureReason = "malformed" if number is None else "outside_final_set"
        return FailedTag(candidate, TagEntry(self._ordinal, number, reason=reason))


@dataclass(frozen=True, slots=True)
class CitationUse:
    """One rendered hit, its selected form, and the mention's pincite."""

    hit: CitationHit
    short: bool
    pincite: MentionPincite | None

    @property
    def risk_state(self) -> RiskState | None:
        """Return the risk state displayed by this mention."""

        return None if self.short or self.hit.risk is None else self.hit.risk.state


class TagTally:
    """Count original tags and bare markers and keep their bounded entries."""

    def __init__(self, chunk_ids: Mapping[int, str] | None = None) -> None:
        self._chunk_ids = {} if chunk_ids is None else dict(chunk_ids)
        self.tags = 0
        self.resolved = 0
        self.outside_final_set = 0
        self.malformed = 0
        self.entries: list[TagEntry] = []
        self.bare_markers = 0
        self.bare_marker_entries: list[BareMarkerEntry] = []

    def add(self, pieces: Iterable[Piece], *, shown: Iterable[CitationUse] = ()) -> None:
        """Count a sentence's pieces, pairing its resolved tags in order with the uses it displayed."""

        uses = iter(shown)
        for piece in read_text_runs(pieces):
            if isinstance(piece, TextRun):
                self._add_bare_markers(piece)
                continue
            self.tags += 1
            entry = piece.entry
            if isinstance(piece, ResolvedTag):
                self.resolved += 1
                if (use := next(uses, None)) is not None and (risk := use.risk_state) is not None:
                    entry = replace(entry, risk=risk)
            elif entry.reason == "outside_final_set":
                self.outside_final_set += 1
            else:
                self.malformed += 1
            if len(self.entries) < TAG_ENTRY_LIMIT:
                self.entries.append(entry)

    def _add_bare_markers(self, run: TextRun) -> None:
        first_ordinal = self.bare_markers + 1
        self.bare_markers += len(run.markers)
        for ordinal, (start, end) in enumerate(run.markers, first_ordinal):
            if len(self.bare_marker_entries) >= TAG_ENTRY_LIMIT:
                break
            number = None
            chunk_id = None
            if end - start <= TAG_LENGTH_LIMIT:
                digits = run.text[start + 1:end - 1]
                number = int(digits)
                if _TAG_NUMBER.fullmatch(digits):
                    chunk_id = self._chunk_ids.get(number)
            self.bare_marker_entries.append(BareMarkerEntry(ordinal, number, chunk_id))


@dataclass(frozen=True, slots=True)
class PlacedCitation:
    """A rendered citation and its insertion point in the sentence's clean text."""

    offset: int
    before: str = field(repr=False)
    text: str = field(repr=False)
    passage: int
    form: CitationForm
    bare_text: str = field(repr=False)
    unpinciteable_line: str | None = field(repr=False)
    pages: str | None = field(repr=False)
    pincite: PinciteWord
    full_bare_text: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class RenderedSentence:
    """A sentence's clean text, citations, typed-to-clean offsets, and marker and separator counts."""

    text: str = field(repr=False)
    citations: tuple[CitationUse, ...] = ()
    placed: tuple[PlacedCitation, ...] = ()
    offsets: tuple[int, ...] = field(default=(), repr=False)
    bare_markers_removed: int = 0
    separator_runs: SeparatorRunCounts = SeparatorRunCounts()

    def inline(self) -> str:
        """Return the sentence with its citations inserted in display order."""

        return insert_at_offsets(self.text, ((item.offset, item.before + item.text) for item in self.placed))


class _CleanText:
    """Lay typed text into a sentence's clean text, mapping each typed code point to a clean offset.

    Trailing whitespace and cut code points wait for what follows: text commits the whitespace
    before itself, a citation takes it as its leading space, and the sentence's end keeps it. A cut
    code point maps to the clean offset where it was cut.
    """

    def __init__(self) -> None:
        self._parts: list[str] = []
        self._offsets: list[int] = []
        self.offset = 0
        self._pending: list[str | int] = []

    def text(self, text: str) -> bool:
        """Lay out typed text and return whether it held more than whitespace."""

        body = text.rstrip()
        if body:
            self._flush()
            self._parts.append(body)
            self._offsets.extend(range(self.offset, self.offset + len(body)))
            self.offset += len(body)
        if len(body) < len(text):
            self._pending.append(text[len(body):])
        return bool(body)

    def cut(self, length: int) -> None:
        """Map typed code points that the clean text omits."""

        self._pending.append(length)

    def citation(self, length: int) -> str:
        """Map the pending code points and a tag's own onto the current offset; return the whitespace."""

        whitespace = "".join(item for item in self._pending if isinstance(item, str))
        held = sum(len(item) if isinstance(item, str) else item for item in self._pending)
        self._pending.clear()
        self._offsets.extend(repeat(self.offset, held + length))
        return whitespace

    def finish(self) -> tuple[str, tuple[int, ...]]:
        """Return the clean text and the offsets, one past the last typed code point included."""

        self._flush()
        self._offsets.append(self.offset)
        return "".join(self._parts), tuple(self._offsets)

    def _flush(self) -> None:
        for item in self._pending:
            if isinstance(item, int):
                self._offsets.extend(repeat(self.offset, item))
                continue
            self._parts.append(item)
            self._offsets.extend(range(self.offset, self.offset + len(item)))
            self.offset += len(item)
        self._pending.clear()


class CitationRenderer:
    """Render citations in display order and track which cases have a full form."""

    def __init__(self) -> None:
        self._mentioned: set[str] = set()
        self._full = 0
        self._short = 0
        self._sections: Counter[str] = Counter()
        self._badge_counts: Counter[str] = Counter()
        self._risk_counts: Counter[str] = Counter()
        self._footnotes_unnumbered = 0
        self._docket_form = 0
        self._pincites: Counter[str] = Counter()
        self._pincite_basis: Counter[str] = Counter()
        self._unpinciteable_lines = 0
        self._pincite_hits: dict[int, tuple[str, Counter[str]]] = {}
        self._bare_markers_removed = 0
        self._separator_runs = SeparatorRunCounts()

    def render(
        self, pieces: Iterable[Piece], *, pincites: Sequence[MentionPincite] | None = None,
    ) -> RenderedSentence:
        """Place citations, remove bare markers, and map each typed offset onto the clean sentence."""

        if pincites is not None:
            pieces = tuple(pieces)
            if len(pincites) != sum(isinstance(piece, ResolvedTag) for piece in pieces):
                raise ValueError("sentence pincites must match the resolved tags")
        layout = _CleanText()
        citations: list[CitationUse] = []
        placed: list[PlacedCitation] = []
        after_citation = False
        bare_markers_removed = 0
        separator_text: list[str] | None = None
        separator_counts: Counter[SeparatorRunKind] = Counter()

        def count_separator_run() -> None:
            nonlocal separator_text
            if separator_text is None:
                separator_text = []
            elif separator_text:
                kind = classify_separator_run("".join(separator_text))
                if kind is not None:
                    separator_counts[kind] += 1
                separator_text.clear()

        for piece in read_text_runs(pieces):
            if isinstance(piece, ResolvedTag):
                count_separator_run()
                pending = layout.citation(len(piece.text))
                before = "; " if after_citation and piece.joins_previous else pending
                pincite = pincites[len(citations)] if pincites is not None else None
                use = CitationUse(piece.hit, piece.hit.case in self._mentioned, pincite)
                parts = build_citation_parts(use.hit, short=use.short, pincite=use.pincite)
                word = _pincite_word(shown_cite(use.hit), use.pincite)
                full_bare_text = build_citation_parts(use.hit, pincite=use.pincite).bare if use.short else parts.bare
                placed.append(PlacedCitation(
                    layout.offset, before, parts.whole, piece.hit.number,
                    form="short" if use.short else "full", bare_text=parts.bare, unpinciteable_line=parts.line,
                    pages=pincite.pages if word == "found" and pincite is not None else None,
                    pincite=word, full_bare_text=full_bare_text,
                ))
                citations.append(use)
                self._record(use)
                after_citation = True
            elif isinstance(piece, TextRun):
                cut = remove_bare_markers(piece)
                bare_markers_removed += cut.removed
                for segment in cut.segments:
                    if isinstance(segment, int):
                        count_separator_run()
                        layout.cut(segment)
                    else:
                        if separator_text is not None:
                            separator_text.append(segment)
                        if layout.text(segment):
                            after_citation = False
            else:
                if separator_text is not None:
                    separator_text.append(piece.text)
                if layout.text(piece.text):
                    after_citation = False
        text, offsets = layout.finish()
        separator_runs = SeparatorRunCounts(
            punctuation=separator_counts["punctuation"], word=separator_counts["word"],
        )
        self._bare_markers_removed += bare_markers_removed
        self._separator_runs += separator_runs
        return RenderedSentence(text, tuple(citations), tuple(placed), offsets, bare_markers_removed, separator_runs)

    def keep(self, rendered: RenderedSentence) -> None:
        """Record a kept sentence's displayed citations, removed markers, and separator runs."""

        self._bare_markers_removed += rendered.bare_markers_removed
        self._separator_runs += rendered.separator_runs
        for use in rendered.citations:
            self._record(use)

    def _record(self, use: CitationUse) -> None:
        hit = use.hit
        if use.short:
            self._short += 1
        else:
            self._full += 1
            self._mentioned.add(hit.case)
        if (risk := use.risk_state) is not None:
            self._risk_counts[risk] += 1
        self._sections[hit.section_type] += 1
        self._badge_counts.update(_badges(hit).keys())
        if (
            hit.section_type == "footnote" and hit.authority_tier != "matter"
            and _bounded_footnote_label(hit.footnote_label) is None
        ):
            self._footnotes_unnumbered += 1
        pincite = use.pincite
        cite = shown_cite(hit)
        if hit.docket and cite is None:
            self._docket_form += 1
        if pincite is None:
            return
        word = pincite.cause if pincite.state == "unpinciteable" else pincite.state
        assert word is not None
        self._pincites[word] += 1
        self._pincite_basis[pincite.basis] += 1
        if _writes_unpinciteable_line(cite, use.short, pincite):
            self._unpinciteable_lines += 1
        if hit.number not in self._pincite_hits:
            self._pincite_hits[hit.number] = (hit.chunk_id, Counter())
        _, counts = self._pincite_hits[hit.number]
        counts[word] += 1

    def report(self, tags: TagTally) -> GateReport:
        """Freeze the typed tag and marker counts and the counts from shown text."""

        return GateReport(
            citation_format=CITATION_FORMAT,
            tags=tags.tags,
            resolved=tags.resolved,
            outside_final_set=tags.outside_final_set,
            malformed=tags.malformed,
            full=self._full,
            short=self._short,
            sections=MappingProxyType(dict(self._sections)),
            badges=MappingProxyType(dict(self._badge_counts)),
            footnotes_unnumbered=self._footnotes_unnumbered,
            docket_form=self._docket_form,
            entries=tuple(tags.entries),
            entries_truncated=tags.tags > len(tags.entries),
            risk=MappingProxyType(dict(self._risk_counts)),
            pincites=MappingProxyType(dict(self._pincites)),
            pincite_basis=MappingProxyType(dict(self._pincite_basis)),
            unpinciteable_lines=self._unpinciteable_lines,
            pincite_hits=tuple(
                PinciteHitCounts(number, chunk_id, MappingProxyType(dict(counts)))
                for number, (chunk_id, counts) in sorted(self._pincite_hits.items())
            ),
            bare_markers=tags.bare_markers,
            bare_marker_entries=tuple(tags.bare_marker_entries),
            bare_marker_entries_truncated=tags.bare_markers > len(tags.bare_marker_entries),
            bare_markers_removed=self._bare_markers_removed,
            separator_runs=self._separator_runs,
        )
