"""The versioned member wire between a container reader and the upload worker."""

import json
import ntpath
import unicodedata
from collections import Counter
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from typing import BinaryIO, ClassVar, Final

from .allowlist import ACCEPTED_TYPES, REFUSAL_REASONS
from .limits import LimitExceeded

MEMBER_WIRE_VERSION: Final = 1
# exempt: a mechanical bound on the characters in one path.
MAX_PATH_CHARS: Final = 4096
# A non-BMP character takes up to two escaped UTF-16 units in JSON.
_LINE_BYTES: Final = 12 * MAX_PATH_CHARS + 1024
_BLOCK_BYTES: Final = 64 * 1024

_WIRE_REASONS: Final = REFUSAL_REASONS | {"path", "ratio", "too-large", "damaged", "unsupported"}
MEMBER_REASONS: Final = _WIRE_REASONS | {"nesting", "room"}


class MemberError(ValueError):
    """The member wire could not be split."""


@dataclass(frozen=True, slots=True)
class Header:
    kind: ClassVar[str] = "header"
    version: int = MEMBER_WIRE_VERSION


@dataclass(frozen=True, slots=True)
class Member:
    kind: ClassVar[str] = "member"
    position: int
    path: str | None = field(default=None, repr=False)
    key: str | None = None
    length: int | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class Closing:
    kind: ClassVar[str] = "closing"
    carried: int
    refused: dict[str, int]
    directories: int


def valid_path(path: str) -> bool:
    """Keep the decoded spelling, treating either slash as a separator."""

    return (
        0 < len(path) <= MAX_PATH_CHARS
        and not path.startswith(("/", "\\"))
        and not ntpath.splitdrive(path)[0]
        and ".." not in path.replace("\\", "/").split("/")
        and all(unicodedata.category(char) not in {"Cc", "Cs", "Zl", "Zp"} for char in path)
    )


@dataclass(slots=True)
class Budget:
    """Scratch space left after the input, shared by the wire and one inflated member."""

    ceiling_bytes: int
    wire_bytes: int = 0

    def check(self, scratch_bytes: int) -> None:
        """Check the member's total size including the next block before writing it."""

        if self.wire_bytes + scratch_bytes > self.ceiling_bytes:
            raise LimitExceeded("written")


class MemberWriter:
    """Write the header, members in order, and the final counts."""

    def __init__(self, output: BinaryIO, ceiling_bytes: int) -> None:
        self._output = output
        self.budget = Budget(ceiling_bytes)
        self._carried = 0
        self._refused: Counter[str] = Counter()
        self._position = 0
        self._line(Header())

    def _write(self, block: bytes, scratch_bytes: int) -> None:
        self.budget.check(scratch_bytes + len(block))
        self._output.write(block)
        self.budget.wire_bytes += len(block)

    def _line(self, record: Header | Member | Closing, scratch_bytes: int = 0) -> None:
        fields = {key: value for key, value in asdict(record).items() if value is not None}
        line = json.dumps({"kind": record.kind, **fields}, separators=(",", ":"))
        self._write((line + "\n").encode("ascii"), scratch_bytes)

    def carry(self, path: str, key: str, scratch: BinaryIO) -> None:
        if not valid_path(path) or key not in ACCEPTED_TYPES:
            raise ValueError
        length = scratch.seek(0, 2)
        scratch.seek(0)
        self._line(Member(self._position, path, key, length), length)
        for block in _blocks(scratch, length):
            self._write(block, length)
        self._carried += 1
        self._position += 1

    def refuse(self, path: str | None, reason: str, scratch_bytes: int = 0) -> None:
        if reason not in _WIRE_REASONS:
            raise ValueError
        if reason == "path":
            path = None
        elif path is None or not valid_path(path):
            raise ValueError
        self._line(Member(self._position, path, reason=reason), scratch_bytes)
        self._refused[reason] += 1
        self._position += 1

    def finish(self, directories: int) -> None:
        self._line(Closing(self._carried, dict(self._refused), directories))


def _blocks(source: BinaryIO, remaining: int) -> Iterator[bytes]:
    while remaining:
        block = source.read(min(remaining, _BLOCK_BYTES))
        if not block:
            raise MemberError
        remaining -= len(block)
        yield block


def _natural(value: object) -> bool:
    return type(value) is int and value >= 0


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise MemberError
    return fields


def _record(source: BinaryIO) -> Header | Member | Closing:
    line = source.readline(_LINE_BYTES)
    if not line.endswith(b"\n"):
        raise MemberError
    try:
        data = json.loads(line.decode("utf-8"), object_pairs_hook=_unique)
        kind = data.pop("kind")
        if kind == Header.kind and data.keys() == {"version"}:
            return Header(**data)
        if kind == Closing.kind:
            return Closing(**data)
        if kind == Member.kind:
            if "reason" not in data:
                expected = {"position", "path", "key", "length"}
            elif data["reason"] == "path":
                expected = {"position", "reason"}
            else:
                expected = {"position", "path", "reason"}
            if data.keys() == expected:
                return Member(**data)
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        raise MemberError from None
    raise MemberError


def _check_closing(closing: Closing, carried: int, refused: Counter[str]) -> None:
    if not (
        _natural(closing.directories)
        and _natural(closing.carried) and closing.carried == carried
        and isinstance(closing.refused, dict) and closing.refused == dict(refused)
        and all(_natural(count) for count in closing.refused.values())
    ):
        raise MemberError


class Splitter:
    """Yield each member with its blocks; counts are final at exhaustion."""

    def __init__(self, source: BinaryIO, size_limit_bytes: int) -> None:
        self._source = source
        self._size_limit_bytes = size_limit_bytes
        self.closing: Closing | None = None

    def __iter__(self) -> Iterator[tuple[Member, Iterator[bytes]]]:
        header = _record(self._source)
        if not isinstance(header, Header) or type(header.version) is not int or header != Header():
            raise MemberError
        carried = 0
        refused: Counter[str] = Counter()
        position = 0
        while True:
            record = _record(self._source)
            if isinstance(record, Closing):
                _check_closing(record, carried, refused)
                if self._source.read(1):
                    raise MemberError
                self.closing = record
                return
            if not (
                isinstance(record, Member)
                and _natural(record.position) and record.position == position
            ):
                raise MemberError
            position += 1
            if record.reason != "path" and not (
                isinstance(record.path, str) and valid_path(record.path)
            ):
                raise MemberError
            if record.reason is not None:
                if not isinstance(record.reason, str) or record.reason not in _WIRE_REASONS:
                    raise MemberError
                refused[record.reason] += 1
                yield record, iter(())
                continue
            if not (
                isinstance(record.key, str) and record.key in ACCEPTED_TYPES
                and type(record.length) is int and 0 <= record.length <= self._size_limit_bytes
            ):
                raise MemberError
            carried += 1
            blocks = _blocks(self._source, record.length)
            yield record, blocks
            # A member the caller does not keep is passed over, never read as lines.
            for _ in blocks:
                pass
