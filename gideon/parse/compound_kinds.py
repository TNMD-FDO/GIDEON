"""Identify compound formats by root children and their stream headers."""

import struct
from typing import BinaryIO

from . import compound


# exempt: MS-XLS BIFF record identifiers, versions and globals substream type.
def _workbook(reader: compound.StreamReader) -> str | None:
    record, length = struct.unpack("<HH", reader.read(4))
    if record != 0x0809:
        return None
    if length < 4:
        raise compound.CompoundError
    version, substream = struct.unpack("<HH", reader.read(4))
    if version not in (0x0500, 0x0600) or substream != 0x0005:
        return None
    reader.skip(length - 4)
    while reader.remaining:
        record, length = struct.unpack("<HH", reader.read(4))
        reader.skip(length)
        if record == 0x002F:  # FilePass
            return "ole-encrypted"
        if record == 0x000A:  # End of globals
            break
    return "ole-sheet"


# exempt: MS-PPT CurrentUserAtom and UserEditAtom headers and offsets.
def _deck(file: compound.Compound, current: compound.Child, document: compound.Child) -> str | None:
    reader = file.reader(current)
    _, record, _ = struct.unpack("<HHI", reader.read(8))
    if record != 0x0FF6:
        return None
    # The token at 12 is unreliable. Only the edit's optional reference decides.
    reader.skip(8)
    offset = int.from_bytes(reader.read(4), "little")
    _, record, length = struct.unpack("<HHI", file.read(document, offset, 8))
    if record != 0x0FF5 or offset + 8 + length > document.size:
        raise compound.CompoundError
    if length == 0x20:
        return "ole-encrypted"
    if length == 0x1C:
        return "ole-slides"
    raise compound.CompoundError


def kind_of(source: BinaryIO) -> str:
    """Apply the root rules in order, propagating incomplete walks to the caller."""
    file = compound.open(source)
    streams = {key: child for key, child in file.children.items() if not child.storage}
    storages = {key for key, child in file.children.items() if child.storage}
    if "ENCRYPTEDPACKAGE" in streams and (
        "ENCRYPTIONINFO" in streams or "\x06DATASPACES" in storages
    ):
        return "ooxml-encrypted"
    if "\x09DRMCONTENT" in streams:
        return "ole-encrypted"

    workbook = streams.get("WORKBOOK") or streams.get("BOOK")
    if workbook is not None and "WKSSSWORKBOOK" not in streams:
        kind = _workbook(file.reader(workbook))
        if kind is not None:
            return kind

    word = streams.get("WORDDOCUMENT")
    if word is not None:
        # exempt: Word 97 and 6/95 share the identifier's place and the encrypted flag in the word at byte 10.
        reader = file.reader(word)
        identifier = int.from_bytes(reader.read(2), "little")
        reader.skip(8)
        flags = int.from_bytes(reader.read(2), "little")
        if identifier in (0xA5EC, 0xA5DC):
            if flags & 0x0100:
                return "ole-encrypted"
            return "ole-word"

    current = streams.get("CURRENT USER")
    document = streams.get("POWERPOINT DOCUMENT")
    if current is not None and document is not None:
        kind = _deck(file, current, document)
        if kind is not None:
            return kind

    # exempt: Publisher, Visio and Project are named by the root names and object
    # types their own readers test. The leading spaces are part of the name.
    if "QUILL" in storages:
        return "ole-publisher"
    if "VISIODOCUMENT" in streams:
        return "ole-visio"
    if "\x01COMPOBJ" in streams and storages.intersection({"   1", "   19", "   112", "   114"}):
        return "ole-project"
    return "ole2"
