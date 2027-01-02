"""Recognize a frontend title request and supply its empty result."""

from typing import Final

from gideon.api import searchquery

# Open WebUI v0.11.3, backend/open_webui/config.py. Re-read for contract row 7 at a frontend pin bump.
TITLE_TELL: Final = "### Task:\nGenerate a concise title summarizing the chat history."
EMPTY_TITLE_TEXT: Final = "{}"


def is_title_text(text: str | None) -> bool:
    return text is not None and text.startswith(TITLE_TELL)


def is_title_call(body: bytes) -> bool:
    """Only a whole reply can be a title task, even when a streamed turn quotes the template."""

    return is_title_text(searchquery.whole_call_text(body))


def answer_body(model_id: str, created: int) -> bytes:
    """Give the frontend an empty title object as the assistant's text."""

    return searchquery.own_completion(
        EMPTY_TITLE_TEXT, model_id, created, completion_id="chatcmpl-gideon-title"
    )
