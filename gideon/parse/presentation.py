"""Stream PresentationML slides in presentation order into the document wire."""

import zipfile
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from . import docwire, table
from .limits import PRESENTATION_OUTPUT_BYTES, Limits, ReaderRefusal
from .package import ElementPath, Package, PackageError, Relationship, related

# exempt: the two Office conformance classes and PresentationML's six main part types.
_REL_NAMESPACES: Final = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "http://purl.oclc.org/ooxml/officeDocument/relationships",
)
_PRESENTATION: Final = (
    "http://schemas.openxmlformats.org/presentationml/2006/main",
    "http://purl.oclc.org/ooxml/presentationml/main",
)
_DRAWING: Final = (
    "http://schemas.openxmlformats.org/drawingml/2006/main",
    "http://purl.oclc.org/ooxml/drawingml/main",
)
_MAIN_TYPES: Final = frozenset({
    "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml",
    "application/vnd.openxmlformats-officedocument.presentationml.slideshow.main+xml",
    "application/vnd.openxmlformats-officedocument.presentationml.template.main+xml",
    "application/vnd.ms-powerpoint.presentation.macroEnabled.main+xml",
    "application/vnd.ms-powerpoint.slideshow.macroEnabled.main+xml",
    "application/vnd.ms-powerpoint.template.macroEnabled.main+xml",
})


# exempt: Office Math, DrawingML math, markup compatibility and threaded comment vocabularies.
_MC: Final = "http://schemas.openxmlformats.org/markup-compatibility/2006"
_MODERN: Final = "http://schemas.microsoft.com/office/powerpoint/2018/8/main"
_MODERN_REL: Final = "http://schemas.microsoft.com/office/2018/10/relationships"
_MODERN_TYPE: Final = "application/vnd.ms-powerpoint.comments+xml"
# exempt: the PresentationML extensions and graphic frame vocabularies.
_P14: Final = "http://schemas.microsoft.com/office/powerpoint/2010/main"
_FRAMES: Final = {"p:oleObj": "objects", "c:chart": "charts", "dgm:relIds": "diagrams"}
_DRAWING_BASES: Final = tuple(uri.removesuffix("/main") for uri in _DRAWING)
_FRAME_TYPES: Final = {
    **{base + "/chart": "charts" for base in _DRAWING_BASES},
    **{base + "/diagram": "diagrams" for base in _DRAWING_BASES},
    **{uri.removesuffix("/main") + "/ole": "objects" for uri in _PRESENTATION},
}
_PREFIXES: Final = {
    **dict.fromkeys(_PRESENTATION, "p"),
    **dict.fromkeys(_DRAWING, "a"),
    "http://schemas.openxmlformats.org/officeDocument/2006/math": "m",
    "http://purl.oclc.org/ooxml/officeDocument/math": "m",
    "http://schemas.microsoft.com/office/drawing/2010/main": "a14",
    _MC: "mc",
    _MODERN: "modern",
    _P14: "p14",
    **dict.fromkeys((base + "/chart" for base in _DRAWING_BASES), "c"),
    **dict.fromkeys((base + "/diagram" for base in _DRAWING_BASES), "dgm"),
}


def _tag(name: str) -> str:
    """Keep understood vocabularies distinct, regardless of the file's prefixes."""
    uri, _, local = name.rpartition("}")
    prefix = _PREFIXES.get(uri)
    return prefix + ":" + local if prefix else ""


def _slide_list(package: Package, main: str, relationships: dict[str, Relationship]) -> tuple[int, list[str]]:
    slides: list[str] = []
    seen: set[str] = set()
    first = 1

    def start(path: ElementPath, attrs: dict[str, str]) -> None:
        nonlocal first
        if len(path) == 1:
            number = attrs.get("firstSlideNum", "1")
            if not number.isascii() or not number.isdecimal():
                raise PackageError("invalid first slide number")
            # exempt: PowerPoint accepts firstSlideNum from 0 to 9999.
            digits = number.lstrip("0")
            if len(digits) > 4:
                raise PackageError("first slide number out of range")
            first = int(digits or "0")
        elif len(path) == 3 and tuple(map(_tag, path[1:])) == ("p:sldIdLst", "p:sldId"):
            ids = [attrs[uri + "}id"] for uri in _REL_NAMESPACES if uri + "}id" in attrs]
            if len(ids) != 1 or not ids[0]:
                raise PackageError("invalid slide relationship id")
            rel = relationships.get(ids[0])
            if rel is None or rel.namespace not in _REL_NAMESPACES or rel.kind != "slide" or rel.target is None:
                raise PackageError("invalid slide relationship")
            key = rel.target.lower()
            if key in seen:
                raise PackageError("repeated slide part")
            seen.add(key)
            slides.append(rel.target)

    roots = tuple(uri + "}presentation" for uri in _PRESENTATION)
    package.namespaced_xml(main, roots, start=start)
    return first, slides


def _walk(
    package: Package, part: str, roots: tuple[str, ...], *,
    start: Callable[[ElementPath, dict[str, str]], None],
    end: Callable[[ElementPath], None] | None = None,
    characters: Callable[[ElementPath, str], None] | None = None,
    group: Callable[[bool], None] | None = None,
) -> None:
    """Expose only understood elements and the selected branch of each alternate content.

    A group's own tag is left out, so its children read as the tree's, and
    ``group`` is told when one opens and closes.
    """
    tags: list[str] = []
    # Each physical element either contributes a tag, passes its children through,
    # awaits a choice, or suppresses its entire subtree.
    stack: list[str] = []
    understood: set[str] = set()
    bindings: list[tuple[int, str, bool]] = []

    def namespace(prefix: str | None, uri: str | None) -> None:
        if prefix is None:
            return
        bindings.append((len(stack), prefix, prefix in understood))
        if uri in _PREFIXES:
            understood.add(prefix)
        else:
            understood.discard(prefix)

    def enter(path: ElementPath, attrs: dict[str, str]) -> None:
        tag = _tag(path[-1])
        parent = stack[-1] if stack else ""
        if parent == "skip" or not tag:
            stack.append("skip")
        elif parent == "alternate":
            required = attrs.get("Requires", "").split()
            if tag == "mc:Fallback" or (tag == "mc:Choice" and required and understood.issuperset(required)):
                # Later siblings inherit the ignored context even if they also qualify.
                stack[-1] = "skip"
                stack.append("pass")
            else:
                stack.append("skip")
        elif tag == "mc:AlternateContent":
            stack.append("alternate")
        elif tag.startswith("mc:"):
            stack.append("skip")
        elif tag == "p:grpSp" and tags and tags[-1] == "p:spTree":
            stack.append("group")
            if group is not None:
                group(True)
        else:
            stack.append("read")
            tags.append(tag)
            start(tuple(tags), attrs)

    def leave(_path: ElementPath) -> None:
        state = stack.pop()
        if state == "read":
            if end is not None:
                end(tuple(tags))
            tags.pop()
        elif state == "group" and group is not None:
            group(False)
        while bindings and bindings[-1][0] == len(stack):
            _, prefix, known = bindings.pop()
            if known:
                understood.add(prefix)
            else:
                understood.discard(prefix)

    def data(_path: ElementPath, value: str) -> None:
        if characters is not None and stack[-1] == "read":
            characters(tuple(tags), value)

    package.namespaced_xml(part, roots, start=enter, end=leave, characters=data, namespace=namespace)


def _drawing_text(path: ElementPath) -> bool:
    """A run, a cached field or the text of an Office Math expression."""
    return path[-2:] in (("a:r", "a:t"), ("a:fld", "a:t")) or path[-1] == "m:t"


@dataclass(slots=True)
class _ShapeStory:
    """One story's table sequence and omissions, shared across furniture parts."""

    writer: docwire.DocumentWriter
    name: str
    position: int | None = None
    hidden: bool = False
    tables: int = 0
    blocks: int = 0
    skipped: Counter[str] = field(default_factory=Counter)

    def _open_if_needed(self) -> None:
        # A slide or notes page may be empty. Furniture needs text or a count.
        if not self.blocks:
            self.writer.write(docwire.Story(self.name, self.position, self.hidden))

    def write(self, block: docwire.Block) -> None:
        self._open_if_needed()
        self.writer.write(block)
        self.blocks += 1

    def finish(self) -> int:
        if self.name == "furniture" and not self.blocks and not self.skipped:
            return 0
        self._open_if_needed()
        self.writer.write(docwire.StoryEnd(
            pictures=self.skipped["pictures"], media=self.skipped["media"], objects=self.skipped["objects"],
            charts=self.skipped["charts"], diagrams=self.skipped["diagrams"], placeholders=self.skipped["placeholders"],
        ))
        return self.blocks


def _shapes(package: Package, part: str, root: str, story: _ShapeStory) -> None:
    """Stream one shape tree, holding at most one paragraph or table row."""
    notes = story.name == "notes"
    furniture = story.name == "furniture"
    tree = ("p:" + root, "p:cSld", "p:spTree")
    shape = (*tree, "p:sp")
    paragraph = (*shape, "p:txBody", "a:p")
    picture = (*tree, "p:pic")
    frame = (*tree, "p:graphicFrame")
    leaves = (shape, picture, frame, (*tree, "p:cxnSp"))
    graphic = (*frame, "a:graphic", "a:graphicData")
    grid = (*graphic, "a:tbl")
    row = (*grid, "a:tr")
    cell = (*row, "a:tc")
    cell_paragraph = (*cell, "a:txBody", "a:p")
    role = ""
    omit = False
    hidden = False
    # One flag per open group, set by the group's own properties before its children.
    groups: list[bool] = []
    skipped = ""
    runs: list[str] = []
    cells: list[str] = []
    paragraphs: list[str] = []
    ordinal = 0

    def start(path: ElementPath, attrs: dict[str, str]) -> None:
        nonlocal role, hidden, skipped, omit, ordinal
        if len(path) == 1 and story.name == "slide":
            story.hidden = attrs.get("show") in ("0", "false")
        elif path[:-1] == tree:
            hidden = any(groups)
            role = ""
            omit = False
            skipped = "pictures" if path == picture else ""
            if path[-1] in ("p:contentPart", "p14:contentPart"):
                story.skipped["objects"] += 1
        elif path[-2:] == ("p:nvPr", "p:ph") and path[:-3] in leaves:
            role = attrs.get("type", "obj")
            omit = furniture or (notes and role == "sldImg")
        elif path[-1] == "p:cNvPr" and path[:-2] in leaves:
            hidden = hidden or attrs.get("hidden") in ("1", "true")
        elif path == (*tree, "p:nvGrpSpPr", "p:cNvPr") and groups:
            groups[-1] = attrs.get("hidden") in ("1", "true")
        elif path[:len(picture)] == picture and path[-1] in (
            "a:audioFile", "a:videoFile", "a:quickTimeFile", "a:wavAudioFile", "p14:media",
        ):
            skipped = "media"
        elif path == graphic:
            skipped = _FRAME_TYPES.get(attrs.get("uri", ""), "")
        elif path[:-1] == graphic and path[-1] in _FRAMES:
            skipped = _FRAMES[path[-1]]
        elif path == grid and not omit:
            story.tables += 1
            ordinal = 0
        elif path == row:
            ordinal += 1
        elif path[-1] == "a:br" and path[:-1] in (paragraph, cell_paragraph):
            runs.append("\n")

    def characters(path: ElementPath, value: str) -> None:
        if not omit and _drawing_text(path) and (
            path[:len(paragraph)] == paragraph or path[:len(cell_paragraph)] == cell_paragraph
        ):
            runs.append(value)

    def end(path: ElementPath) -> None:
        if path[:-1] == tree:
            if furniture and omit:
                story.skipped["placeholders"] += 1
            elif skipped and not omit:
                story.skipped[skipped] += 1
        elif path in (paragraph, cell_paragraph):
            text, _ = docwire.block_text("".join(runs))
            runs.clear()
            if not text:
                return
            if path == cell_paragraph:
                paragraphs.append(text)
                return
            ranges = ((0, len(text)),) if hidden else ()
            if not notes and role in ("title", "ctrTitle"):
                story.write(docwire.Block("heading", text, level=1, hidden=ranges))
            else:
                story.write(docwire.Block("paragraph", text, hidden=ranges))
        elif path == cell:
            cells.append(table.cell_text(" ".join(paragraphs)))
            paragraphs.clear()
        elif path == row:
            if any(cells):
                ranges = ((0, len("\t".join(cells))),) if hidden else ()
                story.write(docwire.Block("row", cells=tuple(cells), table=story.tables, row=ordinal, hidden=ranges))
            cells.clear()

    def group(opening: bool) -> None:
        if opening:
            groups.append(False)
        else:
            groups.pop()

    roots = tuple(uri + "}" + root for uri in _PRESENTATION)
    _walk(package, part, roots, start=start, end=end, characters=characters, group=group)


def _line(value: str) -> str:
    return docwire.block_text(value)[0].replace("\n", " ")


def _authors(package: Package, part: str | None, *, modern: bool) -> dict[str, str]:
    authors: dict[str, str] = {}
    if part is None:
        return authors
    roots: tuple[str, ...]
    if modern:
        roots = (_MODERN + "}authorLst",)
        entry = ("modern:authorLst", "modern:author")
    else:
        roots = tuple(uri + "}cmAuthorLst" for uri in _PRESENTATION)
        entry = ("p:cmAuthorLst", "p:cmAuthor")

    def start(path: ElementPath, attrs: dict[str, str]) -> None:
        if path == entry:
            identifier = attrs.get("id")
            if not identifier or identifier in authors:
                raise PackageError("invalid comment author id")
            authors[identifier] = _line(attrs.get("name", ""))

    _walk(package, part, roots, start=start)
    return authors


@dataclass(slots=True, repr=False)
class _Comment:
    author: str | None
    date: str | None
    runs: list[str] = field(default_factory=list)

    def mark(self) -> docwire.Mark:
        return docwire.Mark("comment", _line("".join(self.runs)), 0, self.author, self.date)


def _comments(
    package: Package, part: str, authors: dict[str, str], *, modern: bool,
) -> list[docwire.Mark]:
    """Read the parent before its replies, even when its body follows the reply list."""
    roots: tuple[str, ...]
    if modern:
        if package.content_type(part) != _MODERN_TYPE:
            raise PackageError("unexpected comments content type")
        roots = (_MODERN + "}cmLst",)
        comment = ("modern:cmLst", "modern:cm")
    else:
        roots = tuple(uri + "}cmLst" for uri in _PRESENTATION)
        comment = ("p:cmLst", "p:cm")
    reply = (*comment, "modern:replyLst", "modern:reply")
    parent_paragraph = (*comment, "modern:txBody", "a:p")
    reply_paragraph = (*reply, "modern:txBody", "a:p")
    classic_text = (*comment, "p:text")
    marks: list[docwire.Mark] = []
    thread: list[_Comment] = []
    paragraph: _Comment | None = None

    def start(path: ElementPath, attrs: dict[str, str]) -> None:
        nonlocal paragraph
        if path == comment or (modern and path == reply):
            author = authors.get(attrs.get("authorId", ""))
            date = attrs.get("created" if modern else "dt")
            thread.append(_Comment(author, _line(date) if date else None))
        elif modern and path == parent_paragraph:
            paragraph = thread[0]
        elif modern and path == reply_paragraph:
            paragraph = thread[-1]
        elif paragraph is not None and path[-1] == "a:br":
            paragraph.runs.append("\n")

    def characters(path: ElementPath, value: str) -> None:
        if not modern and path == classic_text:
            thread[0].runs.append(value)
        elif paragraph is not None and _drawing_text(path):
            paragraph.runs.append(value)

    def end(path: ElementPath) -> None:
        nonlocal paragraph
        if path == comment:
            marks.extend(item.mark() for item in thread)
            thread.clear()
        elif paragraph is not None and path in (parent_paragraph, reply_paragraph):
            paragraph.runs.append("\n")
            paragraph = None

    _walk(package, part, roots, start=start, end=end, characters=characters)
    return marks


def _furniture(package: Package, layouts: list[str], writer: docwire.DocumentWriter) -> int:
    """Read each layout and its master at the first slide that uses it."""
    story = _ShapeStory(writer, "furniture")
    seen: set[str] = set()
    for layout in layouts:
        if layout.lower() in seen:
            continue
        seen.add(layout.lower())
        _shapes(package, layout, "sldLayout", story)
        links = package.relationships(layout, optional=True)
        master = related(links, "slideMaster", namespaces=_REL_NAMESPACES)
        if master is not None and master.lower() not in seen:
            seen.add(master.lower())
            _shapes(package, master, "sldMaster", story)
    return story.finish()


def _presentation(package: Package, writer: docwire.DocumentWriter) -> None:
    main = related(package.relationships(""), "officeDocument", namespaces=_REL_NAMESPACES)
    if main is None:
        raise PackageError("missing main presentation relationship")
    if package.content_type(main) not in _MAIN_TYPES:
        raise ReaderRefusal("unlisted")
    relationships = package.relationships(main, optional=True)
    first, slides = _slide_list(package, main, relationships)
    classic = _authors(package, related(relationships, "commentAuthors", namespaces=_REL_NAMESPACES), modern=False)
    modern = _authors(package, related(relationships, "authors", namespaces=(_MODERN_REL,)), modern=True)
    writer.write(docwire.Header(form="presentation", first_slide_number=first))
    blocks = 0
    layouts: list[str] = []
    for position, part in enumerate(slides, 1):
        slide = _ShapeStory(writer, "slide", position)
        _shapes(package, part, "sld", slide)
        blocks += slide.finish()
        links = package.relationships(part, optional=True)
        layout = related(links, "slideLayout", namespaces=_REL_NAMESPACES)
        if layout is not None:
            layouts.append(layout)
        notes = related(links, "notesSlide", namespaces=_REL_NAMESPACES)
        if notes is not None:
            page = _ShapeStory(writer, "notes", position)
            _shapes(package, notes, "notes", page)
            blocks += page.finish()
        marks: list[docwire.Mark] = []
        for rel in links.values():
            if rel.kind != "comments" or rel.namespace not in (*_REL_NAMESPACES, _MODERN_REL):
                continue
            if rel.target is None:
                raise PackageError("external comments part")
            threaded = rel.namespace == _MODERN_REL
            marks.extend(_comments(package, rel.target, modern if threaded else classic, modern=threaded))
        if marks:
            writer.write(docwire.Story("comments", position))
            writer.write(docwire.Block("paragraph", marks=tuple(marks)))
            writer.write(docwire.StoryEnd())
            blocks += 1
    blocks += _furniture(package, layouts, writer)
    if not blocks:
        raise ReaderRefusal("empty")
    writer.write(writer.closing())


def read_path(
    input_path: Path, output_path: Path, limits: Limits,
    *, ceiling_bytes: int = PRESENTATION_OUTPUT_BYTES,
) -> None:
    """Write the document wire, removing partial output on any refusal."""
    # The child enforces process limits. The wire writer charges each record.
    del limits
    try:
        with zipfile.ZipFile(input_path) as archive, output_path.open("wb") as output:
            _presentation(Package(archive), docwire.DocumentWriter(output, ceiling_bytes))
    except BaseException:
        output_path.unlink(missing_ok=True)
        raise
