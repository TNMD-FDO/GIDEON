"""Read figures, names, and number words in answers and their sources."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from itertools import chain, pairwise
from types import MappingProxyType
from typing import Final, Literal

# exempt: versions of the equivalence list and the details check; the acceptances they version are E55's.
EQUIVALENCE_LIST: Final = 1
DETAIL_RULE: Final = 1
FigureType = Literal["date", "time", "number", "amount"]

type Span = tuple[int, int]
type _Source = tuple[str, Iterable[Span]]

# exempt: digit grouping in figures and the spellings of numbers and scales.
_DIGIT_GROUP: Final = r"[,\u0020\u00a0\u2009\u202f]"
_GROUPED_INTEGER: Final = rf"\d{{1,3}}(?:{_DIGIT_GROUP}\d{{3}})+(?!\d)"
_UNGROUP_DIGITS: Final = re.compile(rf"(?<=\d){_DIGIT_GROUP}(?=\d{{3}}(?:\D|$))")
_SMALL_VALUES: Final = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70,
    "eighty": 80, "ninety": 90,
}
_SCALE_POWERS: Final = {"hundred": 2, "thousand": 3, "million": 6, "billion": 9, "trillion": 12}
_ONES: Final = "(?:" + "|".join(word for word, value in _SMALL_VALUES.items() if 1 <= value <= 9) + ")"
_TEENS: Final = "|".join(word for word, value in _SMALL_VALUES.items() if 10 <= value <= 19)
_TENS: Final = "(?:" + "|".join(word for word, value in _SMALL_VALUES.items() if value >= 20) + ")"
_SMALL_NUMBER: Final = rf"(?:{_TENS}(?:(?:\s+|-){_ONES})?|{_ONES}|{_TEENS})"
_NUMBER_GROUP: Final = rf"(?:{_ONES}\s+hundred(?:\s+(?:and\s+)?{_SMALL_NUMBER})?|{_SMALL_NUMBER})"
_LARGE_SCALE: Final = "(?:" + "|".join(word for word, power in _SCALE_POWERS.items() if power > 2) + ")"
_NUMBER_WORDS: Final = (
    rf"(?:(?:{_NUMBER_GROUP}\s+{_LARGE_SCALE}\s+(?:and\s+)?){{0,4}}"
    rf"{_NUMBER_GROUP}(?:\s+{_LARGE_SCALE})?|zero)"
)

# exempt: the kind rule's name-word form and common words excluded from the names measure.
NAME_WORD: Final = r"[A-ZÀ-ÖØ-Þ][\w'’&-]*(?:\.[A-ZÀ-ÖØ-Þ][\w'’&-]*)*"
_CAPITALISED_WORD: Final = re.compile(rf"(?<![\w.'’&-]){NAME_WORD}")
_WORD: Final = re.compile(r"(?<!\w)[^\W\d_]\w*")

# exempt: the figure reader's calendar and clock forms.
_MONTH_VALUES: Final = {
    form: month for month, forms in enumerate((
        ("january", "jan"), ("february", "feb"), ("march", "mar"), ("april", "apr"), ("may",),
        ("june", "jun"), ("july", "jul"), ("august", "aug"), ("september", "sept", "sep"),
        ("october", "oct"), ("november", "nov"), ("december", "dec"),
    ), 1) for form in forms
}
_NON_NAME_WORDS: Final = frozenset({
    *_MONTH_VALUES,
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    "mon", "tue", "tues", "wed", "thu", "thur", "thurs", "fri", "sat", "sun",
    "court", "courts", "district", "circuit", "cir", "supreme", "judge", "judges", "justice", "justices",
    "panel", "clerk", "appellant", "appellee", "petitioner", "respondent", "plaintiff", "defendant",
    "appellants", "appellees", "petitioners", "respondents", "plaintiffs", "defendants", "counsel",
})
# Capital M keeps the modal "may" and the verb "march" out of the date reader.
_MONTH: Final = "(?:" + "|".join(
    (rf"(?-i:M){form[1:]}" if form in ("mar", "march", "may") else form) + ("" if form == "may" else r"\.?")
    for form in _MONTH_VALUES
) + ")"
_ORDINAL_VALUES: Final = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7,
    "eighth": 8, "ninth": 9, "tenth": 10, "eleventh": 11, "twelfth": 12, "thirteenth": 13,
    "fourteenth": 14, "fifteenth": 15, "sixteenth": 16, "seventeenth": 17, "eighteenth": 18,
    "nineteenth": 19, "twentieth": 20, "thirtieth": 30,
}
_ORDINAL_ONES: Final = "|".join(word for word, value in _ORDINAL_VALUES.items() if value < 10)
_DAY: Final = (
    rf"(?:\d{{1,2}}(?:st|nd|rd|th)?|(?:twenty|thirty)(?:\s+|-)(?:{_ORDINAL_ONES})|"
    rf"{'|'.join(_ORDINAL_VALUES)}|{_SMALL_NUMBER})"
)
_DATE: Final = (
    rf"(?P<date>(?P<iso>\d{{4}}-\d{{2}}-\d{{2}})|(?P<slash>\d{{1,2}}/\d{{1,2}}(?:/\d{{2,4}})?)|"
    rf"(?P<month_first>{_MONTH})\s+(?:(?P<month_year>\d{{4}})|(?P<following_day>{_DAY})(?:,?\s+(?P<year_after_day>\d{{4}}))?)|"
    rf"(?P<day_first>{_DAY})\s+(?:of\s+)?(?P<following_month>{_MONTH})(?:,?\s+(?P<year_after_month>\d{{4}}))?)"
)
_YEAR: Final = re.compile(r"\d{4}")
_YEAR_CONTEXT: Final = re.compile(r"\b(?:in|during|since|until|by|before|after|year(?:\s+was)?)\s+\Z", re.IGNORECASE)
_CLOCK_WORDS: Final = {"noon": 12, "midnight": 0}
_MERIDIEM_HOURS: Final = {"am": 0, "pm": 12}
_MERIDIEM: Final = "(?:" + "|".join(rf"{name[0]}(?:m|\.m\.?)" for name in _MERIDIEM_HOURS) + ")"
_TIME: Final = (
    rf"(?P<time>(?P<time_word>{'|'.join(_CLOCK_WORDS)})|(?P<hour>\d{{1,2}})"
    rf"(?::(?P<minute>\d{{2}})(?::(?P<second>\d{{2}}))?(?:[ \t]*(?P<meridiem>{_MERIDIEM}))?"
    rf"|[ \t]*(?P<hour_meridiem>{_MERIDIEM})))"
)
_MILITARY_TIME: Final = re.compile(r"(?P<hour>\d{2})(?P<minute>\d{2})[ \t]+hours", re.IGNORECASE)

# exempt: the figure reader's unit and currency forms.
_UNITS: Final = {
    form: singular
    for singular, forms in (
        ("second", ("seconds",)), ("minute", ("minutes",)), ("hour", ("hours",)),
        ("day", ("days",)), ("week", ("weeks",)), ("month", ("months",)), ("year", ("years",)),
        ("business day", ("business days",)), ("calendar day", ("calendar days",)),
        ("cent", ("cents",)), ("dollar", ("dollars",)), ("euro", ("euros",)), ("pound", ("pounds",)),
        ("mile", ("miles",)), ("foot", ("feet",)), ("inch", ("inches",)), ("yard", ("yards",)),
        ("kilometer", ("kilometers",)), ("meter", ("meters",)), ("centimeter", ("centimeters",)),
        ("millimeter", ("millimeters",)),
        ("gram", ("grams",)), ("kilogram", ("kilograms",)), ("milligram", ("milligrams",)),
        ("ounce", ("ounces",)), ("liter", ("liters", "litre", "litres")),
        ("milliliter", ("milliliters", "millilitre", "millilitres")),
        ("percent", ()),
    )
    for form in (singular, *forms)
}
_UNIT_ABBREVIATIONS: Final = {
    "sec": "second", "secs": "second", "min": "minute", "mins": "minute", "hr": "hour", "hrs": "hour",
    "wk": "week", "wks": "week", "mo": "month", "mos": "month", "yr": "year", "yrs": "year",
    "mi": "mile", "ft": "foot", "yd": "yard", "km": "kilometer", "cm": "centimeter", "mm": "millimeter",
    "kg": "kilogram", "g": "gram", "mg": "milligram", "oz": "ounce", "lb": "pound", "lbs": "pound",
    "ml": "milliliter",
}
# A letter after a currency amount scales it ($50k, $2m, $3bn); without a currency, 5m stays a reading of its own.
_AMOUNT_SUFFIX_POWERS: Final = {"k": 3, "m": 6, "mm": 6, "mn": 6, "b": 9, "bn": 9}
_PERCENT_FORMS: Final = {"%": "percent", "per cent": "percent"}
_CURRENCY_CODES: Final = ("usd", "gbp", "eur", "cad", "jpy")
_CURRENCY_SYMBOLS: Final = {"$": "usd", "£": "gbp", "€": "eur", "¥": "jpy"}
# A pound is a weight before it is sterling in a criminal record, so only the symbol and code read GBP.
_CURRENCY_WORDS: Final = {"dollar": "usd", "euro": "eur", "yen": "jpy", "cent": "cent"}
_CURRENCY_CODE: Final = "(?:" + "|".join(_CURRENCY_CODES) + ")"
_CURRENCY_PREFIX: Final = rf"(?:[{''.join(_CURRENCY_SYMBOLS)}]\s*|{_CURRENCY_CODE}\s+)"
_UNIT_WORDS: Final = "|".join(
    form.replace(" ", r"[\s-]+")
    for form in dict.fromkeys((*_UNITS, *_UNIT_ABBREVIATIONS, *_PERCENT_FORMS, *_CURRENCY_WORDS, *_CURRENCY_CODES))
    if form != "%"
)
_UNIT_FORM: Final = rf"(?:(?:{_UNIT_WORDS})\b|%)"
_WORD_QUANTITY: Final = rf"(?P<words>{_NUMBER_WORDS})(?!\w)(?:[\s-]+(?P<word_unit>{_UNIT_FORM}))?"
_NUMBER_WORD_QUANTITY: Final = re.compile(rf"(?<![\w-]){_WORD_QUANTITY}(?![\w-])", re.IGNORECASE)

# exempt: the range connectors and unsupported short suffixes the reader keeps with a numeral.
_RANGE: Final = re.compile(r"\s*(?:to|[-–—])\s*", re.IGNORECASE)
_BETWEEN: Final = re.compile(r"\bbetween\s+\Z", re.IGNORECASE)
_AND: Final = re.compile(r"\s+and\s+", re.IGNORECASE)


# A parenthetical numeral keeps the unit after it on both sides, so fourteen (14) years is 14 years.
_QUANTITY: Final = (
    rf"(?:(?P<parenthesis>\(\s*)?(?P<sign>[-+−])?(?P<currency>{_CURRENCY_PREFIX})?"
    rf"(?P<numeral>(?:{_GROUPED_INTEGER}|\d+)(?:\.\d+)?|\.\d+)(?:st|nd|rd|th)?"
    rf"(?:\s+(?P<scale>{_LARGE_SCALE}|hundred)\b)?(?(parenthesis)\s*\))"
    rf"(?:[\s-]*(?P<unit>{_UNIT_FORM})|(?P<suffix>[a-z]{{0,3}})(?!\w))"
    rf"|{_WORD_QUANTITY})"
)
# A slash form with a unit after it is a fraction of that unit, never a date: 3/4 gram, 3/4g,
# 3/4 of a gram, and the mixed 1 1/2 grams are each one figure, the unit inside its span.
# A mixed number is never a date, so its unit is optional and a range may give it one (1 1/2 to 2 years);
# a plain slash form needs its own unit here, or a range's second end, to leave the date reading.
_FRACTION_UNIT_FORM: Final = rf"(?:[\s-]*|\s+of\s+an?\s+)(?P<fraction_unit>{_UNIT_FORM})"
_FRACTION: Final = (
    rf"(?P<fraction>(?P<fraction_currency>{_CURRENCY_PREFIX})?(?:(?P<whole>\d+)(?:[ \t]+|-))?"
    rf"(?P<numerator>\d+)/(?P<denominator>\d+)(?:\s+(?P<fraction_scale>{_LARGE_SCALE})\b)?)"
    # A currency before a plain slash form is a rate ($120/24 hours, read as $120 and 24 hours)
    # unless a scale word makes it one amount ($1/2 million).
    r"(?(fraction_currency)(?(whole)|(?(fraction_scale)|(?!))))"
    # A whole number or a scale word rules out a date, so neither needs a unit. A word after
    # $3/1 million may make it a rate per million, so that reading lends and matches nothing.
    rf"(?:{_FRACTION_UNIT_FORM}|(?(whole)(?![\w/])|(?(fraction_scale)"
    rf"(?:(?(fraction_currency)(?:\s+(?P<rate_tail>\w+))?)(?!\w))|(?!))))"
)
_FIGURE: Final = re.compile(rf"(?<!\w)(?:{_FRACTION}|(?:{_DATE}|{_TIME})(?!\w)|{_QUANTITY})", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class DateValue:
    """The stated parts of a calendar date, including the year as written."""

    year: str | None = field(default=None, repr=False)
    month: int | None = field(default=None, repr=False)
    day: int | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class TimeValue:
    """A clock time on the 24-hour clock with seconds when stated."""

    hour: int = field(repr=False)
    minute: int = field(repr=False)
    second: int | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class NumberValue:
    """A decimal and its stated unit, if any."""

    value: Decimal = field(repr=False)
    unit: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class AmountValue:
    """A decimal in a stated currency denomination."""

    value: Decimal = field(repr=False)
    currency: str = field(repr=False)


type DetailValue = DateValue | TimeValue | NumberValue | AmountValue


@dataclass(frozen=True, slots=True)
class RecordFacts:
    """Exact date and attribution fields shown with a final-set passage."""

    decided_date: date | None = field(repr=False)
    case_name: str | None = field(repr=False)
    court_form: str | None = field(repr=False)
    footnote_label: str | None = field(repr=False)
    section_author: str | None = field(repr=False)
    risk_year: int | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class RecordDetails:
    """A hit record's typed values and folded names."""

    values: frozenset[DetailValue] = field(repr=False)
    names: frozenset[str] = field(repr=False)


@dataclass(frozen=True, slots=True)
class DetailEvidence:
    """Values from passages, their records, and the user's messages."""

    passages: Mapping[int, frozenset[DetailValue]] = field(repr=False)
    records: Mapping[int, RecordDetails] = field(repr=False)
    user_values: frozenset[DetailValue] = field(repr=False)


def ungroup_digits(text: str) -> str:
    """Remove supported digit group separators."""

    return _UNGROUP_DIGITS.sub("", text)


def _word_value(words: str) -> Decimal | None:
    total = group = 0
    last_scale = max(_SCALE_POWERS.values()) + 1
    for word in words.casefold().replace("-", " ").split():
        if word == "and":
            continue
        if word in _SMALL_VALUES:
            group += _SMALL_VALUES[word]
        elif word == "hundred":
            group *= 100
        else:
            scale = _SCALE_POWERS[word]
            if scale >= last_scale:
                return None
            total += group * 10 ** scale
            group = 0
            last_scale = scale
    return Decimal(total + group)


def _day_value(text: str) -> int:
    if text[0].isdecimal():
        return int(text if text[-1].isdecimal() else text[:-2])
    words = " ".join(text.casefold().replace("-", " ").split())
    if words in _ORDINAL_VALUES:
        return _ORDINAL_VALUES[words]
    tens, space, ones = words.partition(" ")
    if not space:
        return _SMALL_VALUES[tens]
    return _SMALL_VALUES[tens] + (_ORDINAL_VALUES[ones] if ones in _ORDINAL_VALUES else _SMALL_VALUES[ones])


def _date_value(match: re.Match[str]) -> DateValue | None:
    year: str | None
    day: int | None
    if iso := match["iso"]:
        year, month_text, day_text = iso.split("-")
        month, day = int(month_text), int(day_text)
    elif slash := match["slash"]:
        month_text, day_text, *year_parts = slash.split("/")
        month, day = int(month_text), int(day_text)
        year = year_parts[0] if year_parts else None
    else:
        month_text = match["month_first"] or match["following_month"]
        day_text = match["day_first"] or match["following_day"]
        month = _MONTH_VALUES[month_text.casefold().rstrip(".")]
        day = _day_value(day_text) if day_text else None
        year = match["month_year"] or match["year_after_day"] or match["year_after_month"]

    # A missing or abbreviated year must allow any calendar date its stated parts allow.
    calendar_year = 2000 if year is None else (2000 + int(year) if len(year) == 2 else int(year))
    try:
        date(calendar_year, month, 1 if day is None else day)
    except ValueError:
        return None
    return DateValue(None if year is None else str(int(year)).zfill(len(year)), month, day)


def _clock_value(hour: int, minute: int, second: int | None = None) -> TimeValue | None:
    if hour >= 24 or minute >= 60 or (second is not None and second >= 60):
        return None
    return TimeValue(hour, minute, second)


def _time_value(match: re.Match[str]) -> TimeValue | None:
    if word := match["time_word"]:
        return TimeValue(_CLOCK_WORDS[word.casefold()], 0)
    hour = int(match["hour"])
    if meridiem := match["meridiem"] or match["hour_meridiem"]:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + _MERIDIEM_HOURS[meridiem.casefold().replace(".", "")]
    second = match["second"]
    return _clock_value(hour, int(match["minute"] or "0"), int(second) if second is not None else None)


def _currency(form: str) -> str | None:
    if form in _CURRENCY_CODES:
        return form
    return _CURRENCY_SYMBOLS.get(form) or _CURRENCY_WORDS.get(form)


def _unit_name(form: str) -> str:
    unit = " ".join(form.casefold().replace("-", " ").split())
    return _UNITS.get(unit) or _UNIT_ABBREVIATIONS.get(unit) or _PERCENT_FORMS.get(unit) or unit


def _scaled(value: Decimal, power: int) -> Decimal:
    # Shifting the exponent keeps every digit whatever the active context's precision.
    sign, digits, exponent = value.as_tuple()
    assert isinstance(exponent, int)
    return Decimal((sign, digits, exponent + power))


def _quantity_value(match: re.Match[str]) -> NumberValue | AmountValue | None:
    # A fraction is valued here, before a range pairs its ends, so 1 to 1 1/2 years shares the unit.
    if match["fraction"] is not None:
        if not int(match["denominator"]) or match["rate_tail"] is not None:
            return None
        name = _unit_name(match["fraction_unit"] or "")
        prefix = _currency((match["fraction_currency"] or "").strip().casefold())
        if prefix and name and _currency(name) != prefix:
            return None
        fraction = _scaled(
            Decimal(match["whole"] or 0) + Decimal(match["numerator"]) / Decimal(match["denominator"]),
            _SCALE_POWERS.get((match["fraction_scale"] or "").casefold(), 0),
        )
        if currency := prefix or _currency(name):
            return AmountValue(fraction, currency)
        return NumberValue(fraction, name or None)
    form = match["unit"] or match["word_unit"] or match["suffix"] or ""
    unit = _unit_name(form)
    prefix = _currency((match["currency"] or "").strip().casefold())
    suffix_power = 0
    # Read the form as typed, so $5mm is five million though mm alone is a millimeter.
    if prefix and match["word_unit"] is None and form.casefold() in _AMOUNT_SUFFIX_POWERS:
        suffix_power, unit = _AMOUNT_SUFFIX_POWERS[form.casefold()], ""
    denomination = _currency(unit)
    if prefix and unit and denomination != prefix:
        return None

    if (numeral := match["numeral"]) is not None:
        sign = "-" if match["sign"] in ("-", "−") else ""
        scale = _SCALE_POWERS.get((match["scale"] or "").casefold(), 0) + suffix_power
        # Decimal construction keeps every digit even when the active context has low precision.
        value = Decimal(f"{sign}{ungroup_digits(numeral)}e{scale}")
    else:
        words = match["words"]
        if words is None or (written_value := _word_value(words)) is None:
            return None
        value = written_value

    if currency := prefix or denomination:
        return AmountValue(value, currency)
    return NumberValue(value, unit or None)


def _figure_values(
    text: str, match: re.Match[str], quantity: NumberValue | AmountValue | None,
) -> tuple[DetailValue, ...]:
    if match["fraction"] is not None:
        return () if quantity is None else (quantity,)
    if match["date"] is not None:
        day = _date_value(match)
        return () if day is None else (day,)
    if match["time"] is not None:
        clock = _time_value(match)
        return () if clock is None else (clock,)
    if quantity is None:
        return ()
    if isinstance(quantity, NumberValue):
        if military := _MILITARY_TIME.fullmatch(match[0]):
            clock = _clock_value(int(military["hour"]), int(military["minute"]))
            if clock is not None:
                return clock, quantity
        # The numeral alone decides, so a parenthetical (2020) is a year as 2020 is.
        if (
            quantity.unit is None and match["sign"] is None and match["currency"] is None and match["scale"] is None
            and _YEAR.fullmatch(match["numeral"] or "") and quantity.value > 0
        ):
            year = DateValue(year=match["numeral"])
            # A bare numeral in prose can be a count or a year. Explicit year forms read as dates.
            if _YEAR_CONTEXT.search(text, 0, match.start()):
                return (year,)
            return quantity, year
    return (quantity,)


def _overlaps(span: Span, excluded: Iterable[Span]) -> bool:
    return any(span[0] < end and start < span[1] for start, end in excluded)


def read_names(text: str, excluded_spans: Iterable[Span]) -> Iterator[Span]:
    """Read the spans of capitalised name runs outside the supplied spans."""

    excluded = tuple(excluded_spans)
    first = _WORD.search(text)
    first_start = first.start() if first else -1
    run: Span | None = None
    for word in _CAPITALISED_WORD.finditer(text):
        span = word.span()
        eligible = word[0].casefold() not in _NON_NAME_WORDS and not _overlaps(span, excluded)
        if run is not None:
            if eligible and text[run[1]:span[0]].isspace():
                run = run[0], span[1]
                continue
            if run[0] != first_start or any(char.isspace() for char in text[run[0]:run[1]]):
                yield run
        run = span if eligible else None
    if run is not None and (run[0] != first_start or any(char.isspace() for char in text[run[0]:run[1]])):
        yield run


def holds_name(name: str, folded_sources: Iterable[str]) -> bool:
    """Check for a whole name in already folded source text."""

    folded = " ".join(name.casefold().split())
    pattern = re.compile(rf"(?<![\w'’&-])(?<!\w\.){re.escape(folded)}(?![\w'’&-]|\.\w)")
    return any(pattern.search(source) is not None for source in folded_sources)


def read_number_words(text: str, excluded_spans: Iterable[Span]) -> Iterator[tuple[Span, NumberValue]]:
    """Read the span and value of each bare number word from two up."""

    excluded = tuple(excluded_spans)
    for word in _NUMBER_WORD_QUANTITY.finditer(text):
        if (
            word["word_unit"] is None and not _overlaps(word.span(), excluded)
            and (value := _word_value(word["words"])) is not None and value >= 2
        ):
            yield word.span(), NumberValue(value)


def _trailing_scale(match: re.Match[str]) -> int:
    if (scale := match["scale"] or match["fraction_scale"]) is not None:
        return _SCALE_POWERS[scale.casefold()]
    words = (match["words"] or "").casefold().split()
    return _SCALE_POWERS.get(words[-1], 0) if words else 0


def read_values(
    text: str, excluded_spans: Iterable[Span],
) -> Iterator[tuple[re.Match[str], tuple[DetailValue, ...]]]:
    """Read figure spans and values, with the reading that supplies the type first."""

    excluded = tuple(excluded_spans)
    readings = (
        (match, _quantity_value(match)) for match in _FIGURE.finditer(text)
        if not _overlaps(match.span(), excluded)
    )
    for (match, value), (following, next_value) in pairwise(chain(readings, ((None, None),))):
        assert match is not None
        gap = "" if following is None else text[match.end():following.start()]
        in_range = (
            following is not None and isinstance(next_value, (NumberValue, AmountValue))
            and not any(match.end() < end and start < following.start() for start, end in excluded)
            and bool(_RANGE.fullmatch(gap) or (_AND.fullmatch(gap) and _BETWEEN.search(text, 0, match.start())))
        )
        # A slash form opening a range whose second end carries a unit or currency (1/2 to 2 years,
        # 1/2 to 1 million dollars) is a fraction; before another date (3/4 to 3/6) it stays a date.
        fraction = False
        if (
            in_range and value is None and (slash := match["slash"]) is not None and slash.count("/") == 1
            and (isinstance(next_value, AmountValue) or isinstance(next_value, NumberValue) and next_value.unit is not None)
            and int((parts := slash.split("/"))[1])
        ):
            value, fraction = NumberValue(Decimal(parts[0]) / Decimal(parts[1])), True
        if in_range and isinstance(value, NumberValue) and value.unit is None:
            assert following is not None and isinstance(next_value, (NumberValue, AmountValue))
            # A range's first end takes the unit and currency its second end states, and its large
            # scale only where the bare end is no larger than the second end's own numeral: 1 to
            # 2 million shares it, while 500,000 to 1 million and ninety to one hundred stand as written.
            power = _trailing_scale(following)
            if power >= 3 and _trailing_scale(match) == 0 and value.value <= _scaled(next_value.value, -power):
                value = replace(value, value=_scaled(value.value, power))
            if isinstance(next_value, AmountValue):
                value = AmountValue(value.value, next_value.currency)
            elif next_value.unit is not None:
                value = replace(value, unit=next_value.unit)
        yield match, (value,) if fraction and value is not None else _figure_values(text, match, value)


def read_source(text: str, excluded_spans: Iterable[Span] = ()) -> frozenset[DetailValue]:
    """Read every supported figure, including bare number words, outside the supplied spans."""

    return frozenset(value for _, readings in read_values(text, excluded_spans) for value in readings)


def _date_holds(figure: DateValue, source: DateValue) -> bool:
    year = figure.year
    if year is not None and year != source.year and (
        len(year) != 2 or source.year is None or not source.year.endswith(year)
    ):
        return False
    return (figure.month is None or figure.month == source.month) and (figure.day is None or figure.day == source.day)


def holds_figure(values: Iterable[DetailValue], source: frozenset[DetailValue]) -> bool:
    """Check whether the source holds any reading at the figure's stated precision."""

    for value in values:
        if value in source:
            return True
        if isinstance(value, NumberValue) and value.unit is None and any(
            isinstance(candidate, NumberValue) and candidate.value == value.value for candidate in source
        ):
            return True
        if isinstance(value, DateValue) and any(
            isinstance(candidate, DateValue) and _date_holds(value, candidate) for candidate in source
        ):
            return True
        if isinstance(value, TimeValue) and value.second is None and any(
            isinstance(candidate, TimeValue) and (candidate.hour, candidate.minute) == (value.hour, value.minute)
            for candidate in source
        ):
            return True
    return False


def _read_record(facts: RecordFacts) -> RecordDetails:
    names = (facts.case_name, facts.court_form, facts.section_author)
    folded_names = frozenset(" ".join(name.casefold().split()) for name in names if name and name.strip())
    values = {value for text in (*names, facts.footnote_label) if text for value in read_source(text)}
    if day := facts.decided_date:
        values.add(DateValue(f"{day.year:04d}", day.month, day.day))
    if facts.risk_year is not None:
        values.add(DateValue(year=f"{facts.risk_year:04d}"))
    return RecordDetails(frozenset(values), folded_names)


def build_detail_evidence(
    passages: Mapping[int, _Source], messages: Iterable[_Source], *, records: Mapping[int, RecordFacts],
) -> DetailEvidence:
    """Read each passage and record and combine the values of the user's messages."""

    return DetailEvidence(
        MappingProxyType({number: read_source(text, spans) for number, (text, spans) in passages.items()}),
        MappingProxyType({number: _read_record(facts) for number, facts in records.items()}),
        frozenset(value for text, spans in messages for value in read_source(text, spans)),
    )
