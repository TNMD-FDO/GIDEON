"""Word paragraph and character styles, inheritance and heading recognition."""

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Final

from .package import ElementPath, Package, PackageError

# exempt: the two WordprocessingML namespaces and the identity of the heading rule.
WORD_NAMESPACES: Final = (
    "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "http://purl.oclc.org/ooxml/wordprocessingml/main",
)
HEADING_RULE: Final = 1
_LEVELS: Final = {"title": 0, **{f"heading {level}": level for level in range(1, 10)}}


def enabled(value: str | None) -> bool:
    """An on/off element without a value is on."""
    return value in (None, "true", "1", "on")


@dataclass(frozen=True, slots=True)
class Style:
    name: str | None = field(default=None, repr=False)
    parent: str | None = field(default=None, repr=False)
    paragraph: dict[str, str | None] = field(default_factory=dict, repr=False)
    run: dict[str, str | None] = field(default_factory=dict, repr=False)


@dataclass(frozen=True, slots=True)
class Styles:
    by_id: dict[str, Style] = field(default_factory=dict, repr=False)
    default: str | None = field(default=None, repr=False)
    default_hidden: bool = False
    default_character: str | None = field(default=None, repr=False)
    numbering: dict[str, str | None] = field(default_factory=dict, repr=False)
    language: str | None = field(default=None, repr=False)
    default_numbering: bool = False

    def hidden(self, paragraph: str | None, character: str | None) -> bool:
        """Each style level enabling the toggle reverses the visibility the levels below it give.

        Within one level the nearest style setting the property overrides those it is based on.
        """
        result = self.default_hidden
        levels = (
            self.default if paragraph is None else paragraph,
            self.default_character if character is None else character,
        )
        for identifier in levels:
            for style in self.chain(identifier):
                if "vanish" in style.run:
                    if enabled(style.run["vanish"]):
                        result = not result
                    break
        return result

    def list_properties(self, identifier: str | None) -> tuple[str | None, str | None, tuple[str, ...]] | None:
        """Find the nearest numbering id, the nearest level stated with or before it, and the
        style ids a level can name (A1). A style may state its level apart from the id it inherits.
        """
        chain: list[str] = []
        level: str | None = None
        current = self.default if identifier is None else identifier
        for style in self.chain(current):
            assert current is not None
            chain.append(current)
            if level is None:
                level = style.paragraph.get("ilvl")
            if style.paragraph.get("numPr") is not None:
                return style.paragraph["numPr"], level, tuple(chain)
            current = style.parent
        return None

    def numbered(self, identifier: str | None) -> bool:
        for style in self.chain(self.default if identifier is None else identifier):
            if "numPr" in style.paragraph:
                return style.paragraph["numPr"] != "0"
        return False

    def chain(self, identifier: str | None) -> Iterator[Style]:
        """Yield the nearest style first, stopping at a missing parent or a cycle."""
        visited: set[str] = set()
        while identifier is not None and identifier not in visited:
            visited.add(identifier)
            style = self.by_id.get(identifier)
            if style is None:
                break
            yield style
            identifier = style.parent

    def heading(self, identifier: str | None, outline: str | None) -> tuple[int | None, bool]:
        """Return the heading level and whether only an outline property suggests one."""
        for style in self.chain(self.default if identifier is None else identifier):
            if outline is None:
                outline = style.paragraph.get("outlineLvl")
            if style.name and style.name.isascii():
                level = _LEVELS.get(style.name.lower())
                if level is not None:
                    return level, False
        return None, outline is not None and len(outline) == 1 and outline in "012345678"


def read(package: Package, part: str) -> Styles:
    """Keep direct properties and parent ids, independent of style declaration order."""
    styles: dict[str, Style] = {}
    numbering: dict[str, str | None] = {}
    language = None
    default_numbering = False
    kind = ""
    default = default_character = identifier = name = parent = None
    default_hidden = False
    paragraph: dict[str, str | None] = {}
    run: dict[str, str | None] = {}

    def start(path: ElementPath, attrs: dict[str, str]) -> None:
        nonlocal default, identifier, name, parent, paragraph, run
        nonlocal default_hidden, default_character, language, default_numbering, kind
        prefix = path[0].removesuffix("styles")
        if len(path) == 5 and path[1] == prefix + "docDefaults":
            # A1, A5: paragraph numbering and the default run language apply file-wide.
            if path[2:4] == (prefix + "rPrDefault", prefix + "rPr"):
                if path[-1] == prefix + "vanish":
                    default_hidden = enabled(attrs.get(prefix + "val"))
                elif path[-1] == prefix + "lang":
                    language = attrs.get(prefix + "val")
            elif path[2:] == (prefix + "pPrDefault", prefix + "pPr", prefix + "numPr"):
                default_numbering = True
            return
        if len(path) < 2 or path[1] != prefix + "style":
            return
        if len(path) == 2:
            kind = attrs.get(prefix + "type", "paragraph")
            identifier = attrs.get(prefix + "styleId") if kind in ("paragraph", "character", "numbering") else None
            if identifier is not None and (identifier in styles or identifier in numbering):
                raise PackageError("duplicate Word style")
            if attrs.get(prefix + "default") in ("1", "true", "on"):
                if kind == "paragraph":
                    default = identifier
                elif kind == "character":
                    default_character = identifier
            name = parent = None
            paragraph = {}
            run = {}
        elif identifier is not None and len(path) == 3:
            if path[-1] == prefix + "name":
                name = attrs.get(prefix + "val")
            elif path[-1] == prefix + "basedOn":
                parent = attrs.get(prefix + "val")
        elif identifier is not None and len(path) == 4 and path[-1].startswith(prefix):
            key = path[-1].removeprefix(prefix)
            if path[2] == prefix + "pPr":
                paragraph[key] = attrs.get(prefix + "val")
            elif path[2] == prefix + "rPr":
                run[key] = attrs.get(prefix + "val")
        elif identifier is not None and len(path) == 5 and path[2:4] == (prefix + "pPr", prefix + "numPr"):
            if path[-1] == prefix + "numId":
                paragraph["numPr"] = attrs.get(prefix + "val")
            elif path[-1] == prefix + "ilvl":
                paragraph["ilvl"] = attrs.get(prefix + "val")

    def end(path: ElementPath) -> None:
        if len(path) == 2 and path[-1] == path[0].removesuffix("styles") + "style" and identifier is not None:
            if kind == "numbering":
                numbering[identifier] = paragraph.get("numPr")
            else:
                styles[identifier] = Style(name, parent, paragraph, run)

    package.namespaced_xml(part, tuple(uri + "}styles" for uri in WORD_NAMESPACES), start=start, end=end)
    return Styles(
        styles, default, default_hidden, default_character,
        numbering=numbering, language=language, default_numbering=default_numbering,
    )
