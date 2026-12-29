"""Compile workbook number formats and lay out rounded decimal digits."""

import re
import sys
import unicodedata
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Context, Decimal, DecimalException
from enum import Enum
from typing import Final

# exempt: identity of the spreadsheet number-format rule.
NUMBER_FORMAT_RULE: Final = 2
# exempt: Office's maximum number of characters in a format code.
_MAX_CODE: Final = 255
# exempt: section roles and the decimal shifts defined by the format grammar.
_TEXT_SECTION: Final = 4
_GROUP: Final = 3
_PERCENT_SHIFT: Final = 2
_COMMA_SHIFT: Final = 3
# exempt: the largest integer exponent in the stored binary number space.
_MAX_EXPONENT: Final = Decimal.from_float(sys.float_info.max).adjusted()
# exempt: the standard's bare literals, digit placeholders and colour brackets (spreadsheet-number-formats.md sections 1.2-1.4).
_BARE: Final = "$-+/():!^&'~{}<>= "
_DIGITS: Final = frozenset("0#?")
_COLOUR: Final = re.compile(
    r"black|blue|cyan|green|magenta|red|white|yellow|color(?:[1-9]|[1-4][0-9]|5[0-6])", re.IGNORECASE
)
# exempt: fixed format ids and their codes (spreadsheet-number-formats.md sections 5.1-5.2).
_BUILTINS: Final = {
    1: "0",
    2: "0.00",
    3: "#,##0",
    4: "#,##0.00",
    9: "0%",
    10: "0.00%",
    37: "#,##0_);(#,##0)",
    38: "#,##0_);[Red](#,##0)",
    39: "#,##0.00_);(#,##0.00)",
    40: "#,##0.00_);[Red](#,##0.00)",
    41: r'_(* #,##0_);_(* \(#,##0\);_(* "-"_);_(@_)',
    43: r'_(* #,##0.00_);_(* \(#,##0.00\);_(* "-"??_);_(@_)',
}


class FormatKind(Enum):
    GENERAL = "general"
    NOT_RENDERED = "not_rendered"


@dataclass(frozen=True, slots=True)
class _Literal:
    text: str = field(repr=False)
    sign: str = ""


type _Token = str | _Literal


@dataclass(frozen=True, slots=True)
class Section:
    tokens: tuple[_Token, ...] = field(repr=False)
    integer: str = field(repr=False)
    places: int
    required: int
    grouping: bool
    scale: int
    signed: bool


type CompiledFormat = FormatKind | tuple[Section, ...]


def _literal(text: str) -> _Literal:
    # A sign in a label such as " (USD)" does not sign the amount.
    marks = "".join(char for char in text if char != " " and unicodedata.category(char) != "Sc")
    return _Literal(text, marks if marks in ("-", "(", ")") else "")


def _scan(code: str) -> list[list[_Token]] | None:
    """Keep literal characters distinct from syntax, including section boundaries."""
    sections: list[list[_Token]] = [[]]
    index = 0
    while index < len(code):
        char = code[index]
        index += 1
        tokens = sections[-1]
        if char == ";":
            if len(sections) == _TEXT_SECTION:
                return None
            sections.append([])
        elif char == '"':
            end = code.find('"', index)
            if end < 0:
                return None
            tokens.append(_literal(code[index:end]))
            index = end + 1
        elif char in "\\_*":
            if index == len(code) or (char != "\\" and code[index] == ";"):
                return None
            if char == "\\":
                tokens.append(_literal(code[index]))
            index += 1
        elif char == "[":
            end = code.find("]", index)
            if end < 0:
                return None
            bracket = code[index:end]
            if any(mark in bracket for mark in '[;"'):
                return None
            index = end + 1
            if bracket.startswith("$"):
                tokens.append(_Literal(bracket[1:].partition("-")[0]))
            elif not _COLOUR.fullmatch(bracket):
                return None
        elif char in "0#?.,%@":
            tokens.append(char)
        elif char in _BARE or unicodedata.category(char) == "Sc":
            if (char == "/" and tokens and tokens[-1] in _DIGITS
                    and index < len(code) and code[index] in _DIGITS):
                return None
            tokens.append(_literal(char))
        else:
            return None
    return sections


def _signed(tokens: list[_Token], first: int, last: int) -> bool:
    before = {token.sign for token in tokens[:first] if isinstance(token, _Literal)}
    after = {token.sign for token in tokens[last + 1:] if isinstance(token, _Literal)}
    return "-" in before or "-" in after or ("(" in before and ")" in after)


def _section(tokens: list[_Token]) -> Section | None:
    if tokens.count(".") > 1 or tokens.count("%") > 1:
        return None
    places = [index for index, token in enumerate(tokens) if token in _DIGITS]
    scale = _PERCENT_SHIFT if "%" in tokens else 0
    signed = False
    if places:
        first, last = places[0], places[-1]
        signed = _signed(tokens, first, last)
        # Only the run immediately following the last digit scales the amount.
        end = last + 1
        while end < len(tokens) and tokens[end] == ",":
            end += 1
        scale -= _COMMA_SHIFT * (end - last - 1)
        del tokens[last + 1:end]
    point = tokens.index(".") if "." in tokens else len(tokens)
    for index, token in enumerate(tokens):
        if token != ",":
            continue
        if not (0 < index < point - 1 and tokens[index - 1] in _DIGITS and tokens[index + 1] in _DIGITS):
            return None
    integer = "".join(token for token in tokens[:point] if isinstance(token, str) and token in _DIGITS)
    fraction = "".join(token for token in tokens[point + 1:] if isinstance(token, str) and token in _DIGITS)
    return Section(
        tuple(tokens), integer, len(fraction), fraction.rfind("0") + 1, "," in tokens, scale, signed,
    )


def compile_format(identifier: int, code: str | None = None) -> CompiledFormat:
    """Prefer the workbook's code and reject unsupported syntax as a whole."""
    if code is None:
        if type(identifier) is not int:
            return FormatKind.NOT_RENDERED
        code = _BUILTINS.get(identifier)
        if code is None:
            return FormatKind.GENERAL if identifier == 0 else FormatKind.NOT_RENDERED
    if not isinstance(code, str) or not code or len(code) > _MAX_CODE:
        return FormatKind.NOT_RENDERED
    if code.casefold() == "general":
        return FormatKind.GENERAL
    sections = _scan(code)
    if not sections:
        return FormatKind.NOT_RENDERED
    # Validate even the unused text section before dropping it.
    numeric = len(sections)
    if numeric == _TEXT_SECTION or "@" in sections[-1]:
        numeric -= 1
    compiled = []
    for index, tokens in enumerate(sections):
        if index < numeric and "@" in tokens:
            return FormatKind.NOT_RENDERED
        section = _section(tokens)
        if section is None:
            return FormatKind.NOT_RENDERED
        if index < numeric:
            compiled.append(section)
    return tuple(compiled) if compiled else FormatKind.NOT_RENDERED


def _integer(whole: str, section: Section) -> list[str]:
    """Fill from the right. Overflow belongs to the leftmost placeholder."""
    digits = whole.lstrip("0")
    missing = max(0, len(section.integer) - len(digits))
    parts = []
    for placeholder in section.integer[:missing]:
        if placeholder == "0":
            parts.append("0")
        else:
            parts.append(" " if placeholder == "?" else "")
    parts.extend(digits)
    if not section.grouping:
        return parts
    # Count actual digits, including required zeros, but never alignment spaces.
    remaining = sum(part.isdigit() for part in parts)
    for index, part in enumerate(parts):
        if part.isdigit():
            remaining -= 1
            if remaining and remaining % _GROUP == 0:
                parts[index] += ","
    return parts


def _layout(section: Section, rounded: Decimal) -> str | None:
    whole, _, digits = format(rounded, "f").partition(".")
    required = max(len(digits.rstrip("0")), section.required)
    if "." in section.tokens and not required:
        return None
    integers = _integer(whole, section)
    extra = len(integers) - len(section.integer)
    parts: list[str] = []
    position = 0
    fractional = False
    for token in section.tokens:
        if isinstance(token, _Literal):
            parts.append(token.text)
        elif token == "%":
            parts.append(token)
        elif token == ".":
            if not section.integer:
                parts.extend(integers)
            parts.append(token)
            fractional = True
            position = 0
        elif token in _DIGITS:
            if fractional:
                if position < required:
                    parts.append(digits[position])
                elif token == "?":
                    parts.append(" ")
            else:
                if position == 0:
                    parts.extend(integers[:extra])
                parts.append(integers[extra + position])
            position += 1
    return "".join(parts).strip() or None


def render(compiled: CompiledFormat, value: Decimal) -> str | None:
    """Select by the stored sign, then scale and round the magnitude. One section adds a minus unless every shown digit is zero."""
    if not isinstance(compiled, tuple) or not compiled or not isinstance(value, Decimal) or not value.is_finite():
        return None
    negative = value < 0
    section = compiled[0]
    if negative and len(compiled) > 1:
        section = compiled[1]
        if not section.signed:
            return None
    elif not value and len(compiled) == 3:
        section = compiled[2]

    if value.adjusted() > _MAX_EXPONENT:
        return None
    places = section.places
    # Keep the reader's full precision through scaling and allow a carry at rounding.
    precision = max(1, value.adjusted() + section.scale + 1) + places + 1
    context = Context(prec=max(precision, len(value.as_tuple().digits)), rounding=ROUND_HALF_UP)
    try:
        scaled = context.scaleb(value.copy_abs(), Decimal(section.scale))
        rounded = context.quantize(scaled, Decimal((0, (1,), -places)))
    except DecimalException:
        return None
    if not rounded.is_finite():
        return None
    text = _layout(section, rounded)
    if text and negative and len(compiled) == 1 and (rounded or (not section.integer and not section.places)):
        return "-" + text
    return text
