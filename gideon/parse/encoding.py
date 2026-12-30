"""Settle a text file's encoding from its mark, declaration and bytes."""

import codecs
import re
from dataclasses import dataclass, field
from typing import Final

from .limits import ReaderRefusal

# exempt: rule identity and WHATWG HTML's declaration window.
ENCODING_RULE: Final = 1
_DECLARATION_BYTES: Final = 1024

# exempt: WHATWG Encoding Standard, https://encoding.spec.whatwg.org/encodings.json
# read 2026-12-28, excluding replacement and x-user-defined.
_LABELS: Final = {
    "utf-8": "unicode-1-1-utf-8 unicode11utf8 unicode20utf8 utf-8 utf8 x-unicode20utf8",
    "ibm866": "866 cp866 csibm866 ibm866",
    "iso-8859-2": "csisolatin2 iso-8859-2 iso-ir-101 iso8859-2 iso88592 iso_8859-2 iso_8859-2:1987 l2 latin2",
    "iso-8859-3": "csisolatin3 iso-8859-3 iso-ir-109 iso8859-3 iso88593 iso_8859-3 iso_8859-3:1988 l3 latin3",
    "iso-8859-4": "csisolatin4 iso-8859-4 iso-ir-110 iso8859-4 iso88594 iso_8859-4 iso_8859-4:1988 l4 latin4",
    "iso-8859-5": "csisolatincyrillic cyrillic iso-8859-5 iso-ir-144 iso8859-5 iso88595 iso_8859-5 iso_8859-5:1988",
    "iso-8859-6": "arabic asmo-708 csiso88596e csiso88596i csisolatinarabic ecma-114 iso-8859-6 iso-8859-6-e iso-8859-6-i iso-ir-127 iso8859-6 iso88596 iso_8859-6 iso_8859-6:1987",
    "iso-8859-7": "csisolatingreek ecma-118 elot_928 greek greek8 iso-8859-7 iso-ir-126 iso8859-7 iso88597 iso_8859-7 iso_8859-7:1987 sun_eu_greek",
    "iso-8859-8": "csiso88598e csisolatinhebrew hebrew iso-8859-8 iso-8859-8-e iso-ir-138 iso8859-8 iso88598 iso_8859-8 iso_8859-8:1988 visual",
    "iso-8859-8-i": "csiso88598i iso-8859-8-i logical",
    "iso-8859-10": "csisolatin6 iso-8859-10 iso-ir-157 iso8859-10 iso885910 l6 latin6",
    "iso-8859-13": "iso-8859-13 iso8859-13 iso885913",
    "iso-8859-14": "iso-8859-14 iso8859-14 iso885914",
    "iso-8859-15": "csisolatin9 iso-8859-15 iso8859-15 iso885915 iso_8859-15 l9",
    "iso-8859-16": "iso-8859-16",
    "koi8-r": "cskoi8r koi koi8 koi8-r koi8_r",
    "koi8-u": "koi8-ru koi8-u",
    "macintosh": "csmacintosh mac macintosh x-mac-roman",
    "windows-874": "dos-874 iso-8859-11 iso8859-11 iso885911 tis-620 windows-874",
    "windows-1250": "cp1250 windows-1250 x-cp1250",
    "windows-1251": "cp1251 windows-1251 x-cp1251",
    "windows-1252": "ansi_x3.4-1968 ascii cp1252 cp819 csisolatin1 ibm819 iso-8859-1 iso-ir-100 iso8859-1 iso88591 iso_8859-1 iso_8859-1:1987 l1 latin1 us-ascii windows-1252 x-cp1252",
    "windows-1253": "cp1253 windows-1253 x-cp1253",
    "windows-1254": "cp1254 csisolatin5 iso-8859-9 iso-ir-148 iso8859-9 iso88599 iso_8859-9 iso_8859-9:1989 l5 latin5 windows-1254 x-cp1254",
    "windows-1255": "cp1255 windows-1255 x-cp1255",
    "windows-1256": "cp1256 windows-1256 x-cp1256",
    "windows-1257": "cp1257 windows-1257 x-cp1257",
    "windows-1258": "cp1258 windows-1258 x-cp1258",
    "x-mac-cyrillic": "x-mac-cyrillic x-mac-ukrainian",
    "gbk": "chinese csgb2312 csiso58gb231280 gb2312 gb_2312 gb_2312-80 gbk iso-ir-58 x-gbk",
    "gb18030": "gb18030",
    "big5": "big5 big5-hkscs cn-big5 csbig5 x-x-big5",
    "euc-jp": "cseucpkdfmtjapanese euc-jp x-euc-jp",
    "iso-2022-jp": "csiso2022jp iso-2022-jp",
    "shift_jis": "csshiftjis ms932 ms_kanji shift-jis shift_jis sjis windows-31j x-sjis",
    "euc-kr": "cseuckr csksc56011987 euc-kr iso-ir-149 korean ks_c_5601-1987 ks_c_5601-1989 ksc5601 ksc_5601 windows-949",
    "utf-16be": "unicodefffe utf-16be",
    "utf-16le": "csunicode iso-10646-ucs-2 ucs-2 unicode unicodefeff utf-16 utf-16le",
}
_LABEL_WORD: Final = {
    label: ("utf-8" if word.startswith("utf-16") else word)
    for word, labels in _LABELS.items()
    for label in labels.split()
}
WORDS: Final = frozenset(_LABEL_WORD.values()) | {"utf-16"}
# Python spells these codecs differently, or under the standard's spelling decodes a
# narrower repertoire than the standard's decoder: its EUC-KR, Shift_JIS, and Big5 are
# the Windows and HKSCS supersets.
_CODECS: Final = {
    "iso-8859-8-i": "iso8859-8",
    "windows-874": "cp874",
    "x-mac-cyrillic": "mac_cyrillic",
    "euc-kr": "cp949",
    "shift_jis": "cp932",
    "big5": "big5hkscs",
}
# A declaration quoted inside these elements' raw text declares nothing. A template's
# content is markup, as a browser's scan reads it, so its declaration counts.
_RAW_TEXT: Final = (b"script", b"style", b"textarea", b"title", b"xmp", b"iframe",
                    b"noembed", b"noframes", b"noscript")
_ASCII_SPACE: Final = " \t\n\r\f"
_MAX_WORD: Final = max(map(len, WORDS))


@dataclass(frozen=True, slots=True)
class EncodingFacts:
    """How a file's bytes became its text: the word, whether it was assumed, the bytes replaced."""

    word: str
    assumed: bool
    replaced: int

    def __post_init__(self) -> None:
        if (
            not isinstance(self.word, str)
            or len(self.word) > _MAX_WORD
            or self.word not in WORDS
            or type(self.assumed) is not bool
            or type(self.replaced) is not int
            or self.replaced < 0
            or (self.assumed and self.word != "windows-1252")
        ):
            raise ValueError("invalid encoding facts")


@dataclass(frozen=True, slots=True)
class Reading:
    text: str = field(repr=False)
    facts: EncodingFacts


def settle(data: bytes, declared: str | None = None) -> Reading:
    """A mark binds even on failure. A declaration must fit the entire file."""

    assumed = False
    replaced = 0
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE, codecs.BOM_UTF8)):
        word = "utf-8" if data.startswith(codecs.BOM_UTF8) else "utf-16"
        try:
            text = data.decode("utf-8-sig" if word == "utf-8" else word)
        except UnicodeDecodeError:
            raise ReaderRefusal("undecodable") from None
    else:
        label = (declared or "").strip(_ASCII_SPACE).lower()
        preferred = _LABEL_WORD.get(label, "utf-8")
        candidates = (preferred,) if preferred == "utf-8" else (preferred, "utf-8")
        for word in candidates:
            try:
                text = data.decode(_CODECS.get(word, word))
            except UnicodeDecodeError:
                continue
            break
        else:
            word = "windows-1252"
            assumed = True
            replaced = sum(data.count(byte) for byte in b"\x81\x8d\x8f\x90\x9d")
            text = data.decode(word, errors="replace")
    if "\x00" in text:
        raise ReaderRefusal("undecodable")
    return Reading(text, EncodingFacts(word, assumed, replaced))


# Consume complete tags so quoted attributes and comments cannot introduce a meta.
_TAG: Final = re.compile(rb"""<([a-z][^\s/>]*+)(?:[^"'>]++|"[^"]*"|'[^']*')*>""")
_ATTRIBUTE: Final = re.compile(
    rb"""([^\s=/>]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]*)))?"""
)
_PARAMETER: Final = re.compile(
    rb"""(?:^|;)\s*charset\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s;]+))"""
)


def _element_end(window: bytes, name: bytes, position: int) -> int:
    """The offset of the end tag closing a raw-text element, whose content holds no markup."""

    match = re.compile(rb"</" + re.escape(name) + rb"(?=[\s/>])").search(window, position)
    return -1 if match is None else match.start()


def declared_label(data: bytes) -> str | None:
    """Scan only the ASCII syntax of a page's opening bytes."""

    window = data[:_DECLARATION_BYTES].lower()
    position = 0
    while (start := window.find(b"<", position)) >= 0:
        if window.startswith(b"<!--", start):
            end = window.find(b"-->", start + 4)
            if end < 0:
                return None
            position = end + 3
            continue
        tag = _TAG.match(window, start)
        if tag is None:
            position = start + 1
            continue
        position = tag.end()
        if tag[1] in _RAW_TEXT and not tag[0].endswith(b"/>"):
            end = _element_end(window, tag[1], position)
            if end < 0:
                return None
            position = end
            continue
        if tag[1] != b"meta":
            continue
        attributes: dict[bytes, bytes] = {}
        for match in _ATTRIBUTE.finditer(window, tag.end(1), position - 1):
            attributes.setdefault(match[1], match[2] or match[3] or match[4] or b"")
        label = attributes.get(b"charset")
        if label is None and attributes.get(b"http-equiv") == b"content-type":
            parameter = _PARAMETER.search(attributes.get(b"content", b""))
            if parameter:
                label = parameter[1] or parameter[2] or parameter[3]
        if label and label.isascii():
            return label.decode("ascii").strip(_ASCII_SPACE)
    return None
