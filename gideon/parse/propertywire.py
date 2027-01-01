"""Document creation dates and authors shared by the parse child and upload worker."""

import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Final

PACKAGE_KIND: Final = "package-properties"
PDF_KIND: Final = "pdf-properties"
# exempt: display bound in Unicode code points.
AUTHOR_LIMIT: Final = 100
# exempt: unset document timestamps through this day are discarded.
DAY_FLOOR: Final = date(1980, 1, 1)
# exempt: a day without an instant can lead the upload's UTC day by one day.
_DAY_MARGIN: Final = timedelta(days=1)
# exempt: westernmost civil offset.
_MIN_OFFSET: Final = timedelta(hours=-12)
# exempt: easternmost civil offset.
_MAX_OFFSET: Final = timedelta(hours=14)
# exempt: property wire identity.
WIRE_VERSION: Final = 1
# exempt: two JSON surrogate escapes per code point plus fixed fields and framing.
MAX_WIRE_BYTES: Final = AUTHOR_LIMIT * 12 + 256

_PACKAGE = re.compile(
    r"(\d{4})-(\d\d)-(\d\d)"
    r"(?:T(\d\d):(\d\d)(?::(\d\d)(?:\.\d+)?)?(Z|[+-]\d\d:\d\d))?", re.ASCII
)
# A field stands only after every field before it, so a zone follows the seconds. The zone is
# Z or a sign, then optionally HH, an apostrophe, mm, and the closing apostrophe older writers add.
_PDF = re.compile(
    r"(?:D:)?(\d{4})(\d\d)(\d\d)"
    r"(?:(\d\d)(?:(\d\d)(?:(\d\d)([Z+-](?:\d\d(?:'(?:\d\d'?)?)?)?)?)?)?)?", re.ASCII
)


class PropertyWireError(ValueError):
    """The document properties wire is invalid."""


@dataclass(frozen=True, slots=True)
class Properties:
    day: date | None = field(repr=False)
    instant: datetime | None = field(repr=False)
    author: str | None = field(repr=False)


def _day(match: re.Match[str] | None) -> tuple[date, datetime | None] | None:
    if match is None:
        return None
    year, month, day, hour, minute, second, zone = match.groups()
    try:
        written = datetime(int(year), int(month), int(day), int(hour or 0),
                           int(minute or 0), int(second or 0), tzinfo=UTC)
        if written.date() <= DAY_FLOOR:
            return None
        if zone is None:
            return written.date(), None
        hours, minutes = int(zone[1:3] or 0), int(zone[4:6] or 0)
        if minutes >= 60 or (zone[0] == "Z" and (hours or minutes)):
            return None
        offset = timedelta(hours=hours, minutes=minutes)
        if zone[0] == "-":
            offset = -offset
        if not _MIN_OFFSET <= offset <= _MAX_OFFSET:
            return None
        return written.date(), written - offset
    except (ValueError, OverflowError):
        return None


def package_day(text: str) -> tuple[date, datetime | None] | None:
    """Read a W3CDTF day and, for a zoned time, its UTC instant."""
    return _day(_PACKAGE.fullmatch(text))


def pdf_day(text: str) -> tuple[date, datetime | None] | None:
    """Read a PDF creation day, allowing omitted trailing time fields."""
    return _day(_PDF.fullmatch(text))


def clean_author(text: str) -> str | None:
    """White space becomes spaces before controls and lone surrogates go, so a control between
    two spaces cannot leave a double space, and the result is its own cleaning."""
    spaced = "".join(" " if c.isspace() else c for c in unicodedata.normalize("NFC", text))
    printable = "".join(c for c in spaced if unicodedata.category(c) not in ("Cc", "Cs"))
    return " ".join(printable.split())[:AUTHOR_LIMIT].strip() or None


def at_upload(value: Properties, begun_at: datetime) -> Properties:
    """Keep the date only if the file could already have been created."""
    if value.instant is not None:
        if value.instant > begun_at:
            return Properties(None, None, value.author)
    elif value.day is not None and value.day - begun_at.astimezone(UTC).date() > _DAY_MARGIN:
        return Properties(None, None, value.author)
    return value


def _validate(kind: str, value: Properties) -> None:
    if kind not in (PACKAGE_KIND, PDF_KIND):
        raise PropertyWireError
    day, instant, author = value.day, value.instant, value.author
    if day is not None and (type(day) is not date or day <= DAY_FLOOR):
        raise PropertyWireError
    if instant is not None and (
        day is None or not isinstance(instant, datetime) or instant.tzinfo != UTC
        or instant.microsecond or abs(instant.date() - day) > _DAY_MARGIN
    ):
        raise PropertyWireError
    if author is not None and (
        not isinstance(author, str) or len(author) > AUTHOR_LIMIT
        or clean_author(author) != author
    ):
        raise PropertyWireError


def write_wire(kind: str, value: Properties) -> bytes:
    _validate(kind, value)
    record = {
        "kind": kind,
        "version": WIRE_VERSION,
        "day": value.day.isoformat() if value.day else None,
        "instant": value.instant.isoformat().removesuffix("+00:00") + "Z" if value.instant else None,
        "author": value.author,
    }
    return json.dumps(record).encode("ascii") + b"\n"


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise PropertyWireError
    return result


def read_wire(wire: bytes, kind: str) -> Properties:
    if len(wire) > MAX_WIRE_BYTES or not wire.endswith(b"\n") or wire.count(b"\n") != 1 or b"\r" in wire:
        raise PropertyWireError
    try:
        record = json.loads(wire.decode("utf-8"), object_pairs_hook=_unique)
        if not isinstance(record, dict) or record.keys() != {"kind", "version", "day", "instant", "author"}:
            raise PropertyWireError
        if record["kind"] != kind or type(record["version"]) is not int or record["version"] != WIRE_VERSION:
            raise PropertyWireError
        day = record["day"]
        instant = record["instant"]
        if day is not None and not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day):
            raise PropertyWireError
        if instant is not None and not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", instant):
            raise PropertyWireError
        value = Properties(
            date.fromisoformat(day) if day is not None else None,
            datetime.fromisoformat(instant) if instant is not None else None,
            record["author"],
        )
        _validate(kind, value)
        return value
    except (ValueError, TypeError, RecursionError):
        raise PropertyWireError from None
