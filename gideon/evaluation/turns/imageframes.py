"""Transport browser PNGs between the privileged harness and a session.

The binary stream reserves lines starting with GIDEON-IMAGE. A begin row
carries a basename, raw size and lowercase SHA-256. Standard padded base64
fills 76 columns except on the last line. An end row repeats the name.
The final done row carries the number of images and the producer's exit code.
"""

import base64
import binascii
import hashlib
import os
import re
import stat
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Final

# exempt: a development tool's transport bound, never a product figure.
MAX_IMAGE_BYTES: Final = 16 * 1024 * 1024
# exempt: a development tool's transport bound, never a product figure.
MAX_RUN_BYTES: Final = 128 * 1024 * 1024
_PNG: Final = b"\x89PNG\r\n\x1a\n"
_PREFIX: Final = b"GIDEON-IMAGE"
_WIDTH: Final = 76
_CHUNK: Final = _WIDTH // 4 * 3
# A case id, optionally followed by the repetition and session from run._row_name.
_NAME: Final = re.compile(rb"[A-Za-z0-9_.-]+(?:#[0-9]+)?(?:@[0-9]+)?\.png")
_HEADER: Final = re.compile(rb"(\S+) ([0-9]{1,10}) ([0-9a-f]{64})")
_DONE: Final = re.compile(rb"([0-9]{1,10}) ([0-9]{1,3})")


class FrameError(ValueError):
    """A refusal safe to print without quoting any input bytes."""


@dataclass(frozen=True, slots=True)
class ImageRow:
    name: str
    size: int
    sha256: str


def _valid_name(name: bytes) -> bool:
    return len(name) <= 255 and _NAME.fullmatch(name) is not None


def _read_file(path: Path, remaining: int) -> bytes:
    # A driver may supply image bytes. Never frame a link or wait on a pipe.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise FrameError("image is not a regular file")
        data = stream.read(min(MAX_IMAGE_BYTES, remaining) + 1)
    if len(data) > MAX_IMAGE_BYTES:
        raise FrameError("image exceeds the per-image limit")
    if len(data) > remaining:
        raise FrameError("images exceed the run limit")
    if not data.startswith(_PNG):
        raise FrameError("invalid PNG signature")
    return data


def write_images(paths: Iterable[Path], exit_code: int, output: BinaryIO) -> None:
    """Check the whole batch before emitting frames and the final status."""
    if type(exit_code) is not int or not 0 <= exit_code <= 255:
        raise FrameError("invalid producer exit code")
    images: dict[str, bytes] = {}
    remaining = MAX_RUN_BYTES
    for path in paths:
        if not _valid_name(os.fsencode(path.name)):
            raise FrameError("invalid image name")
        if path.name in images:
            raise FrameError("duplicate image name")
        data = _read_file(path, remaining)
        images[path.name] = data
        remaining -= len(data)

    for name, data in images.items():
        row = ImageRow(name, len(data), hashlib.sha256(data).hexdigest())
        output.write(_PREFIX + f" begin {row.name} {row.size} {row.sha256}\n".encode("ascii"))
        for start in range(0, row.size, _CHUNK):
            output.write(base64.b64encode(data[start:start + _CHUNK]) + b"\n")
        output.write(_PREFIX + f" end {row.name}\n".encode("ascii"))
    output.write(_PREFIX + f" done {len(images)} {exit_code}\n".encode("ascii"))
    output.flush()


@dataclass(slots=True)
class _Frame:
    row: ImageRow | None
    data: bytearray = field(default_factory=bytearray)
    last_line: bool = False

    def append(self, line: bytes, remaining: int) -> int:
        if self.row is None:
            return 0
        if self.last_line or not line or len(line) > _WIDTH:
            raise FrameError("incorrect base64 line width")
        try:
            chunk = base64.b64decode(line, validate=True)
        except binascii.Error as exc:
            raise FrameError("invalid base64") from exc
        if base64.b64encode(chunk) != line:
            raise FrameError("noncanonical base64")
        self.last_line = len(line) < _WIDTH or line.endswith(b"=")
        if len(self.data) + len(chunk) > MAX_IMAGE_BYTES:
            raise FrameError("image exceeds the per-image limit")
        if len(chunk) > remaining:
            raise FrameError("images exceed the run limit")
        self.data.extend(chunk)
        return len(chunk)

    def findings(self) -> list[str]:
        if self.row is None:
            return []
        errors = []
        if len(self.data) != self.row.size:
            errors.append("image byte count mismatch")
        if hashlib.sha256(self.data).hexdigest() != self.row.sha256:
            errors.append("image SHA-256 mismatch")
        if not self.data.startswith(_PNG):
            errors.append("invalid PNG signature")
        return errors


def read_images(source: BinaryIO, output: BinaryIO, directory: Path) -> int:
    """Validate a complete run before creating the destination or any image."""
    errors: set[str] = set()
    if directory.exists() or directory.is_symlink():
        errors.add("destination already exists")
    images: dict[str, bytearray] = {}
    active: _Frame | None = None
    status = None
    count = declared = received = 0
    while raw := source.readline(512):
        if status is not None:
            errors.add("data after producer closing line")
        # Bound the allocation even for a corrupt line without a newline.
        # Every control row fits a basename, two counts and a digest.
        control = raw.startswith(_PREFIX + b" ")
        if active is None and not control:
            output.write(raw)
            while not raw.endswith(b"\n"):
                raw = source.readline(512)
                if not raw:
                    break
                output.write(raw)
            output.flush()
            continue
        if not control:
            assert active is not None
            if not raw.endswith(b"\n"):
                errors.add("incomplete base64 line")
            try:
                received += active.append(raw.removesuffix(b"\n"), MAX_RUN_BYTES - received)
            except FrameError as exc:
                errors.add(str(exc))
            continue

        if not raw.endswith(b"\n"):
            errors.add("incomplete control line")
        line = raw.removesuffix(b"\n")
        if line.startswith(_PREFIX + b" end "):
            if active is None:
                errors.add("unexpected image close")
            else:
                if active.row and line != _PREFIX + b" end " + active.row.name.encode("ascii"):
                    errors.add("image closing name mismatch")
                findings = active.findings()
                errors.update(findings)
                if active.row and not findings:
                    images[active.row.name] = active.data
                active = None
            continue

        if active is not None:
            errors.add("unclosed image frame")
            errors.update(active.findings())
            active = None
        if line.startswith(_PREFIX + b" begin "):
            count += 1
            active = _Frame(None)  # Keep a malformed frame out of the ordinary rows.
            header = _HEADER.fullmatch(line.removeprefix(_PREFIX + b" begin "))
            if header is None:
                errors.add("malformed image header")
                continue
            name, size, digest = header.groups()
            declared += int(size)
            if int(size) > MAX_IMAGE_BYTES:
                errors.add("image exceeds the per-image limit")
            if declared > MAX_RUN_BYTES:
                errors.add("images exceed the run limit")
            if not _valid_name(name):
                errors.add("invalid image name")
                continue
            row = ImageRow(name.decode("ascii"), int(size), digest.decode("ascii"))
            if row.name in images:
                errors.add("duplicate image name")
            active = _Frame(row)
        elif line.startswith(_PREFIX + b" done "):
            closing = _DONE.fullmatch(line.removeprefix(_PREFIX + b" done "))
            if closing is None or int(closing[2]) > 255 or not raw.endswith(b"\n"):
                errors.add("malformed producer closing line")
                continue
            if int(closing[1]) != count:
                errors.add("frame count mismatch")
            status = int(closing[2])
        else:
            errors.add("malformed image control line")

    if active is not None:
        errors.add("unclosed image frame")
        errors.update(active.findings())
    if status is None:
        errors.add("producer did not finish")
    if errors:
        raise FrameError("; ".join(sorted(errors)))
    assert status is not None
    directory.mkdir(mode=0o700)
    for name, data in images.items():
        with (directory / name).open("xb") as target:
            target.write(data)
    return status
