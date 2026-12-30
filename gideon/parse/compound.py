"""Bounded compound-file directory and root stream reads on an open file."""

from __future__ import annotations

import struct
from array import array
from collections.abc import Iterator
from dataclasses import dataclass
from typing import BinaryIO

# exempt: the compound-file format's header values, allocation markers and directory entry size.
_SIGNATURE = bytes.fromhex("d0cf11e0a1b11ae1")
_FREE = 0xFFFFFFFF
_END = 0xFFFFFFFE
_CUTOFF = 4096
_MINI_SIZE = 64
_ENTRY_SIZE = 128


class CompoundError(Exception):
    """The requested structure or range cannot be read."""


@dataclass(frozen=True, slots=True)
class Child:
    name: str
    storage: bool
    start: int
    size: int


def _word(data: bytes, offset: int) -> int:
    return struct.unpack_from("<I", data, offset)[0]


def _name(entry: bytes) -> str:
    length = struct.unpack_from("<H", entry, 64)[0]
    if not 4 <= length <= 64 or length % 2 or entry[length - 2 : length] != b"\0\0":
        raise CompoundError
    # CFB compares individual UTF-16 units. Full Unicode expansions would
    # merge distinct names, and decoding unpaired surrogates can leak bytes.
    name = "".join(chr(unit) for (unit,) in struct.iter_unpack("<H", entry[: length - 2]))
    if "\0" in name:
        raise CompoundError
    return name


def _key(name: str) -> str:
    units = []
    for char in name:
        upper = char.upper()
        units.append(upper if len(upper) == 1 else char)
    return "".join(units)


class _Pages:
    """Index a regular chain lazily for out-of-order mini sector lookups."""

    def __init__(self, chain: Iterator[int]) -> None:
        self._chain = chain
        self._pages = array("I")

    def __getitem__(self, index: int) -> int:
        while len(self._pages) <= index:
            sector = next(self._chain, None)
            if sector is None:
                raise CompoundError
            self._pages.append(sector)
        return self._pages[index]


class Compound:
    """Root children keyed by uppercase name, with the source kept by the caller."""

    def __init__(self, source: BinaryIO) -> None:
        self._source = source
        self._length = source.seek(0, 2)
        header = self._read(0, 512)
        version, order, shift, mini_shift = struct.unpack_from("<4H", header, 26)
        if (
            header[:8] != _SIGNATURE
            or order != 0xFFFE
            or {3: 9, 4: 12}.get(version) != shift
            or mini_shift != 6
            or _word(header, 56) != _CUTOFF
        ):
            raise CompoundError
        self._sector_size = 1 << shift
        self._count = (self._length - 1) // self._sector_size
        if self._length < 3 * self._sector_size or any(
            _word(header, offset) > self._count for offset in (44, 64, 72)
        ):
            raise CompoundError
        self._fat = self._locations(header)
        directory = array("I", self._chain(_word(header, 48)))
        root = self._entry(directory, 0)
        if root[66] != 5:
            raise CompoundError
        self.class_id = root[80:96]
        self._mini_fat = _Pages(self._chain(_word(header, 60)))
        self._mini_fat_count = _word(header, 64)
        self._mini_stream = _Pages(self._chain(_word(root, 116)))
        root_size = struct.unpack_from("<Q" if version == 4 else "<I", root, 120)[0]
        self._capacity = min(root_size, self._count * self._sector_size) // _MINI_SIZE
        self.children: dict[str, Child] = {}
        pending = [_word(root, 76)]
        visited: set[int] = set()
        while pending:
            index = pending.pop()
            if index == _FREE:
                continue
            if index in visited:
                raise CompoundError
            visited.add(index)
            entry = self._entry(directory, index)
            name = _name(entry)
            key = _key(name)
            if entry[66] not in (1, 2) or key in self.children:
                raise CompoundError
            size = struct.unpack_from("<Q" if version == 4 else "<I", entry, 120)[0]
            self.children[key] = Child(name, entry[66] == 1, _word(entry, 116), size)
            pending.extend(struct.unpack_from("<II", entry, 68))

    def _read(self, offset: int, length: int) -> bytes:
        if offset < 0 or offset + length > self._length:
            raise CompoundError
        self._source.seek(offset)
        data = self._source.read(length)
        if len(data) != length:
            raise CompoundError
        return data

    def _sector(self, number: int) -> int:
        if not 0 <= number < self._count or number > 0xFFFFFFFA:
            raise CompoundError
        return (number + 1) * self._sector_size

    def _locations(self, header: bytes) -> array[int]:
        """Follow the DIFAT for its stated count of sectors, checking each location once."""
        locations = array("I")
        seen: set[int] = set()
        block = header[76:]
        next_sector = _word(header, 68)
        # The count bounds the walk. Writers end the last sector's link with
        # end of chain or free; any other value claims a sector the count denies.
        for remaining in range(_word(header, 72), -1, -1):
            for (sector,) in struct.iter_unpack("<I", block):
                if sector == _FREE:
                    continue
                self._sector(sector)
                if sector in seen:
                    raise CompoundError
                seen.add(sector)
                locations.append(sector)
            if not remaining:
                break
            if next_sector in seen:
                raise CompoundError
            seen.add(next_sector)
            start = self._sector(next_sector)
            available = min(self._sector_size, self._length - start)
            # Only the final page can omit its unused slots and end marker.
            block = self._read(start, min(available - available % 4, self._sector_size - 4))
            next_sector = _FREE
            if available == self._sector_size:
                next_sector = _word(self._read(start + self._sector_size - 4, 4), 0)
                if remaining == 1 and next_sector not in (_END, _FREE):
                    raise CompoundError
        if len(locations) != _word(header, 44):
            raise CompoundError
        return locations

    def _next(self, sector: int) -> int:
        page, index = divmod(sector, self._sector_size // 4)
        if page >= len(self._fat):
            raise CompoundError
        return _word(self._read(self._sector(self._fat[page]) + index * 4, 4), 0)

    def _chain(self, sector: int) -> Iterator[int]:
        visited: set[int] = set()
        while sector != _END:
            self._sector(sector)
            if sector in visited:
                raise CompoundError
            visited.add(sector)
            yield sector
            sector = self._next(sector)

    def _entry(self, directory: array[int], index: int) -> bytes:
        page, offset = divmod(index * _ENTRY_SIZE, self._sector_size)
        if page >= len(directory):
            raise CompoundError
        return self._read(self._sector(directory[page]) + offset, _ENTRY_SIZE)

    def _mini_offsets(self, sector: int) -> Iterator[int]:
        visited: set[int] = set()
        while sector != _END:
            if not 0 <= sector < self._capacity or sector in visited:
                raise CompoundError
            visited.add(sector)
            page, within = divmod(sector * _MINI_SIZE, self._sector_size)
            yield self._sector(self._mini_stream[page]) + within
            page, within = divmod(sector * 4, self._sector_size)
            if page >= self._mini_fat_count:
                raise CompoundError
            sector = _word(self._read(self._sector(self._mini_fat[page]) + within, 4), 0)

    def reader(self, child: Child) -> StreamReader:
        """Start a single forward walk at the beginning of a root stream."""
        if child.storage:
            raise CompoundError
        if child.size < _CUTOFF:
            return StreamReader(self, child.size, _MINI_SIZE, self._mini_offsets(child.start))
        offsets = (self._sector(sector) for sector in self._chain(child.start))
        return StreamReader(self, child.size, self._sector_size, offsets)

    def read(self, child: Child, offset: int, length: int) -> bytes:
        """Read exactly the requested range, following only the links it needs."""
        if offset < 0 or length < 0 or offset + length > child.size or child.storage:
            raise CompoundError
        if length == 0:
            return b""
        stream = self.reader(child)
        stream.skip(offset)
        return stream.read(length)


class StreamReader:
    """Forward reads and skips over the same chain, independent of source position."""

    def __init__(self, file: Compound, size: int, unit: int, offsets: Iterator[int]) -> None:
        self._file = file
        self.remaining = size
        self._unit = unit
        self._offsets = offsets
        self._within = unit
        self._start = 0

    def _advance(self, length: int, result: bytearray | None) -> None:
        if not 0 <= length <= self.remaining:
            raise CompoundError
        while length:
            if self._within == self._unit:
                start = next(self._offsets, None)
                if start is None:
                    raise CompoundError
                self._start = start
                self._within = 0
            take = min(length, self._unit - self._within)
            offset = self._start + self._within
            if result is not None:
                result.extend(self._file._read(offset, take))
            elif offset + take > self._file._length:
                raise CompoundError
            self._within += take
            self.remaining -= take
            length -= take

    def read(self, length: int) -> bytes:
        result = bytearray()
        self._advance(length, result)
        return bytes(result)

    def skip(self, length: int) -> None:
        self._advance(length, None)


def open(source: BinaryIO) -> Compound:
    """Walk a seekable source, leaving ownership with the caller."""
    return Compound(source)
