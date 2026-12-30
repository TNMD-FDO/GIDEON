"""Invent compound files with editable header, directory and allocation links."""

from __future__ import annotations

import struct
from dataclasses import dataclass

FREE = 0xFFFFFFFF
END = 0xFFFFFFFE


@dataclass
class Entry:
    """A stream holds bytes, a storage holds a list of entries."""

    name: str
    contents: bytes | list[Entry]


class CompoundFile:
    """Directory ids run in input order, siblings linked to the right.

    Patch data directly with struct.pack_into, or slice it at any byte.
    Sector numbers start with the directory, then FAT, DIFAT and payload.
    """

    def __init__(
        self, children: list[Entry], *, version: int = 3, class_id: bytes = bytes(16)
    ) -> None:
        size = self.sector_size = {3: 512, 4: 4096}[version]
        words = size // 4
        entries = [Entry("Root Entry", children)]
        first: dict[int, int] = {}
        right: dict[int, int] = {}
        for index, entry in enumerate(entries):
            if isinstance(entry.contents, list) and entry.contents:
                first[index] = len(entries)
                for child in entry.contents:
                    if len(entries) > first[index]:
                        right[len(entries) - 1] = len(entries)
                    entries.append(child)

        # Pack small streams together. The root owns their regular-sector chain.
        mini = bytearray()
        mini_fat: list[int] = []
        starts: dict[int, int] = {}
        regular: dict[int, bytes] = {}
        for index, entry in enumerate(entries):
            content = entry.contents
            if isinstance(content, list) or not content:
                continue
            if len(content) >= 4096:
                regular[index] = content
            else:
                starts[index] = len(mini_fat)
                count = (len(content) + 63) // 64
                mini.extend(content.ljust(count * 64, b"\0"))
                mini_fat.extend(range(len(mini_fat) + 1, len(mini_fat) + count))
                mini_fat.append(END)
        if mini:
            regular[0] = bytes(mini)

        directory_count = (len(entries) * 128 + size - 1) // size
        mini_count = (len(mini_fat) + words - 1) // words
        payload = (
            directory_count
            + mini_count
            + sum((len(data) + size - 1) // size for data in regular.values())
        )
        # The allocation tables must also cover their own sectors.
        fat_count = difat_count = 0
        while fat_count * words < payload + fat_count + difat_count:
            fat_count = (payload + fat_count + difat_count + words - 1) // words
            difat_count = (max(0, fat_count - 109) + words - 2) // (words - 1)
        self.fat = range(directory_count, directory_count + fat_count)
        self.difat = range(self.fat.stop, self.fat.stop + difat_count)
        self.data = bytearray((1 + payload + fat_count + difat_count) * size)
        struct.pack_into(
            "<8s16x5H",
            self.data,
            0,
            bytes.fromhex("d0cf11e0a1b11ae1"),
            0x3E,
            version,
            0xFFFE,
            9 if version == 3 else 12,
            6,
        )
        struct.pack_into(
            "<III4xIIIII",
            self.data,
            40,
            directory_count if version == 4 else 0,
            fat_count,
            0,
            4096,
            self.difat.stop if mini_count else END,
            mini_count,
            self.difat.start if difat_count else END,
            difat_count,
        )
        self.data[76:512] = b"\xff" * 436
        for sector in self.difat:
            offset = self.sector(sector)
            self.data[offset : offset + size] = b"\xff" * size
            link = sector + 1 if sector + 1 in self.difat else END
            struct.pack_into("<I", self.data, offset + size - 4, link)
        for index, sector in enumerate(self.fat):
            if index < 109:
                position = 76 + 4 * index
            else:
                page, slot = divmod(index - 109, words - 1)
                position = self.sector(self.difat[page]) + 4 * slot
            struct.pack_into("<I", self.data, position, sector)

        links = [FREE] * (fat_count * words)
        for sector in self.fat:
            links[sector] = 0xFFFFFFFD
        for sector in self.difat:
            links[sector] = 0xFFFFFFFC

        def chain(start: int, count: int) -> None:
            links[start : start + count - 1] = range(start + 1, start + count)
            links[start + count - 1] = END

        chain(0, directory_count)
        cursor = self.difat.stop
        if mini_count:
            chain(cursor, mini_count)
            mini_fat.extend([FREE] * (mini_count * words - len(mini_fat)))
            struct.pack_into(f"<{len(mini_fat)}I", self.data, self.sector(cursor), *mini_fat)
            cursor += mini_count
        for index, data in regular.items():
            starts[index] = cursor
            offset = self.sector(cursor)
            self.data[offset : offset + len(data)] = data
            count = (len(data) + size - 1) // size
            chain(cursor, count)
            cursor += count
        struct.pack_into(f"<{len(links)}I", self.data, self.sector(self.fat.start), *links)

        for index, entry in enumerate(entries):
            name = entry.name.encode("utf-16-le") + b"\0\0"
            if len(name) > 64:
                raise ValueError
            storage = isinstance(entry.contents, list)
            kind = 5 if index == 0 else 1 if storage else 2
            length = len(mini) if index == 0 else 0 if storage else len(entry.contents)
            struct.pack_into(
                "<64sHBBIII16s20xIQ",
                self.data,
                self.entry(index),
                name,
                len(name),
                kind,
                1,
                FREE,
                right.get(index, FREE),
                first.get(index, FREE),
                class_id if index == 0 else bytes(16),
                starts.get(index, 0 if kind == 1 else END),
                length,
            )

    def sector(self, number: int) -> int:
        return (number + 1) * self.sector_size

    def entry(self, index: int) -> int:
        return self.sector(0) + index * 128

    def link(self, sector: int, successor: int) -> None:
        struct.pack_into("<I", self.data, self.sector(self.fat.start) + sector * 4, successor)


def sibling_loop() -> CompoundFile:
    file = CompoundFile([Entry("First", b""), Entry("Second", b"")])
    struct.pack_into("<I", file.data, file.entry(2) + 72, 1)
    return file


def many_siblings() -> CompoundFile:
    return CompoundFile([Entry(f"Invented {i}", b"") for i in range(5000)])


def word(*, identifier: int = 0xA5EC, flags: int = 0) -> Entry:
    """Invent a Word FIB at the start of a regular stream."""
    stream = bytearray(4096)
    struct.pack_into("<H8xH", stream, 0, identifier, flags)
    return Entry("WordDocument", bytes(stream))


def word_file(*, encrypted: bool = False) -> bytes:
    return bytes(CompoundFile([word(flags=0x0100 if encrypted else 0)]).data)


def record(kind: int, payload: bytes = b"") -> bytes:
    """A BIFF record with its declared payload length."""
    return struct.pack("<HH", kind, len(payload)) + payload


def workbook(*records: bytes, version: int = 0x0600, substream: int = 5) -> Entry:
    """Begin a BIFF globals stream, leaving the following records to the caller."""
    name = "Book" if version == 0x0500 else "Workbook"
    bof = record(0x0809, struct.pack("<HH", version, substream) + bytes(4 if version == 0x0500 else 12))
    return Entry(name, bof + b"".join(records))


def deck(
    *, length: int = 0x1C, token: int = 0xE391C05F, offset: int = 88,
    current_type: int = 0x0FF6, edit_type: int = 0x0FF5,
) -> list[Entry]:
    """A Current User pointing into an invented PowerPoint Document."""
    current = struct.pack("<HHIIII", 0, current_type, 12, 20, token, offset)
    edit = struct.pack("<HHI", 0, edit_type, length) + bytes(length)
    return [Entry("Current User", current), Entry("PowerPoint Document", bytes(88) + edit)]


def encrypted_package() -> list[Entry]:
    return [Entry("EncryptedPackage", b""), Entry("EncryptionInfo", b"")]
