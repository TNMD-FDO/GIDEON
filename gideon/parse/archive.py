"""Read a zip in directory order and carry accepted members one level."""

import bz2
import importlib
import lzma
import stat
import struct
import tempfile
import zipfile
import zlib
from collections.abc import Callable, Generator, Iterator
from contextlib import closing
from copy import copy
from itertools import chain
from pathlib import Path
from typing import BinaryIO, Final, Protocol, cast

from .allowlist import verdict_for
from .filetype import format_of
from .limits import MEMBER_SIZE_BYTES, LimitExceeded, Limits, ReaderRefusal
from .members import Budget, MemberWriter, valid_path

_BLOCK_BYTES: Final = 64 * 1024


class _Decompressor(Protocol):
    @property
    def eof(self) -> bool: ...

    @property
    def needs_input(self) -> bool: ...

    def decompress(self, data: bytes, max_length: int = -1) -> bytes: ...


def _zstandard() -> tuple[frozenset[int], tuple[type[Exception], ...], Callable[[], _Decompressor] | None]:
    """A runtime with the decoder reads Zstandard members; any other leaves them unsupported."""

    method = getattr(zipfile, "ZIP_ZSTANDARD", None)
    try:
        module = importlib.import_module("compression.zstd")
    except ImportError:
        return frozenset(), (), None
    error = getattr(module, "ZstdError", None)
    decompressor = getattr(module, "ZstdDecompressor", None)
    if (type(method) is not int or not (isinstance(error, type) and issubclass(error, Exception))
            or not callable(decompressor)):
        return frozenset(), (), None
    return frozenset({method}), (error,), cast(Callable[[], _Decompressor], decompressor)


_ZSTANDARD, _ZSTANDARD_ERRORS, _ZSTANDARD_DECOMPRESSOR = _zstandard()
# The methods the standard library inflates; any other is a member not read.
_METHODS: Final = frozenset({zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA}) | _ZSTANDARD
# The flag bit that says an LZMA member's stream ends with its end mark.
_LZMA_END_MARK: Final = 0x02
# The tag of the extra field that carries a member's name in UTF-8.
_UNICODE_PATH: Final = 0x7075
# A local header whose name is not the encoding it declares is a damaged member, not a damaged archive.
_DAMAGED: Final[tuple[type[Exception], ...]] = (
    zipfile.BadZipFile, zlib.error, lzma.LZMAError, EOFError, UnicodeDecodeError, *_ZSTANDARD_ERRORS,
)

# These fixed fields let the reader decide spanning and counts before the directory is opened.
_END: Final = struct.Struct("<4s4H2IH")
_LOCATOR: Final = struct.Struct("<4sIQI")
_END64: Final = struct.Struct("<4sQ2H2I4Q")
# A local header: mark, versions, flags, method, time, date, check value, sizes, and two lengths.
_LOCAL: Final = struct.Struct("<4s2B4HL2L2H")


def _entry_count(source: BinaryIO, size: int) -> int:
    """Read disk numbers first, since the library folds a split refusal into a bad zip."""

    if source.read(4) in (b"PK\x07\x08", b"PK00"):
        raise ReaderRefusal("split")
    # Only the end record and the longest possible comment need to fit in the tail.
    start = max(0, size - zipfile.ZIP_MAX_COMMENT - _END.size)
    source.seek(start)
    tail = source.read()
    index = tail.rfind(b"PK\x05\x06")
    if index < 0 or index + _END.size > len(tail):
        raise ReaderRefusal("damaged")
    _, disk, first_disk, here, total, _, _, comment = _END.unpack_from(tail, index)
    if disk or first_disk:
        raise ReaderRefusal("split")

    locator = start + index - _LOCATOR.size
    if locator >= 0:
        source.seek(locator)
        mark, record_disk, offset, disks = _LOCATOR.unpack(source.read(_LOCATOR.size))
        if mark == b"PK\x06\x07":
            if record_disk or disks > 1:
                raise ReaderRefusal("split")
            if disks != 1 or offset + _END64.size > locator:
                raise ReaderRefusal("damaged")
            source.seek(offset)
            here, total = _wide_counts(source, locator - offset, here, total)
    if index + _END.size + comment > len(tail) or here != total:
        raise ReaderRefusal("damaged")
    return total


def _wide_counts(source: BinaryIO, size: int, here: int, total: int) -> tuple[int, int]:
    """A saturated short count leaves the full count to the ZIP64 record."""

    mark, length, _, _, disk, first_disk, here64, total64, _, _ = _END64.unpack(source.read(_END64.size))
    # The length excludes the signature and the length field itself.
    if mark != b"PK\x06\x06" or length + struct.calcsize("<4sQ") != size:
        raise ReaderRefusal("damaged")
    if disk or first_disk:
        raise ReaderRefusal("split")
    if here not in {0xFFFF, here64} or total not in {0xFFFF, total64}:
        raise ReaderRefusal("damaged")
    return here64, total64


def _open(source: BinaryIO) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(source)
    except MemoryError:
        raise
    except Exception:  # noqa: BLE001 - directory decoding and format errors share one refusal.
        raise ReaderRefusal("damaged") from None


def read_path(input_path: Path, output_path: Path, limits: Limits) -> None:
    """Share the space left by the input between the wire and one scratch file."""

    size = input_path.stat().st_size
    ceiling = limits.scratch_bytes - size
    with input_path.open("rb") as source:
        count = _entry_count(source, size)
        with _open(source) as archive:
            entries = archive.infolist()
            # ZipFile adjusts header offsets for prepended data and can hide a joined archive.
            if len(entries) != count or min((entry.header_offset for entry in entries), default=0) != 0:
                raise ReaderRefusal("damaged")
            files = sum(not entry.is_dir() for entry in entries)
            if not files:
                raise ReaderRefusal("empty")
            if files > limits.member_count:
                raise LimitExceeded("members")
            _write(archive, output_path, ceiling, limits)


def _data_start(archive: zipfile.ZipFile, entry: zipfile.ZipInfo) -> int:
    """Where the member's stored bytes begin, read after the library opened it under its own method.

    From CPython 3.14.11 (gh-161945) the library also refuses a local method that differs
    from the directory's. The same test is made here, so the reason never depends on the
    runtime's patch level.
    """

    if archive.fp is None:
        raise ValueError("the archive is closed")
    archive.fp.seek(entry.header_offset)
    header = archive.fp.read(_LOCAL.size)
    if len(header) != _LOCAL.size:
        raise EOFError
    _, _, _, _, method, _, _, _, _, _, name_length, extra_length = _LOCAL.unpack(header)
    if method != entry.compress_type:
        raise zipfile.BadZipFile
    return entry.header_offset + _LOCAL.size + name_length + extra_length


def _raw(archive: zipfile.ZipFile, entry: zipfile.ZipInfo) -> Iterator[bytes]:
    """The member's stored bytes, unchecked, from the offset its checked local header gives."""

    # Opening under the member's own method runs the library's header checks; nothing is decoded.
    archive.open(entry).close()
    offset = _data_start(archive, entry)
    left = entry.compress_size
    while left > 0:
        if archive.fp is None:
            raise ValueError("the archive is closed")
        archive.fp.seek(offset)
        block = archive.fp.read(min(left, _BLOCK_BYTES))
        if not block:
            raise EOFError
        offset += len(block)
        left -= len(block)
        yield block


def _lzma(raw: Iterator[bytes]) -> tuple[_Decompressor, bytes]:
    """Open the zip's own LZMA header: a version, the properties' length, then the properties."""

    head = b""
    for block in raw:
        head += block
        if len(head) >= 4 and len(head) >= 4 + int.from_bytes(head[2:4], "little"):
            break
    if len(head) < 4:
        raise EOFError
    length = int.from_bytes(head[2:4], "little")
    properties = head[4:4 + length]
    if len(properties) != 5:
        raise lzma.LZMAError
    pb, rest = divmod(properties[0], 45)
    lp, lc = divmod(rest, 9)
    filters = [{"id": lzma.FILTER_LZMA1, "dict_size": int.from_bytes(properties[1:], "little"),
                "lc": lc, "lp": lp, "pb": pb}]
    return lzma.LZMADecompressor(lzma.FORMAT_RAW, filters=filters), head[4 + length:]


def _stepped(raw: Iterator[bytes], decompressor: _Decompressor, *, marked: bool = True) -> Iterator[bytes]:
    """Never decode more than one block per call, so a bound is checked before the next.

    A stream with no end mark ends with its stored bytes, its length and check value then deciding.
    """

    for data in raw:
        while not decompressor.eof:
            block = decompressor.decompress(data, _BLOCK_BYTES)
            data = b""
            if block:
                yield block
            if decompressor.needs_input:
                break
        if decompressor.eof:
            return
    if marked and not decompressor.eof:
        raise EOFError


def _decoded(archive: zipfile.ZipFile, entry: zipfile.ZipInfo) -> Generator[bytes]:
    if entry.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        # The library bounds these two per read. It clips output to file_size, so one extra
        # byte is left to detect an overrun, and the CRC is checked after the bounds.
        probe = copy(entry)
        probe.file_size = MEMBER_SIZE_BYTES + 1
        del probe.CRC
        with archive.open(probe) as source:
            _data_start(archive, entry)
            while block := source.read(_BLOCK_BYTES):
                yield block
        return
    # The library decodes these whole per read, so their stored bytes are decoded here.
    raw = _raw(archive, entry)
    marked = True
    if entry.compress_type == zipfile.ZIP_LZMA:
        decompressor, rest = _lzma(raw)
        raw = chain((rest,), raw)
        marked = bool(entry.flag_bits & _LZMA_END_MARK)
    elif entry.compress_type == zipfile.ZIP_BZIP2:
        decompressor = bz2.BZ2Decompressor()
    elif _ZSTANDARD_DECOMPRESSOR is not None:
        decompressor = _ZSTANDARD_DECOMPRESSOR()
    else:
        raise NotImplementedError
    yield from _stepped(raw, decompressor, marked=marked)


def _inflate(archive: zipfile.ZipFile, entry: zipfile.ZipInfo, scratch: BinaryIO,
             budget: Budget, limits: Limits) -> str | None:
    mode = stat.S_IFMT(entry.external_attr >> 16)
    if mode not in {0, stat.S_IFREG}:
        return "unsupported"
    if entry.compress_type not in _METHODS:
        return "unsupported"
    if entry.flag_bits & 1:
        return "encrypted"

    crc = 0
    ratio_limit = max(limits.member_ratio_floor_bytes, limits.member_ratio * entry.compress_size)
    try:
        with closing(_decoded(archive, entry)) as blocks:
            for block in blocks:
                size = scratch.tell() + len(block)
                if size > MEMBER_SIZE_BYTES:
                    return "too-large"
                if size > ratio_limit:
                    return "ratio"
                budget.check(size)
                crc = zlib.crc32(block, crc)
                scratch.write(block)
    except _DAMAGED:
        return "damaged"
    except NotImplementedError:
        return "unsupported"
    except OSError as error:
        # BZ2 reports invalid data without an errno. Filesystem errors belong to the job.
        if entry.compress_type == zipfile.ZIP_BZIP2 and error.errno is None:
            return "damaged"
        raise
    return None if scratch.tell() == entry.file_size and crc == entry.CRC else "damaged"


def _whole_name(entry: zipfile.ZipInfo) -> bool:
    """The library cuts a UTF-8 name field at a NUL, so a field holding one names no path."""

    extra = entry.extra
    while len(extra) >= 4:
        tag, size = struct.unpack_from("<HH", extra)
        if tag == _UNICODE_PATH and b"\x00" in extra[9:4 + size]:
            return False
        extra = extra[4 + size:]
    return True


def _write(archive: zipfile.ZipFile, output_path: Path, ceiling: int, limits: Limits) -> None:
    directories = 0
    with (
        output_path.open("wb") as output,
        tempfile.NamedTemporaryFile(dir=output_path.parent) as temporary,
    ):
        scratch = cast(BinaryIO, temporary)
        scratch_path = Path(temporary.name)
        writer = MemberWriter(output, ceiling)
        for entry in archive.infolist():
            if entry.is_dir():
                directories += 1
                continue
            # The library cuts filename at a NUL, so the original spelling is checked too,
            # and filename alone carries a Unicode path field's name.
            path = entry.filename
            if not (valid_path(entry.orig_filename) and valid_path(path) and _whole_name(entry)):
                writer.refuse(None, "path")
                continue
            reason = _inflate(archive, entry, scratch, writer.budget, limits)
            if reason is None:
                scratch.flush()
                try:
                    verdict = verdict_for(format_of(scratch_path))
                except ReaderRefusal as refusal:
                    verdict = refusal.reason
                if isinstance(verdict, str):
                    reason = verdict
                else:
                    writer.carry(path, verdict.key, scratch)
            if reason is not None:
                writer.refuse(path, reason, scratch.tell())
            scratch.seek(0)
            scratch.truncate()
        writer.finish(directories)
