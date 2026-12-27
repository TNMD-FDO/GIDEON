"""Format spreadsheet numbers, date serials and ISO date/time cells."""

import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext
from enum import Enum
from typing import Final

from . import sheet_formats

# exempt: the identity of the number-format classification rule.
DATE_FORMAT_RULE: Final = 1
# exempt: the built-in date/time format ids, including locale-specific ids.
_DATE_IDS: Final = frozenset((*range(14, 23), *range(27, 37), 45, 47, *range(50, 59), *range(71, 82)))
# exempt: the date-format rule's lexical predicates.
_IGNORED: Final = re.compile(r'"[^"]*"|\[(?!(?:hh?|mm?|ss?)\])[^\]]*\]', re.IGNORECASE)
_ELAPSED: Final = re.compile(r"(?<!\\)\[(?:hh?|mm?|ss?)\]", re.IGNORECASE)
_DATE_LETTER: Final = re.compile(r"(?<![_\\])[dmhys]", re.IGNORECASE)
# exempt: the stored number's lexical grammar and double-precision value space.
_NUMBER: Final = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_MAX_DOUBLE: Final = Decimal(2**1024 - 2**971)
# exempt: the conversion from days to milliseconds.
_DAY_MS: Final = 24 * 60 * 60 * 1000
# exempt: the ISO clock's lexical form, including basic and extended notation.
_ISO_CLOCK: Final = re.compile(
    r"T?(?:[01][0-9]|2[0-3])(?:(?::[0-5][0-9])(?::[0-5][0-9])?|[0-5][0-9](?:[0-5][0-9])?)?"
    r"(?:[.,][0-9]+)?(?:Z|[+-](?:[01][0-9]|2[0-3])(?::?[0-5][0-9])?)?"
)


class DateSystem(Enum):
    """The workbook-wide date system for a numeric serial."""

    COMPATIBILITY = "1900_compatibility"
    STRICT = "1900"
    MAC_1904 = "1904"


def is_date_format(identifier: int, custom: str | None) -> bool:
    """Identify date/time formats, leaving elapsed-time formats numeric."""
    if identifier == 46:
        return False
    if custom is None:
        return identifier in _DATE_IDS
    section = _IGNORED.sub("", custom.split(";", 1)[0])
    # An elapsed-time bracket anywhere in the section makes the value a duration.
    return _ELAPSED.search(section) is None and _DATE_LETTER.search(section) is not None


def _calendar_day(base: date, day: int, system: DateSystem) -> date | None:
    if system is DateSystem.COMPATIBILITY:
        if day == 60:
            return None
        if day < 60:
            day += 1
    if day > (date.max - base).days:
        return None
    return base + timedelta(days=day)


def _serial_text(number: Decimal, system: DateSystem) -> tuple[str, str] | None:
    base = date(1904, 1, 1) if system is DateSystem.MAC_1904 else date(1899, 12, 30)
    if number < 0 or number >= (date.max - base).days + 1:
        return None
    day = int(number)
    calendar_day = _calendar_day(base, day, system)
    if calendar_day is None:
        return None
    if day and number == day:
        return calendar_day.isoformat(), "date"
    with localcontext() as context:
        context.prec = max(context.prec, len(number.as_tuple().digits) + len(str(_DAY_MS)))
        milliseconds = round((number - day) * _DAY_MS)
    if milliseconds == _DAY_MS:
        if not day:
            milliseconds = 0
        else:
            next_day = _calendar_day(base, day + 1, system)
            if next_day is None:
                # Keep the last representable millisecond of a valid day.
                milliseconds -= 1
            else:
                calendar_day, milliseconds = next_day, 0
    seconds, milliseconds = divmod(milliseconds, 1000)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    clock = time(hours, minutes, seconds, milliseconds * 1000)
    timespec = "milliseconds" if clock.microsecond else "seconds"
    if not day:
        return clock.isoformat(timespec=timespec), "time"
    return datetime.combine(calendar_day, clock).isoformat(timespec=timespec), "datetime"


@dataclass(frozen=True, slots=True)
class CellValue:
    text: str = field(repr=False)
    type: str
    stored: str | None = field(default=None, repr=False)
    format_not_rendered: bool = False


def number_text(value: str, system: DateSystem | None, compiled: sheet_formats.CompiledFormat) -> CellValue:
    """Check the stored number, resolving date serials before numeric display."""
    if not _NUMBER.fullmatch(value):
        raise ValueError("invalid workbook number")
    binary = float(value)
    if math.isinf(binary):
        return CellValue("#NUM!", "error")
    if binary == 0:
        negative = value.startswith("-") and any(digit in "123456789" for digit in value.lower().split("e", 1)[0])
        if system is not None and not negative:
            return CellValue("00:00:00", "time")
        rounded = Decimal(0)
    else:
        number = Decimal(value)
        if number.copy_abs() > _MAX_DOUBLE:
            return CellValue("#NUM!", "error")
        if system is not None:
            serial = _serial_text(number, system)
            if serial is not None:
                return CellValue(*serial)
        # exempt: the spreadsheet number's precision is fifteen significant digits.
        rounded = Context(prec=15, rounding=ROUND_HALF_EVEN).create_decimal(number)
    stored = format(rounded, "f")
    if "." in stored:
        stored = stored.rstrip("0").rstrip(".")
    if system is not None or compiled is sheet_formats.FormatKind.GENERAL:
        return CellValue(stored, "number")
    shown = sheet_formats.render(compiled, rounded)
    if shown is None:
        return CellValue(stored, "number", format_not_rendered=True)
    return CellValue(shown, "number", stored)


def iso_type(value: str) -> str:
    """Classify a valid ISO date, datetime or time, leaving other text as text."""
    try:
        date.fromisoformat(value)
    except ValueError:
        pass
    else:
        return "date"
    # fromisoformat also accepts arbitrary separators and normalizes some
    # invalid offset fields; check the clock's lexical form before calling it.
    _, separator, clock = value.partition("T")
    if not separator:
        _, separator, clock = value.partition(" ")
    if separator and _ISO_CLOCK.fullmatch(clock):
        try:
            datetime.fromisoformat(value)
        except ValueError:
            pass
        else:
            return "datetime"
    if not _ISO_CLOCK.fullmatch(value):
        return "text"
    try:
        time.fromisoformat(value)
    except ValueError:
        return "text"
    return "time"
