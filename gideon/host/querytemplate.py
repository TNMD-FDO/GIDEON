"""Give the search query step only the last message sent with search on.

The frontend fills the prompt variable before the messages variable, so a
message holding a messages variable, entered through the prompt variable,
would pull earlier turns into the query step. The messages variable is
filled in one pass and never read again, so the last message entered through
it keeps any variable it holds as literal text, save the date and account
variables the frontend fills after it. The opening is how General's service
tells the query call, and the frame, last in the text, is what it reads the
message from.
"""

from typing import Final

OPENING: Final[str] = (
    "### GIDEON web search query step\n"
    "Write web search queries from one message, in its own words."
)
INSTRUCTIONS: Final[str] = (
    'Answer with one JSON object and nothing else, in the form {"queries": ["first query", "second query"]}.\n'
    "Build each query only from words that appear in the message below.\n"
    "Add no date, name, place, number, or fact that the message does not state.\n"
    'Answer {"queries": []} when the message needs no web search.'
)
FRAME_OPEN: Final[str] = "--- MESSAGE ---"
MESSAGE_VARIABLE: Final[str] = "{{MESSAGES:END:1}}"
FRAME_CLOSE: Final[str] = "--- END OF MESSAGE ---"
ROLE_PREFIX: Final[str] = "USER: "
TEMPLATE: Final[str] = (
    OPENING + "\n\n" + INSTRUCTIONS + "\n\n" + FRAME_OPEN + "\n" + MESSAGE_VARIABLE + "\n" + FRAME_CLOSE
)
