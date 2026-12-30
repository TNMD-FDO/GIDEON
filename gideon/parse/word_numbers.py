"""WordprocessingML list definitions, paragraph counters and note sequences.

Comments label each rule the same way wherever it is applied: A for a list number, B for a note mark.
"""

import re
from dataclasses import dataclass, field
from typing import Final

from .package import ElementPath, Package
from .word_styles import WORD_NAMESPACES, Styles, enabled

# exempt: rule identity and Word's level and pattern limits (A1, A3).
LIST_NUMBER_RULE: Final = 1
_LEVELS: Final = 9
_MAX_LENGTH: Final = 31
_PLACEHOLDER: Final = re.compile(r"%([0-9]+)")


def _integer(value: str | None) -> int | None:
    if value is None or not value.isascii() or not value.isdecimal():
        return None
    try:
        return int(value)
    except ValueError:
        return None


# exempt: A5 display limits and numeral tables, B5 symbol order, A4 and C namespaces.
_MAX_VALUE: Final = 217483647
_ROMAN: Final = (
    (1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"), (90, "XC"),
    (50, "L"), (40, "XL"), (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I"),
)
_CHICAGO: Final = "*†‡§"
_W15: Final = "http://schemas.microsoft.com/office/word/2012/wordml"
_ALTERNATE: Final = "http://schemas.openxmlformats.org/markup-compatibility/2006}AlternateContent"


def _render(value: int, fmt: str | None, language: str | None, legal: bool) -> str | None:
    """Render one placeholder, bounding repetitions before allocating them (A5, B5)."""
    if fmt == "none":
        return ""
    if value > _MAX_VALUE:
        return None
    # A6: Word leaves none empty and the legal reading of decimalZero is unstated.
    if legal:
        return None if fmt == "decimalZero" else str(value)
    if fmt == "decimal":
        return str(value)
    if value == 0:
        return None
    if fmt == "decimalZero":
        return f"{value:02d}"
    if fmt in ("upperRoman", "lowerRoman") and value <= 3999:
        numeral = ""
        for unit, symbol in _ROMAN:
            copies, value = divmod(value, unit)
            numeral += symbol * copies
        return numeral if fmt == "upperRoman" else numeral.lower()
    if fmt in ("upperLetter", "lowerLetter"):
        # A5: the alphabet follows the language. English repeats the same letter.
        if language is not None and language.lower().partition("-")[0] != "en":
            return None
        repeats, index = divmod(value - 1, 26)
        if repeats >= _MAX_LENGTH:
            return None
        first = "A" if fmt == "upperLetter" else "a"
        return chr(ord(first) + index) * (repeats + 1)
    if fmt == "chicago" and value <= 116:
        repeats, index = divmod(value - 1, len(_CHICAGO))
        return _CHICAGO[index] * (repeats + 1)
    return None


# exempt: B1 note kinds, Word's default formats and start, and the unsigned-short ceiling.
_NOTE_FORMATS: Final = {"footnotes": "decimal", "endnotes": "lowerRoman"}
_NOTE_START: Final = "1"
_MAX_NOTE_START: Final = 65535


@dataclass(slots=True)
class NoteSection:
    """B1: retain only stated values so that each property can inherit independently."""

    properties: dict[str, dict[str, str]] = field(
        default_factory=lambda: {kind: {} for kind in _NOTE_FORMATS}, repr=False,
    )
    uncertain: set[str] = field(default_factory=set)

    def set_property(self, kind: str, tag: str, value: str) -> None:
        if tag in ("numFmt", "numStart", "numRestart"):
            self.properties[kind][tag] = value


@dataclass(frozen=True, slots=True)
class NoteReference:
    """B4, B6: a body occurrence in one story's first-reference ordinal scheme."""

    ordinal: int
    section: int
    custom: bool = False
    certain: bool = True


def read_settings(package: Package, part: str) -> NoteSection:
    """Stream the document-wide note defaults, ignoring property history (B1)."""
    settings = NoteSection()

    def start(path: ElementPath, attrs: dict[str, str]) -> None:
        prefix = path[0].removesuffix("settings")
        if len(path) == 2 and path[-1] == _ALTERNATE:
            settings.uncertain.update(_NOTE_FORMATS)
        elif len(path) == 3 and path[-1].startswith(prefix):
            for kind in _NOTE_FORMATS:
                if path[1] == prefix + kind.removesuffix("s") + "Pr":
                    settings.set_property(kind, path[-1].removeprefix(prefix), attrs.get(prefix + "val", ""))

    package.namespaced_xml(part, tuple(uri + "}settings" for uri in WORD_NAMESPACES), start=start)
    return settings


def note_marks(
    references: dict[str, list[NoteReference]], sections: list[NoteSection], settings: NoteSection,
    language: str | None = None,
) -> dict[tuple[str, int], str | None]:
    """Compute each story's marks in body order. Unreferenced ordinals have no entry."""
    marks: dict[tuple[str, int], str | None] = {}
    for kind, default_format in _NOTE_FORMATS.items():
        # B1, B6: the two note kinds count independently, including through empty sections.
        defaults = settings.properties[kind]
        pending = iter(references.get(kind, ()))
        ref = next(pending, None)
        previous = ""
        value: int | None = None
        for index, section in enumerate(sections):
            own = section.properties[kind]
            restart = own.get("numRestart", defaults.get("numRestart", "continuous"))
            fmt = own.get("numFmt", defaults.get("numFmt", default_format))
            # B2: a change of restart rule makes the new section uncertain.
            # Only a matching section restart can restore a lost sequence.
            if kind in settings.uncertain or (index and restart != previous):
                value = None
            elif restart == "eachSect" or (index == 0 and restart == "continuous"):
                value = _integer(own.get("numStart", defaults.get("numStart", _NOTE_START)))
                if value is not None and value > _MAX_NOTE_START:
                    value = None
            elif restart != "continuous" or "numStart" in own:
                # B2: eachPage needs layout. A later continuous start has no stated effect.
                value = None
            previous = restart
            while ref is not None and ref.section == index:
                key = (kind, ref.ordinal)
                if not ref.certain or key in marks:
                    value = None
                mark = None
                # B3, B5: custom references consume no value. An unknown format
                # affects display only, so the next section can still use the count.
                if value is not None and not ref.custom:
                    mark = _render(value, "decimal" if fmt == "bullet" else fmt, language, False)
                    value += 1
                marks.setdefault(key, mark or None)
                ref = next(pending, None)
            # B6: an unseen reference can follow the section's last visible one.
            if kind in section.uncertain:
                value = None
    return marks


@dataclass(slots=True)
class _Level:
    # A3: start, format, pattern and suffix when absent.
    start: int | None = 0
    format: str | None = "decimal"
    pattern: str = field(default="", repr=False)
    suffix: str | None = "tab"
    restart: int | None = None
    legal: bool = False
    style: str | None = field(default=None, repr=False)

    def set_property(self, tag: str, value: str | None) -> None:
        if tag == "start":
            self.start = _integer(value)
        elif tag == "numFmt":
            self.format = value
        elif tag == "lvlText":
            self.pattern = value or ""
        elif tag == "suff":
            self.suffix = value
        elif tag == "lvlRestart":
            self.restart = _integer(value)
        elif tag == "isLgl":
            self.legal = enabled(value)
        elif tag == "pStyle":
            self.style = value


@dataclass(slots=True)
class _Definition:
    levels: dict[int, _Level] = field(default_factory=dict)
    counts: dict[int, int] = field(default_factory=dict)
    unsettled: set[int] = field(default_factory=set)
    uncertain_starts: set[int] = field(default_factory=set)
    link: str | None = field(default=None, repr=False)
    closed: bool = False
    # A2: an alternate branch may change the levels' formats, not only their counts.
    altered: bool = False

    def restart(self, index: int, levels: dict[int, _Level]) -> None:
        # A3: the one-based trigger includes every shallower level. Zero never resets.
        for deeper in self.counts.keys() | self.unsettled:
            if deeper <= index or deeper not in levels:
                continue
            trigger = levels[deeper].restart
            if trigger is None or trigger > deeper or index < trigger:
                self.counts.pop(deeper, None)
                # A4: Word may reuse an override or return to the abstract start.
                if deeper in self.uncertain_starts:
                    self.unsettled.add(deeper)
                else:
                    self.unsettled.discard(deeper)


@dataclass(slots=True)
class _Instance:
    abstract: int | None = None
    starts: dict[int, int] = field(default_factory=dict)
    replacements: dict[int, _Level] = field(default_factory=dict)
    used: set[int] = field(default_factory=set)
    overridden: bool = False
    closed: bool = False
    altered: bool = False
    # A4: levels whose override an unseen item may already have used.
    doubted: set[int] = field(default_factory=set)

    def levels(self, definition: _Definition) -> dict[int, _Level] | None:
        # A2: the replacement supplies the format and pattern. Word ignores its
        # start and restart. Require agreement between the abstract and default.
        if not self.replacements:
            return definition.levels
        for index in self.replacements:
            original = definition.levels.get(index)
            if original is None or original.restart is not None or (index not in self.starts and original.start != 0):
                return None
        return definition.levels | self.replacements


def _label(
    index: int, levels: dict[int, _Level], definition: _Definition, language: str | None,
) -> tuple[str, str] | None:
    # A3: bullets (including picture bullets) display no list number.
    level = levels[index]
    if level.format == "bullet":
        return "", ""
    counts = definition.counts
    current = _render(counts[index], level.format, language, level.legal)
    if current is None:
        return None
    # A3: one-based placeholders, literals intact, at most nine escapes.
    pieces = _PLACEHOLDER.split(level.pattern, maxsplit=_LEVELS + 1)
    if len(pieces) > 2 * _LEVELS + 1:
        return None
    for position in range(1, len(pieces), 2):
        digit = pieces[position]
        if len(digit) != 1:
            return None
        ancestor = int(digit) - 1
        if ancestor > index or ancestor not in counts or ancestor in definition.unsettled:
            return None
        if ancestor == index:
            pieces[position] = current
        else:
            piece = _render(counts[ancestor], levels[ancestor].format, language, level.legal)
            if piece is None:
                return None
            pieces[position] = piece
    label = "".join(pieces)
    if len(label) > _MAX_LENGTH:
        return None
    return label, "" if not label or level.suffix == "nothing" else " "


def _start_differs(definition: _Definition, instance: _Instance, index: int, value: int) -> bool:
    """A2, A4: after a restart Word may return to the override, the abstract start, or a replacement's 0."""
    return value != definition.levels[index].start or (index in instance.replacements and value != 0)


@dataclass(slots=True)
class Item:
    """A paragraph's resolved instance and level before its mark survives or joins."""

    identifier: int
    index: int
    definition: _Definition = field(compare=False, repr=False)
    levels: dict[int, _Level] = field(compare=False, repr=False)


@dataclass(slots=True)
class Numbering:
    styles: Styles
    definitions: dict[int, _Definition] = field(default_factory=dict, repr=False)
    instances: dict[int, _Instance] = field(default_factory=dict, repr=False)
    closed: bool = False

    def close(self, identifier: str | None) -> None:
        """A4: another story or a conflicting join closes the shared definition."""
        instance = self.instances.get(_integer(identifier) or 0)
        if instance is not None:
            definition = self._resolve(instance)
            if definition is not None:
                definition.closed = True

    def _resolve(self, instance: _Instance) -> _Definition | None:
        # A2, A4: follow numStyleLink through a numbering style. An override
        # on the intermediate instance has no stated effect on the shared list.
        visited: set[int] = set()
        closed = instance.closed or len(instance.starts) > 1
        abstract = instance.abstract
        while abstract is not None and abstract not in visited:
            visited.add(abstract)
            definition = self.definitions.get(abstract)
            if definition is None:
                return None
            if definition.link is None:
                definition.closed |= closed
                return definition
            target = _integer(self.styles.numbering.get(definition.link))
            if not target or target not in self.instances:
                return None
            intermediate = self.instances[target]
            closed |= definition.closed or intermediate.overridden or intermediate.closed
            abstract = intermediate.abstract
        return None

    def _walk(self, instance: _Instance, *, drawn: bool) -> _Definition | None:
        """A2: the definition whose levels the instance uses, read without touching any count.

        Where drawn, an alternate branch in the instance or a definition, or an override on an
        intermediate instance of a numbering style link, may change a format, so none is returned.
        """
        if drawn and instance.altered:
            return None
        visited: set[int] = set()
        abstract = instance.abstract
        while abstract is not None and abstract not in visited:
            visited.add(abstract)
            definition = self.definitions.get(abstract)
            if definition is None or (drawn and definition.altered):
                return None
            if definition.link is None:
                return definition
            target = _integer(self.styles.numbering.get(definition.link))
            if not target or target not in self.instances:
                return None
            intermediate = self.instances[target]
            if drawn and (intermediate.altered or intermediate.overridden):
                return None
            abstract = intermediate.abstract
        return None

    def _place(
        self, identifier: str | None, level: str | None, chain: tuple[str, ...], *, drawn: bool,
    ) -> tuple[int, int, _Level] | None:
        """A1: the paragraph's instance, level index and level, apart from the count's state."""
        instance_id = _integer(identifier)
        instance = self.instances.get(instance_id or 0)
        definition = self._walk(instance, drawn=drawn) if instance is not None else None
        if instance_id is None or instance is None or definition is None:
            return None
        # A2: a replacement level's format is its own; only its start and restart are unstated.
        levels = definition.levels | instance.replacements
        index = _integer(level)
        if chain:
            links = {item.style: i for i, item in levels.items() if item.style}
            linked = next((links[name] for name in chain if name in links), None)
            if level is not None and index != linked:
                return None
            index = linked
        found = levels.get(index) if index is not None else None
        if index is None or found is None:
            return None
        return instance_id, index, found

    def place(self, identifier: str | None, level: str | None, chain: tuple[str, ...] = ()) -> tuple[int, int] | None:
        """The list and level a paragraph names, so two joined marks compare even once their list is closed."""
        found = self._place(identifier, level, chain, drawn=False)
        return None if found is None else found[:2]

    def shows_nothing(self, identifier: str | None, level: str | None, chain: tuple[str, ...] = ()) -> bool:
        """Whether the paragraph's level is drawn as a bullet or as nothing, read apart from the count.

        A3: a bullet shows its literal and a none level whose pattern names only itself shows
        nothing, so neither is a number missing from the text, even where the list is closed.
        """
        found = self._place(identifier, level, chain, drawn=True)
        if found is None:
            return False
        _, index, drawn = found
        if drawn.format == "bullet":
            return True
        return drawn.format == "none" and not drawn.pattern.replace(f"%{index + 1}", "")

    def resolve(
        self, identifier: str | None, level: str | None, chain: tuple[str, ...] = (),
    ) -> Item | None:
        # A1: direct properties must pair. Style numbering needs a matching back-link.
        instance_id = _integer(identifier)
        if self.closed or self.styles.default_numbering or not instance_id or instance_id not in self.instances:
            return None
        instance = self.instances[instance_id]
        definition = self._resolve(instance)
        if definition is None or definition.closed:
            return None
        levels = instance.levels(definition)
        if levels is None:
            definition.closed = True
            return None
        index = _integer(level)
        if chain:
            links = {item.style: i for i, item in levels.items() if item.style}
            linked = next((links[name] for name in chain if name in links), None)
            if level is not None and index != linked:
                definition.closed = True
                return None
            index = linked
        if index is None or index not in levels:
            definition.closed = True
            return None
        return Item(instance_id, index, definition, levels)

    def advance(
        self, identifier: str | None, level: str | None, chain: tuple[str, ...] = (), *, uncertain: bool = False,
    ) -> tuple[str, str] | None:
        item = self.resolve(identifier, level, chain)
        if item is None:
            return None
        instance = self.instances[item.identifier]
        definition, levels, index = item.definition, item.levels, item.index
        start = levels[index].start
        if start is None:
            definition.closed = True
            return None
        counts = definition.counts
        # A4: the first skipped ancestor may already have consumed its start.
        definition.unsettled.update(i for i in range(index) if i not in counts)
        # A4: a hidden mark or continuation may not even have triggered a restart.
        if uncertain:
            definition.unsettled.update(range(index, _LEVELS))
            # A4: the unseen item may have used this instance's start override. Its own next item at
            # the level cannot tell which, and for every instance a restart of the shared level stays
            # unsettled until a visible override takes effect, where the candidates differ.
            if index in instance.starts and index not in instance.used:
                instance.doubted.add(index)
                if _start_differs(definition, instance, index, instance.starts[index]):
                    definition.uncertain_starts.add(index)
            return None
        definition.restart(index, levels)
        # A4: use a start override once per instance, sharing counts by definition.
        if index in instance.starts and index not in instance.used:
            if index in instance.doubted:
                # Either the unseen item took the override and this item counts on, or this one takes it.
                following = counts[index] + 1 if index in counts else start
                if following != instance.starts[index]:
                    definition.unsettled.add(index)
            else:
                # An override this instance has surely not used sets the level's value outright,
                # whatever another instance's unseen item did. Its ancestors keep their own doubt.
                definition.unsettled.discard(index)
            counts[index] = instance.starts[index]
            instance.used.add(index)
            # The last override to take effect names the restart's candidates.
            definition.uncertain_starts.discard(index)
            if _start_differs(definition, instance, index, counts[index]):
                definition.uncertain_starts.add(index)
        elif index in counts:
            counts[index] += 1
        else:
            counts[index] = start
        return _label(index, levels, definition, self.styles.language)


def read(package: Package, part: str, styles: Styles) -> Numbering:
    """Read levels, style links and instance overrides in either declaration order."""
    numbering = Numbering(styles)
    definition: _Definition | None = None
    instance: _Instance | None = None
    level: _Level | None = None
    override: int | None = None

    def start(path: ElementPath, attrs: dict[str, str]) -> None:
        nonlocal definition, instance, level, override
        prefix = path[0].removesuffix("numbering")
        value = attrs.get(prefix + "val")
        tag = path[-1]
        if len(path) == 2:
            definition = None
            instance = None
            if tag == prefix + "abstractNum":
                abstract = _integer(attrs.get(prefix + "abstractNumId"))
                if abstract is not None:
                    definition = _Definition()
                    # A4: a section break may restart this entire list.
                    definition.closed = enabled(attrs.get(_W15 + "}restartNumberingAfterBreak", "0"))
                    numbering.definitions[abstract] = definition
            elif tag == prefix + "num":
                identifier = _integer(attrs.get(prefix + "numId"))
                if identifier:
                    instance = _Instance()
                    numbering.instances[identifier] = instance
            return
        # A2: an alternate branch can change either the definition or its overrides.
        if tag == _ALTERNATE:
            if definition is not None:
                definition.closed = definition.altered = True
            if instance is not None:
                instance.closed = instance.altered = True
            return
        if len(path) == 3:
            level = None
            override = None
            if definition is not None:
                if tag == prefix + "lvl":
                    index = _integer(attrs.get(prefix + "ilvl"))
                    if index is not None and index < _LEVELS:
                        level = _Level()
                        definition.levels[index] = level
                elif tag == prefix + "numStyleLink":
                    definition.link = value
            elif instance is not None:
                if tag == prefix + "abstractNumId":
                    instance.abstract = _integer(value)
                elif tag == prefix + "lvlOverride":
                    instance.overridden = True
                    override = _integer(attrs.get(prefix + "ilvl"))
        elif len(path) == 4 and instance is not None and override is not None:
            level = None
            if tag == prefix + "startOverride":
                first = _integer(value)
                if first is None:
                    instance.closed = True
                else:
                    instance.starts[override] = first
            elif tag == prefix + "lvl" and _integer(attrs.get(prefix + "ilvl")) == override:
                level = _Level()
                instance.replacements[override] = level
        elif level is not None and tag.startswith(prefix) and (
            len(path) == 4 or (len(path) == 5 and path[3] == prefix + "lvl")
        ):
            key = tag.removeprefix(prefix)
            if definition is not None or key not in ("start", "lvlRestart"):
                level.set_property(key, value)

    package.namespaced_xml(part, tuple(uri + "}numbering" for uri in WORD_NAMESPACES), start=start)
    return numbering
