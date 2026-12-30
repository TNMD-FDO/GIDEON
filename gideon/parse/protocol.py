"""Fixed-size framing for a file streamed over a Unix socket."""

import hashlib
import re
import struct
from dataclasses import astuple, dataclass
from enum import IntEnum
from typing import Final

from .limits import REASON_CODES

MAGIC: Final = b"GPRS"
# exempt: parse protocol identity.
VERSION: Final = 2
READER_KEY_BYTES: Final = 64
READER_KEY_PATTERN: Final = re.compile(rf"[a-z][a-z0-9_-]{{0,{READER_KEY_BYTES - 1}}}")
_HEADER: Final = struct.Struct(f"!4sBB{READER_KEY_BYTES}sQ")
_ANSWER: Final = struct.Struct("!B")
_RESPONSE: Final = struct.Struct("!BB8Q")
HEADER_SIZE: Final = _HEADER.size
ANSWER_SIZE: Final = _ANSWER.size
RESPONSE_SIZE: Final = _RESPONSE.size
DIGEST_SIZE: Final = hashlib.sha256().digest_size
_REASONS_BY_CODE: Final = {code: reason for reason, code in REASON_CODES.items()}


class Operation(IntEnum):
    PARSE = 1
    PING = 2


@dataclass(frozen=True)
class Header:
    operation: Operation
    reader: str
    input_length: int


@dataclass(frozen=True)
class Usage:
    wall_ms: int = 0
    cpu_ms: int = 0
    peak_resident_bytes: int = 0
    written_bytes: int = 0
    peak_scratch_bytes: int = 0
    peak_processes: int = 0
    peak_threads: int = 0


@dataclass(frozen=True)
class Response:
    reason: str | None
    usage: Usage
    output_length: int


def _validate_header(header: Header) -> None:
    if header.operation is Operation.PARSE:
        if READER_KEY_PATTERN.fullmatch(header.reader) is None:
            raise ValueError("invalid reader key")
    elif header.operation is Operation.PING:
        if header.reader or header.input_length != 0:
            raise ValueError("ping must carry no reader or input")
    else:
        raise ValueError("invalid parse operation")


def encode_header(header: Header) -> bytes:
    _validate_header(header)
    try:
        return _HEADER.pack(
            MAGIC,
            VERSION,
            header.operation,
            header.reader.encode("ascii"),
            header.input_length,
        )
    except struct.error:
        raise ValueError("invalid input length") from None


def decode_header(data: bytes) -> Header:
    try:
        magic, version, operation, reader, length = _HEADER.unpack(data)
        header = Header(
            Operation(operation), reader.rstrip(b"\0").decode("ascii"), length
        )
    except (struct.error, ValueError):
        raise ValueError("invalid parse header") from None
    if magic != MAGIC or version != VERSION:
        raise ValueError("invalid parse magic or version")
    _validate_header(header)
    return header


def _encode_reason(reason: str | None) -> int:
    if reason is None:
        return 0
    try:
        return REASON_CODES[reason]
    except KeyError:
        raise ValueError("unknown parse failure reason") from None


def _decode_reason(code: int) -> str | None:
    if code == 0:
        return None
    try:
        return _REASONS_BY_CODE[code]
    except KeyError:
        raise ValueError("unknown parse failure code") from None


def encode_answer(reason: str | None) -> bytes:
    """Encode go (also the complete answer to a ping) or a refusal."""

    return _ANSWER.pack(_encode_reason(reason))


def decode_answer(data: bytes) -> str | None:
    try:
        (code,) = _ANSWER.unpack(data)
    except struct.error:
        raise ValueError("invalid parse answer") from None
    return _decode_reason(code)


def encode_response(response: Response) -> bytes:
    """Encode the prefix before the streamed output and its SHA-256.

    A failure has zero output bytes and the SHA-256 of empty bytes.
    """

    code = _encode_reason(response.reason)
    if code and response.output_length != 0:
        raise ValueError("failed parse cannot carry output")
    try:
        return _RESPONSE.pack(
            int(code != 0), code, *astuple(response.usage), response.output_length
        )
    except struct.error:
        raise ValueError("invalid parse usage or output length") from None


def decode_response(data: bytes) -> Response:
    try:
        outcome, code, *figures, length = _RESPONSE.unpack(data)
    except struct.error:
        raise ValueError("invalid parse response") from None
    reason = _decode_reason(code)
    if outcome != int(code != 0):
        raise ValueError("parse outcome and reason disagree")
    if reason is not None and length != 0:
        raise ValueError("failed parse cannot carry output")
    return Response(reason, Usage(*figures), length)
