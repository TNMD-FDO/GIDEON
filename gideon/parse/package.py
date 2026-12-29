"""Walk Office Open XML package members, relationships and streamed XML parts."""

import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final
from urllib.parse import unquote, urlsplit
from xml.parsers import expat

# exempt: a bounded read from a member into the parser; nothing is sized from it.
XML_BLOCK_BYTES: Final = 64 * 1024
_ASCII_CASE: Final = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")

type ElementPath = tuple[str, ...]


class PackageError(ValueError):
    """A package or part has an invalid structure or value."""


def _doctype(*_args: object) -> None:
    raise PackageError("package XML contains a document type declaration")


def _target(source: str, target: str) -> str:
    """Resolve an internal part reference, refusing a traversal above the package root."""
    if "\\" in target or any(ord(character) < 32 for character in target):
        raise PackageError("invalid package relationship target")
    reference = urlsplit(target)
    if reference.scheme or reference.netloc or reference.query or reference.fragment or not reference.path:
        raise PackageError("invalid package relationship target")
    parts = [] if reference.path.startswith("/") else source.split("/")[:-1]
    for segment in reference.path.removeprefix("/").split("/"):
        decoded = unquote(segment, errors="strict")
        if "/" in decoded or "\\" in decoded or any(ord(character) < 32 for character in decoded):
            raise PackageError("invalid package relationship target")
        if decoded == "..":
            if not parts:
                raise PackageError("package relationship leaves the package")
            parts.pop()
        elif decoded == ".":
            continue
        elif not segment:
            raise PackageError("invalid package relationship target")
        else:
            parts.append(segment)
    if not parts:
        raise PackageError("invalid package relationship target")
    return "/".join(parts)


@dataclass(frozen=True, slots=True)
class Relationship:
    kind: str
    target: str | None
    namespace: str


class Package:
    def __init__(self, archive: zipfile.ZipFile) -> None:
        self.archive = archive
        self.members: dict[str, zipfile.ZipInfo] = {}
        for member in archive.infolist():
            name = member.filename.translate(_ASCII_CASE)
            if name in self.members:
                raise PackageError("duplicate package member name")
            self.members[name] = member

    def content_type(self, part: str) -> str | None:
        """Look up a part by its package-relative name, giving overrides precedence."""
        name = "/" + part.translate(_ASCII_CASE)
        _, dot, extension = name.rpartition("/")[2].rpartition(".")
        override = default = None

        def start(path: ElementPath, attrs: dict[str, str]) -> None:
            nonlocal override, default
            if path == ("Types", "Override") and attrs["PartName"].translate(_ASCII_CASE) == name:
                if override is not None:
                    raise PackageError("duplicate content type override")
                override = attrs["ContentType"]
            elif path == ("Types", "Default") and dot and attrs["Extension"].translate(_ASCII_CASE) == extension:
                if default is not None:
                    raise PackageError("duplicate content type default")
                default = attrs["ContentType"]

        self.xml("[Content_Types].xml", "Types", start=start)
        return override if override is not None else default

    def xml(
        self, part: str, root: str,
        *, start: Callable[[ElementPath, dict[str, str]], None] | None = None,
        end: Callable[[ElementPath], None] | None = None,
        characters: Callable[[ElementPath, str], None] | None = None,
    ) -> None:
        """Read paths of local names, retaining expanded attribute names."""
        self._stream(part, root, start, end, characters, None, expanded=False)

    def namespaced_xml(
        self, part: str, root: str | tuple[str, ...],
        *, start: Callable[[ElementPath, dict[str, str]], None] | None = None,
        end: Callable[[ElementPath], None] | None = None,
        characters: Callable[[ElementPath, str], None] | None = None,
        namespace: Callable[[str | None, str | None], None] | None = None,
    ) -> None:
        """Use Expat's URI}local names for the allowed roots and paths. Declarations precede
        their element, with None for the default prefix or a cleared binding.
        """
        self._stream(part, root, start, end, characters, namespace, expanded=True)

    def _stream(
        self, part: str, root: str | tuple[str, ...],
        start: Callable[[ElementPath, dict[str, str]], None] | None,
        end: Callable[[ElementPath], None] | None,
        characters: Callable[[ElementPath, str], None] | None,
        namespace: Callable[[str | None, str | None], None] | None,
        *, expanded: bool,
    ) -> None:
        member = self.members.get(part.translate(_ASCII_CASE))
        if member is None or member.is_dir():
            raise PackageError("package part missing")
        parser = expat.ParserCreate(namespace_separator="}")
        roots = (root,) if isinstance(root, str) else root
        path: list[str] = []

        def begin(name: str, attrs: dict[str, str]) -> None:
            if not expanded:
                name = name.rsplit("}", 1)[-1]
            if not path and name not in roots:
                raise PackageError("unexpected package part root")
            path.append(name)
            if start is not None:
                start(tuple(path), attrs)

        def finish(_name: str) -> None:
            if end is not None:
                end(tuple(path))
            path.pop()

        if namespace is not None:
            parser.StartNamespaceDeclHandler = namespace
        parser.StartElementHandler = begin
        parser.EndElementHandler = finish
        parser.StartDoctypeDeclHandler = _doctype
        if characters is not None:
            parser.CharacterDataHandler = lambda value: characters(tuple(path), value)
        with self.archive.open(member) as source:
            while block := source.read(XML_BLOCK_BYTES):
                parser.Parse(block, False)
            parser.Parse(b"", True)

    def relationships(self, source: str, *, optional: bool = False) -> dict[str, Relationship]:
        parent, _, name = source.rpartition("/")
        prefix = parent + "/" if parent else ""
        rels = f"{prefix}_rels/{name}.rels"
        if source and optional and rels.translate(_ASCII_CASE) not in self.members:
            return {}
        relationships: dict[str, Relationship] = {}

        def start(path: ElementPath, attrs: dict[str, str]) -> None:
            if path != ("Relationships", "Relationship"):
                return
            identifier = attrs["Id"]
            if identifier in relationships:
                raise PackageError("duplicate package relationship id")
            mode = attrs.get("TargetMode", "Internal")
            if mode not in ("Internal", "External"):
                raise PackageError("invalid package relationship mode")
            target = _target(source, attrs["Target"]) if mode == "Internal" else None
            namespace, _, kind = attrs["Type"].rpartition("/")
            relationships[identifier] = Relationship(kind, target, namespace)

        self.xml(rels, "Relationships", start=start)
        return relationships


def related(
    relationships: dict[str, Relationship], kind: str, *, namespaces: tuple[str, ...] | None = None,
) -> str | None:
    matches = [
        rel.target for rel in relationships.values()
        if rel.kind == kind and (namespaces is None or rel.namespace in namespaces)
    ]
    if len(matches) > 1 or matches == [None]:
        raise PackageError("invalid package part relationship")
    return matches[0] if matches else None
