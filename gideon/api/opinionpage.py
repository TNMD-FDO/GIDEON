"""Render the cited opinion and its fixed refusal pages with one browser policy."""

from base64 import b64encode
from hashlib import sha256
from html import escape
from typing import Final

PRODUCT: Final = "GIDEON"
FALLBACK_HEADING: Final = "Full text of the cited opinion"
NOTICE: Final = (
    "Only the text is shown, with the cited passage highlighted. "
    "Check whether the case still stands before relying on it."
)
NOT_FOUND_HEADING: Final = "Opinion not found"
NOT_FOUND_FIX: Final = "Ask the question again and open the source from the new answer."
UNAVAILABLE_HEADING: Final = "Opinion temporarily unavailable"
UNAVAILABLE_FIX: Final = "Try opening the opinion again in a few minutes."
NOT_SHOWN_HEADING: Final = "Opinion cannot be shown"
NOT_SHOWN_FIX: Final = "Look the case up by the citation in the answer."
NOT_PERMITTED_HEADING: Final = "Opinion not open to this account"
NOT_PERMITTED_FIX: Final = "Ask your administrator for access before opening this opinion."

# A separate scrolling area keeps even a wrapped citation above the passage.
STYLE: Final = """body {
    margin: 0;
    height: 100dvh;
    display: grid;
    grid-template-rows: auto 1fr;
    overflow-wrap: anywhere;
    font: 1rem/1.5 system-ui, sans-serif;
    color: #202438;
    background: white;
}
header { padding: 1rem; border-bottom: 1px solid #bbb; max-height: 40dvh; overflow: auto; }
h1 { margin: 0; font-size: 1.25rem; }
p { margin: .5rem 0 0; }
main { overflow: auto; padding: 1rem; }
article { max-width: 70ch; margin: auto; white-space: pre-wrap; font: 1.2rem/1.6 serif; }
mark { scroll-margin-top: 1rem; background: #ffe49a; color: inherit; }"""
_STYLE_HASH: Final = b64encode(sha256(STYLE.encode()).digest()).decode("ascii")
HEADERS: Final = {
    "Content-Security-Policy": (
        f"default-src 'none'; style-src 'sha256-{_STYLE_HASH}'; base-uri 'none'; "
        "form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
}


def _page(heading: str, message: str, body: str = "") -> str:
    title = escape(heading)
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{title}</title><style>{STYLE}</style></head>"
        f"<body><header>{PRODUCT}<h1>{title}</h1><p>{message}</p></header>{body}</body></html>"
    )


def opinion_page(citation: str, text: str, start: int, end: int) -> str:
    """Mark the checked character span before escaping changes its offsets."""
    body = (
        f"<main><article>{escape(text[:start])}"
        f'<mark id="passage">{escape(text[start:end])}</mark>'
        f"{escape(text[end:])}</article></main>"
    )
    return _page(citation or FALLBACK_HEADING, NOTICE, body)


def not_found_page() -> str:
    return _page(NOT_FOUND_HEADING, NOT_FOUND_FIX)


def unavailable_page() -> str:
    return _page(UNAVAILABLE_HEADING, UNAVAILABLE_FIX)


def not_shown_page() -> str:
    return _page(NOT_SHOWN_HEADING, NOT_SHOWN_FIX)


def not_permitted_page() -> str:
    return _page(NOT_PERMITTED_HEADING, NOT_PERMITTED_FIX)
