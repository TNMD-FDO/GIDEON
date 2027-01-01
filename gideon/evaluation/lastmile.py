"""The ``pipe-last-mile@5`` comparison of the Research door and Legal's stored reply.

This docstring is the definition's home. A change to a released rule takes the next ``@N``.

A door turn with no generator attempt uses whole mode. The stored answer
must be one exact note alert over the door's released paragraphs and reach
line, with no stored sources. A generated door turn uses parts mode even
when either answer ends with a fixed note because nothing was verified.
The stored reading undoes the Pipe's link escape in the answer and each stored
source document before keeping or comparing their text.
It also reads a stored source's name with its no-break spaces and hyphens put back to ordinary ones.

Parts mode first requires known cards-look blocks. A statutes block is a
one-paragraph WARNING alert whose text matches the service's statute notice
in full, and a note holding that notice is unknown. An unknown block is a
shape difference, as is a statutes block in a reply with no card. The first
such block sets the position.
The comparison checks stored sources in stored order for malformed entries
and repeated chunk ids. An entry is malformed unless it has a name and two
or three non-empty documents. The first is the Citation label, a citation
paragraph, and a notes paragraph. A case-law entry may add a fourth
paragraph containing only the Pipe's link to that entry's own opinion page.
The reader verifies the stored link before undoing escapes and omits the
link from the comparison.
The second is the Passage label and the passage body. An optional third
counts as a treatment panel. Each document has metadata with the same
digest-shaped chunk id. The door and stored sources must share at least one
chunk id. Shared chips are compared in door passage order by exact name and
Citation and Passage blocks. The Citation block uses the bare citation or
falls back to the display citation. Its notes give publication status,
persuasive authority when applicable, and any treatment signal. Line breaks
in the citation and notes are replaced by spaces. A closing marker on the
name or fallback citation is read as the stored entry's own place. Rows
count shared, door-only, and stored-only chunks and flag changes to the
shared chips' relative order.
Card and prose blocks, table rows, removal marks, treatment alerts, and
statute alerts are tallied. Their wording and tallies can vary across turns.

A door reply with a footer is noted.
A door reply with a shown sentence and an end other than unverified is uncited
when it has no footer. The remaining door replies are unchecked. A stored
card marks a citation. A card or prose with a letter or digit outside removal
marks also marks checked text. A stored reply owes the noted form when it
has a card or when it has checked text and the turn has a closing sentence.
Other stored replies with checked text owe the uncited form. The rest owe the
unchecked form. The turn takes the scope sentence on the existence route,
otherwise the every-instance sentence when the prompt asks for every instance.

A noted stored reach ends with the bound sentence and the turn's closing
sentence, if any. An uncited reach lists overflow alone. An unchecked reach
can also list searched courts. Reach lines agree over the sentences both
forms carry. A mixed pair omits the bound ending when one side lacks it and
omits the Searched sentence when one side is uncited. The row marks different
forms as reach-only. The noted form requires the exact footer and, when
support is thin, the exact thin-support alert. The reference texts come from
the noted door reply or from the notice builder with the door's support
level and lockfiles. The uncited and unchecked forms carry neither text in
an alert or a note.

A stored removal notice is required exactly when the body has removal marks.
The notice precedes the reach line, follows the service's one-reason or mixed
form, and states the sum of the marked removals. Each door's removal count
stands on its own. In a note-only stored reply, paragraphs outside the reach
line must be fixed service text, and at least one such paragraph must stand.

The first difference records a closed kind and one-based position. Shape
uses the block ordinal and notice uses the paragraph ordinal. A source
difference uses the stored ordinal for malformed or repeated entries, the
door passage number for a shared chip mismatch, and 1 for no overlap. Each
singleton element uses 1. Rows and reports carry kinds, positions, counts,
and end words.
"""

import re
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from itertools import zip_longest
from types import MappingProxyType
from typing import Final, Literal, Protocol, get_args

from gideon import guardrail
from gideon.evaluation.evalset import SHA256_PATTERN
from gideon.turn import events, notice, reach

DEFINITION_ID: Final = "pipe-last-mile@5"

type Mode = Literal["whole", "parts"]
type Form = Literal["noted", "uncited", "unchecked"]
type ClosingSentence = Literal["scope", "every_instance"]
type Element = Literal["shape", "source", "notice", "reach", "thin-support", "footer", "removals"]
type BlockKind = Literal[
    "note", "thin-support", "footer", "treatment", "refusal", "cut-short", "statutes",
    "card", "sources-table", "prose", "removal-mark", "unknown",
]

# The cards look's wire words. The round-trip tests read them from the Pipe's output.
_NOTE = "> [!NOTE]"
_WARNING = "> [!WARNING]"
_CAUTION = "> [!CAUTION]"
_IMPORTANT = "> [!IMPORTANT]"
_CARD_OPEN = re.compile(r':::source\{subject="[^"\r\n]*"\}')
_CARD_CLOSE = ":::"
_TABLE_HEADER = "| Source | Citation | Notes |"
_TABLE_DIVIDER = "| --- | --- | --- |"
_SOURCE_ROW = re.compile(r"\| \[[1-9][0-9]*\] \| (?:\\\||[^|])* \| [^|]* \|")
_PLURAL = r"(?:[2-9]|[1-9][0-9]+)"
_POSITIVE = r"[1-9][0-9]*"
_REMOVAL_MARK = re.compile(rf"\[(?:(1) sentence|({_PLURAL}) sentences) removed\]")
_TREATMENT_SIGNAL = re.compile(r".+: treatment signal .+\.")
# The round-trip tests hold the link site and its inverse to the Pipe's.
_LINK_SITE = re.compile(
    r"(?P<prefix><[a-z][a-z0-9+.-]{1,31})\\*:"
    r"|(?:(?<=http)|(?<=https)|(?<=ftp))\\*:(?=//)"
    r"|(?<=www)\\*\."
    r"|(?<=[a-z0-9.!#$%&'*+/=?^_`{|}~-])\\*@(?=[a-z0-9])"
    r"|(?<=\])\\*[:(]",
    re.IGNORECASE | re.ASCII,
)

_CITATION_LABEL = "**Citation**"
_OPINION_PREFIX = "/o/"
_OPINION_LINK = "[Open the full opinion](%s)"
_PASSAGE_LABEL = "**Passage**"
_PUBLISHED = "Published"
_UNPUBLISHED = "Unpublished"
_UNKNOWN_PUBLICATION = "Publication status unknown"
_PERSUASIVE_NOTE = ", persuasive"
_SOURCE_TREATMENT_NOTE = "%s. Treatment signal %s."
_LINE_BREAK = re.compile(r"\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]")
# The Pipe stores a source's name with no-break spaces and hyphens; the stored reading puts both back.
_SOURCE_NAME_ORDINARY = str.maketrans({"\u00a0": " ", "\u2011": "-"})

# A chunk id is a SHA-256 digest, copied from the staging module and held equal by test.

_REACH = re.compile(notice.REACH_PATTERN)
_SEARCHED = re.compile(rf"^{notice.SEARCHED_PATTERN}(?: |\Z)")
_THIN_SUPPORT = re.compile(notice.THIN_SUPPORT_PATTERN)
_STATUTES = re.compile(notice.STATUTES_PATTERN)
_FOOTER = re.compile(notice.FOOTER_PATTERN)
_FIXED_PARAGRAPH = re.compile(notice.FIXED_PARAGRAPH_PATTERN)


class _EmptyCorpus:
    court_names: tuple[str, ...] = ()
    case_law_date = ""


_EMPTY_CORPUS = _EmptyCorpus()


def _notice_parts(
    *, checked_text: bool = False, cited_text: bool = False, closing_sentence: ClosingSentence | None = None,
    truncated: bool = False, reasons: Sequence[notice.RemovalReason] = (),
) -> dict[str, str]:
    return {
        part.kind: part.text for part in notice.closing_parts(
            _EMPTY_CORPUS, (), support_level="ok", checked_text=checked_text, cited_text=cited_text,
            closing_sentence=closing_sentence, truncated=truncated, removal_reasons=reasons,
        )
    }


_REACH_ENDINGS: dict[ClosingSentence | None, str] = {
    ending: _notice_parts(checked_text=True, cited_text=True, closing_sentence=ending)["reach"]
    for ending in (None, "scope", "every_instance")
}
_CUT_SHORT = _notice_parts(truncated=True)["cut_short"]
_REMOVAL_LEAD = "Legal removed "
_REMOVAL_ONE_PREFIX = _REMOVAL_LEAD + "one of its own sentences because it "
_REASON_PHRASES = {
    _notice_parts(reasons=(reason,))["removals"].removeprefix(_REMOVAL_ONE_PREFIX).removesuffix("."): index
    for index, reason in enumerate(get_args(notice.RemovalReason))
}
_REASON_PATTERN = "(?:" + "|".join(map(re.escape, _REASON_PHRASES)) + ")"
_REMOVAL_ONE = re.compile(rf"{_REMOVAL_ONE_PREFIX}{_REASON_PATTERN}\.")
_REMOVAL_MANY = re.compile(rf"{_REMOVAL_LEAD}({_PLURAL}) of its own sentences because each {_REASON_PATTERN}\.")
_REMOVAL_MIXED = re.compile(rf"{_REMOVAL_LEAD}({_PLURAL}) of its own sentences: (.+)\.")
_REASON_COUNT = re.compile(rf"({_POSITIVE}) ({_REASON_PATTERN})")


class _PassageInput(Protocol):
    @property
    def number(self) -> int: ...
    @property
    def chunk_id(self) -> str: ...
    @property
    def name(self) -> str: ...
    @property
    def citation(self) -> str: ...
    @property
    def bare_citation(self) -> str: ...
    @property
    def badges(self) -> tuple[str, ...]: ...
    @property
    def risk_parenthetical(self) -> str | None: ...
    @property
    def text(self) -> str: ...


class _PartInput(Protocol):
    @property
    def kind(self) -> str: ...
    @property
    def text(self) -> str: ...


class _RetrievalInput(Protocol):
    @property
    def support_level(self) -> str: ...
    @property
    def lockfiles(self) -> tuple[str, ...]: ...
    @property
    def route(self) -> str | None: ...


class _SentenceInput(Protocol):
    @property
    def shown(self) -> events.SentenceShown | None: ...


class _ReplyInput(Protocol):
    @property
    def retrieval(self) -> _RetrievalInput: ...
    @property
    def end(self) -> events.EndWord: ...
    @property
    def attempts(self) -> int: ...
    @property
    def released(self) -> str: ...
    @property
    def passages(self) -> Sequence[_PassageInput]: ...
    @property
    def parts(self) -> Sequence[_PartInput]: ...
    @property
    def sentences(self) -> Sequence[_SentenceInput]: ...


@dataclass(frozen=True, slots=True)
class _Chip:
    name: str = field(repr=False)
    citation_block: str = field(repr=False)
    passage_block: str = field(repr=False)
    chunk_id: str = field(repr=False)
    uses_fallback_citation: bool = field(default=False, repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class _Source:
    chip: _Chip
    treatment_panel: bool


@dataclass(frozen=True, slots=True)
class _Block:
    kind: BlockKind
    paragraphs: tuple[str, ...] = field(default=(), repr=False)
    marks: tuple[int, ...] = ()
    table_rows: int = 0
    checked: bool = False


@dataclass(frozen=True, slots=True)
class DoorReading:
    """The terminal Research reply's passages, released paragraphs, and close."""

    mode: Mode
    form: Form
    end: events.EndWord
    paragraphs: tuple[str, ...] = field(repr=False)
    parts: Mapping[str, str] = field(repr=False)
    chips: tuple[_Chip, ...] = field(repr=False)
    lockfiles: tuple[str, ...] = field(repr=False)
    support_level: str
    closing_sentence: ClosingSentence | None


@dataclass(frozen=True, slots=True)
class StoredReading:
    """The stored content with link escapes undone, its blocks, and its ordered sources."""

    content: object = field(repr=False)
    blocks: tuple[_Block, ...]
    sources: tuple[_Source | None, ...]

    @property
    def checked(self) -> bool:
        return any(block.checked for block in self.blocks)

    @property
    def cited(self) -> bool:
        return any(block.kind == "card" for block in self.blocks)

    def owed_form(self, closing_sentence: ClosingSentence | None) -> Form:
        """Read the form required by the shown text and the turn's closing sentence."""

        if self.cited:
            return "noted"
        if self.checked:
            return "noted" if closing_sentence is not None else "uncited"
        return "unchecked"

    @property
    def removed_sentences(self) -> int:
        return sum(sum(block.marks) for block in self.blocks)


@dataclass(frozen=True, slots=True)
class Difference:
    """The first differing element and its one-based position."""

    kind: Element
    position: int


@dataclass(frozen=True, slots=True)
class _SourceMatch:
    position: int | None
    shared: int
    door_only: int
    stored_only: int
    reordered: bool


@dataclass(frozen=True, slots=True)
class Row:
    """The comparison's content-free record and shape counts."""

    mode: Mode
    end: events.EndWord
    shape: tuple[BlockKind, ...]
    compared: tuple[Element, ...]
    difference: Difference | None
    reach_only: bool
    door_removals: int
    stored_removals: int
    cards: int
    prose: int
    removal_marks: int
    table_rows: int
    treatment_alerts: int
    statute_alerts: int
    treatment_panels: int
    shared: int
    door_only: int
    stored_only: int
    reordered: bool

    def metrics(self) -> dict[str, object]:
        """Return the content-free case metrics."""

        return asdict(self)


def _door_chip(passage: _PassageInput) -> _Chip:
    citation = _LINE_BREAK.sub(" ", passage.bare_citation or passage.citation)
    if "unpublished" in passage.badges:
        notes = _UNPUBLISHED
    elif "unknown" in passage.badges:
        notes = _UNKNOWN_PUBLICATION
    else:
        notes = _PUBLISHED
    if "persuasive" in passage.badges:
        notes += _PERSUASIVE_NOTE
    if passage.risk_parenthetical is not None:
        notes = _SOURCE_TREATMENT_NOTE % (notes, passage.risk_parenthetical)
    return _Chip(
        passage.name,
        "\n\n".join((_CITATION_LABEL, citation, f"*{_LINE_BREAK.sub(' ', notes)}*")),
        f"{_PASSAGE_LABEL}\n\n{passage.text}",
        passage.chunk_id,
        uses_fallback_citation=not passage.bare_citation,
    )


def read_door(reply: _ReplyInput, prompt: str) -> DoorReading:
    """Read an already validated terminal Research reply."""

    released = reply.released.strip()
    parts = MappingProxyType({part.kind: part.text for part in reply.parts})
    if "footer" in parts:
        form: Form = "noted"
    elif reply.end != "unverified" and any(span.shown == "sentence" for span in reply.sentences):
        form = "uncited"
    else:
        form = "unchecked"
    closing_sentence: ClosingSentence | None = None
    if reply.retrieval.route == "existence":
        closing_sentence = "scope"
    elif reach.asks_for_every_instance(prompt):
        closing_sentence = "every_instance"
    return DoorReading(
        mode="parts" if reply.attempts else "whole",
        form=form,
        end=reply.end,
        paragraphs=tuple(released.split("\n\n")) if released else (),
        parts=parts,
        chips=tuple(_door_chip(passage) for passage in sorted(reply.passages, key=lambda passage: passage.number)),
        lockfiles=reply.retrieval.lockfiles,
        support_level=reply.retrieval.support_level,
        closing_sentence=closing_sentence,
    )


def _source(entry: object) -> _Source | None:
    if not isinstance(entry, dict):
        return None
    source, documents, metadata = entry.get("source"), entry.get("document"), entry.get("metadata")
    name = source.get("name") if isinstance(source, dict) else None
    if (
        not isinstance(name, str) or not name
        or not isinstance(documents, list) or len(documents) not in (2, 3)
        or not all(isinstance(document, str) and document.strip() for document in documents)
        or not isinstance(metadata, list) or len(metadata) != len(documents) or not isinstance(metadata[0], Mapping)
    ):
        return None
    citation = documents[0].split("\n\n")
    chunk_id = metadata[0].get("source")
    if (
        len(citation) not in (3, 4) or citation[0] != _CITATION_LABEL or not citation[1].strip() or not citation[2].strip()
        or not isinstance(chunk_id, str) or not SHA256_PATTERN.fullmatch(chunk_id)
        or any(not isinstance(item, Mapping) or item.get("source") != chunk_id for item in metadata[1:])
    ):
        return None
    if len(citation) == 4:
        if metadata[1].get("authority_tier") == "matter" or citation[3] != _OPINION_LINK % (_OPINION_PREFIX + chunk_id):
            return None
        citation.pop()
    documents = [_undo_link_escapes(document) for document in ("\n\n".join(citation), *documents[1:])]
    passage_label, _, text = documents[1].partition("\n\n")
    if passage_label != _PASSAGE_LABEL or not text.strip():
        return None
    return _Source(
        _Chip(name.translate(_SOURCE_NAME_ORDINARY), documents[0], documents[1], chunk_id), len(documents) == 3,
    )


def _alert_block(lines: Sequence[str]) -> _Block:
    header, *body = lines
    if not body or any(line != ">" and not line.startswith("> ") for line in body):
        return _Block("unknown")
    paragraphs = tuple("\n".join(line[2:] for line in body).split("\n\n"))
    paragraph, *more = paragraphs
    if header == _NOTE:
        return _Block("unknown") if any(map(_STATUTES.fullmatch, paragraphs)) else _Block("note", paragraphs)
    if not more:
        if header == _WARNING and _THIN_SUPPORT.fullmatch(paragraph):
            return _Block("thin-support", paragraphs)
        if header == _IMPORTANT and _FOOTER.fullmatch(paragraph):
            return _Block("footer", paragraphs)
        if header == _CAUTION and paragraph in guardrail.REFUSALS:
            return _Block("refusal", paragraphs)
        if header == _WARNING and paragraph == _CUT_SHORT:
            return _Block("cut-short", paragraphs)
        if header == _WARNING and _STATUTES.fullmatch(paragraph):
            return _Block("statutes", paragraphs)
    if header in (_WARNING, _CAUTION) and all(_TREATMENT_SIGNAL.fullmatch(text) for text in paragraphs):
        return _Block("treatment", paragraphs)
    return _Block("unknown")


def _paragraph_block(lines: Sequence[str]) -> _Block:
    first = lines[0]
    if first.startswith("> [!"):
        return _alert_block(lines)
    if first == _TABLE_HEADER:
        if len(lines) > 2 and lines[1] == _TABLE_DIVIDER and all(_SOURCE_ROW.fullmatch(line) for line in lines[2:]):
            return _Block("sources-table", table_rows=len(lines) - 2)
        return _Block("unknown")

    text = "\n".join(lines)
    # A renderer fence or unboxed closing paragraph exposes the inline look.
    if (
        first.startswith(":::") or _FIXED_PARAGRAPH.fullmatch(text) or text in guardrail.REFUSALS or text == _CUT_SHORT
    ):
        return _Block("unknown")
    try:
        marks = tuple(int(mark[1] or mark[2]) for mark in _REMOVAL_MARK.finditer(text))
    except ValueError:
        return _Block("unknown")
    prose = _REMOVAL_MARK.sub("", text)
    checked = any(char.isalpha() or char.isdigit() for char in prose)
    return _Block("removal-mark" if marks and not checked else "prose", marks=marks, checked=checked)


def _blocks(content: object) -> Iterator[_Block]:
    if not isinstance(content, str) or not content.strip():
        yield _Block("unknown")
        return
    lines = content.splitlines()
    index = 0
    while index < len(lines):
        first = index
        index += 1
        if not lines[first].strip():
            continue
        if _CARD_OPEN.fullmatch(lines[first]):
            try:
                index = lines.index(_CARD_CLOSE, index) + 1
            except ValueError:
                yield _Block("unknown")
                return
            yield _Block("card", checked=True)
        else:
            while index < len(lines) and lines[index].strip():
                index += 1
            yield _paragraph_block(lines[first:index])


def _undo_link_escapes(text: str) -> str:
    def undo(match: re.Match[str], *, dots: bool) -> str:
        prefix = match["prefix"] or ""
        site = match[0][-1]
        run = match[0][len(prefix):-1]
        if (site == ".") != dots or len(run) % 2 == 0:
            return match[0]
        return prefix + run[:len(run) // 2] + site

    # Restore www periods within angle schemes before locating their colons.
    text = _LINK_SITE.sub(lambda match: undo(match, dots=True), text)
    return _LINK_SITE.sub(lambda match: undo(match, dots=False), text)


def read_stored(content: object, sources: object) -> StoredReading:
    """Read the stored cards look and Open WebUI's source records."""

    if isinstance(content, str):
        content = _undo_link_escapes(content)
    chips: tuple[_Source | None, ...] = ()
    if isinstance(sources, list):
        chips = tuple(map(_source, sources))
    elif sources is not None:
        chips = (None,)
    return StoredReading(content, tuple(_blocks(content)), chips)


def _renumbered(chip: _Chip, number: int, ordinal: int) -> _Chip:
    """Use the stored place's marker on the door's name and fallback citation."""

    if number == ordinal:
        return chip
    old, new = f" [{number}]", f" [{ordinal}]"
    name = chip.name.removesuffix(old) + new if chip.name.endswith(old) else chip.name
    citation_block = chip.citation_block
    if chip.uses_fallback_citation:
        label, citation, notes = citation_block.split("\n\n")
        if citation.endswith(old):
            citation_block = "\n\n".join((label, citation.removesuffix(old) + new, notes))
    return replace(chip, name=name, citation_block=citation_block)


def _match_sources(door: DoorReading, stored: StoredReading) -> _SourceMatch:
    stored_chips: dict[str, tuple[int, _Chip]] = {}
    position = None
    for ordinal, source in enumerate(stored.sources, 1):
        if source is None or source.chip.chunk_id in stored_chips:
            if position is None:
                position = ordinal
        else:
            stored_chips[source.chip.chunk_id] = (ordinal, source.chip)

    door_ids = dict.fromkeys(chip.chunk_id for chip in door.chips)
    door_shared = tuple(chunk_id for chunk_id in door_ids if chunk_id in stored_chips)
    stored_shared = tuple(chunk_id for chunk_id in stored_chips if chunk_id in door_ids)
    shared = len(door_shared)
    if position is None:
        if not shared:
            position = 1
        else:
            # The door validates passage numbers as consecutive from one.
            for number, chip in enumerate(door.chips, 1):
                match = stored_chips.get(chip.chunk_id)
                if match is not None and _renumbered(chip, number, match[0]) != match[1]:
                    position = number
                    break
    return _SourceMatch(position, shared, len(door_ids) - shared, len(stored_chips) - shared, door_shared != stored_shared)


def _whole_checks(door: DoorReading, stored: StoredReading) -> Iterator[tuple[Element, int | None]]:
    if not stored.blocks or stored.blocks[0].kind != "note":
        yield "shape", 1
        return
    if len(stored.blocks) != 1:
        yield "shape", 2
        return
    yield "shape", None
    paragraphs = (*door.paragraphs, door.parts["reach"]) if door.parts.get("reach") else door.paragraphs
    lines = "\n\n".join(paragraphs).splitlines()
    expected = "\n".join((_NOTE, *(f"> {line}" if line else ">" for line in lines)))
    if stored.content != expected:
        quoted = "\n".join(lines).split("\n\n")
        position = next((
            index for index, (wanted, found) in enumerate(zip_longest(quoted, stored.blocks[0].paragraphs), 1)
            if wanted != found
        ), len(quoted))
        yield "notice", position
        return
    yield "notice", None
    yield "source", 1 if stored.sources else None


def _reach_ending(line: str) -> str | None:
    return next((ending for ending in _REACH_ENDINGS.values() if line == ending or line.endswith(" " + ending)), None)


def _reach_agrees(door: DoorReading, stored_reach: tuple[str, ...], stored_form: Form) -> bool:
    if len(stored_reach) > 1:
        return False
    line = stored_reach[0] if stored_reach else ""
    door_reach = door.parts.get("reach", "")
    if line and not _REACH.fullmatch(line):
        return False
    ending = _reach_ending(line)
    if ending != (_REACH_ENDINGS[door.closing_sentence] if stored_form == "noted" else None):
        return False
    if stored_form == "uncited" and _SEARCHED.match(line):
        return False
    if stored_form == door.form:
        return line == door_reach
    if ending is not None:
        line = line.removesuffix(ending).rstrip()
    if door.form == "noted":
        door_ending = _reach_ending(door_reach)
        if door_ending is None:
            return False
        door_reach = door_reach.removesuffix(door_ending).rstrip()
    if "uncited" in (stored_form, door.form):
        line = _SEARCHED.sub("", line, count=1)
        door_reach = _SEARCHED.sub("", door_reach, count=1)
    return line == door_reach


def _removal_total(text: str) -> int | None:
    if _REMOVAL_ONE.fullmatch(text):
        return 1
    try:
        if match := _REMOVAL_MANY.fullmatch(text):
            return int(match[1])
        if not (match := _REMOVAL_MIXED.fullmatch(text)):
            return None
        total = int(match[1])
        reasons: list[int] = []
        counted = 0
        for clause in match[2].split("; "):
            if not (entry := _REASON_COUNT.fullmatch(clause)):
                return None
            counted += int(entry[1])
            reasons.append(_REASON_PHRASES[entry[2]])
        if len(reasons) >= 2 and reasons == sorted(set(reasons)) and total == counted:
            return total
    except ValueError:
        return None
    return None


def _removals_agree(paragraphs: tuple[str, ...], marked: int) -> bool:
    removals = tuple(index for index, text in enumerate(paragraphs) if text.startswith(_REMOVAL_LEAD))
    if not marked:
        return not removals
    return removals == (0,) and _removal_total(paragraphs[0]) == marked


def _noted_parts(door: DoorReading) -> Mapping[str, str]:
    if door.form == "noted":
        return door.parts
    return {
        part.kind: part.text
        for part in notice.closing_parts(
            _EMPTY_CORPUS, door.lockfiles, checked_text=True, cited_text=True, support_level=door.support_level,
        )
    }


def _parts_checks(
    door: DoorReading, stored: StoredReading, stored_form: Form, source_position: int | None,
) -> Iterator[tuple[Element, int | None]]:
    cited = stored.cited
    shape = next((
        index for index, block in enumerate(stored.blocks, 1)
        if block.kind == "unknown" or (block.kind == "statutes" and not cited)
    ), None)
    yield "shape", shape
    yield "source", source_position

    notes = tuple(text for block in stored.blocks if block.kind == "note" for text in block.paragraphs)
    stored_reach = tuple(
        text for text in notes
        if _REACH.fullmatch(text) or (
            stored_form != "unchecked" and not text.startswith(_REMOVAL_LEAD)
            and not _THIN_SUPPORT.fullmatch(text) and not _FOOTER.fullmatch(text)
        )
    )
    yield "reach", None if _reach_agrees(door, stored_reach, stored_form) else 1

    noted = stored_form == "noted"
    expected = _noted_parts(door) if noted else {}
    closing_checks: tuple[tuple[Literal["thin-support", "footer"], str, re.Pattern[str], bool], ...] = (
        ("thin-support", "thin_support", _THIN_SUPPORT, noted and door.support_level == "thin"),
        ("footer", "footer", _FOOTER, noted),
    )
    for kind, key, pattern, required in closing_checks:
        found = tuple(text for block in stored.blocks if block.kind == kind for text in block.paragraphs)
        in_note = any(pattern.fullmatch(text) for text in notes)
        target = (expected.get(key),) if required else ()
        yield kind, None if not in_note and found == target else 1

    yield "removals", None if _removals_agree(notes, stored.removed_sentences) else 1
    if stored_form == "unchecked" and notes:
        position = next((
            index for index, text in enumerate(notes, 1)
            if not text.startswith(_REMOVAL_LEAD) and not _FIXED_PARAGRAPH.fullmatch(text)
        ), None)
        # A note-only reply keeps the fixed notice that says why nothing is shown.
        note_only = all(block.kind == "note" for block in stored.blocks)
        if position is None and note_only and all(_REACH.fullmatch(text) for text in notes):
            position = 1
        yield "notice", position


def compare(door: DoorReading, stored: StoredReading) -> Row:
    """Compare one pair and return its counts and first difference, if any."""

    compared: list[Element] = []
    difference = None
    sources = _match_sources(door, stored)
    stored_form = stored.owed_form(door.closing_sentence)
    checks = _whole_checks(door, stored) if door.mode == "whole" else _parts_checks(door, stored, stored_form, sources.position)
    for kind, position in checks:
        compared.append(kind)
        if position is not None:
            difference = Difference(kind, position)
            break
    shape = tuple(block.kind for block in stored.blocks)
    counts = Counter(shape)
    return Row(
        mode=door.mode, end=door.end, shape=shape, compared=tuple(compared), difference=difference,
        reach_only=door.mode == "parts" and door.form != stored_form,
        door_removals=_removal_total(door.parts.get("removals", "")) or 0,
        stored_removals=stored.removed_sentences,
        cards=counts["card"], prose=counts["prose"], removal_marks=sum(len(block.marks) for block in stored.blocks),
        table_rows=sum(block.table_rows for block in stored.blocks), treatment_alerts=counts["treatment"],
        statute_alerts=counts["statutes"],
        treatment_panels=sum(source.treatment_panel for source in stored.sources if source is not None),
        shared=sources.shared, door_only=sources.door_only, stored_only=sources.stored_only, reordered=sources.reordered,
    )


def report_lines(rows: Mapping[str, Row]) -> tuple[str, ...]:
    """Report paired modes, differences by id, source counts, and reach-only comparisons."""

    counts = Counter(row.mode for row in rows.values())
    ordered = sorted(rows.items())
    lines = [f"whole {counts['whole']}, parts {counts['parts']}"]
    lines.extend(
        f"{case_id}: {row.difference.kind} at position {row.difference.position}"
        for case_id, row in ordered if row.difference is not None
    )
    source_changes = [
        f"{case_id} (shared {row.shared}, door-only {row.door_only}, stored-only {row.stored_only}, reordered {int(row.reordered)})"
        for case_id, row in ordered if row.door_only or row.stored_only or row.reordered
    ]
    if source_changes:
        lines.append("source sets differed: " + " ".join(source_changes))
    reach_only = " ".join(case_id for case_id, row in ordered if row.reach_only)
    if reach_only:
        lines.append(f"reach-only: {reach_only}")
    return tuple(lines)
