"""The pinned Open WebUI's feedback record as GIDEON reads it.

The list route and record were read from ``routers/evaluations.py`` and
``models/feedbacks.py`` at the pinned tag, the thumb integers and down reasons
from ``ResponseMessage.svelte`` and ``RateComment.svelte``. Three readers share
these shapes: the retention sweep's listing, the candidate packet's snapshot
read, and the nightly capture of rated Legal turns. Every reader here answers
what it found, so each caller keeps its own acceptance rule and refusal.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final
from urllib.parse import quote

FEEDBACK_LIST_ROUTE: Final[str] = "/api/v1/evaluations/feedbacks/list"
# An admin session may delete any account's row here; the frontend answers true.
FEEDBACK_DELETE_ROUTE: Final[str] = "/api/v1/evaluations/feedback"
FEEDBACK_DELETE_CONFIRMATION: Final[bool] = True
ITEMS_KEY: Final[str] = "items"
TOTAL_KEY: Final[str] = "total"
RATING_TYPE: Final[str] = "rating"
# The frontend's integers; a boolean is an int to Python and is refused.
RATING_VALUES: Final[Mapping[int, str]] = {1: "up", -1: "down"}
# The frontend's down words, in its order.
DOWN_REASONS: Final[tuple[str, ...]] = (
    "dont_like_the_style",
    "too_verbose",
    "not_helpful",
    "not_factually_correct",
    "didnt_fully_follow_instructions",
    "refused_when_it_shouldnt_have",
    "being_lazy",
    "other",
)

FEEDBACK_TABLE: Final[str] = "feedback"
CHAT_TABLE: Final[str] = "chat"
ID_KEY: Final[str] = "id"
USER_ID_KEY: Final[str] = "user_id"
TYPE_KEY: Final[str] = "type"
CREATED_AT_KEY: Final[str] = "created_at"
UPDATED_AT_KEY: Final[str] = "updated_at"
DATA_KEY: Final[str] = "data"
META_KEY: Final[str] = "meta"
SNAPSHOT_KEY: Final[str] = "snapshot"
RATING_KEY: Final[str] = "rating"
REASON_KEY: Final[str] = "reason"
MODEL_ID_KEY: Final[str] = "model_id"
CHAT_ID_KEY: Final[str] = "chat_id"
CHAT_PRESENT_KEY: Final[str] = "chat_present"
MESSAGE_ID_KEY: Final[str] = "message_id"
ANSWER_KEY: Final[str] = "answer"
ANSWER_ROLE_KEY: Final[str] = "answer_role"
QUESTION_KEY: Final[str] = "question"
UNREADABLE_KEY: Final[str] = "unreadable"
READ_SECOND_KEY: Final[str] = "read_second"

# The snapshot holds the whole chat object, whose own ``chat`` field keeps
# the message map by id; the rated message names its question by parentId.
SNAPSHOT_MESSAGES_PATH: Final[tuple[str, ...]] = ("chat", "chat", "history", "messages")
_SNAPSHOT_MESSAGES: Final[str] = "".join(f"->'{key}'" for key in SNAPSHOT_MESSAGES_PATH)
CONTENT_KEY: Final[str] = "content"
ROLE_KEY: Final[str] = "role"
PARENT_ID_KEY: Final[str] = "parentId"
START_VARIABLE: Final[str] = "snapshot_start"
END_VARIABLE: Final[str] = "snapshot_end"
ID_SHAPE: Final = re.compile(r"[A-Za-z0-9_-]{1,128}")


@dataclass(frozen=True, slots=True, repr=False)
class ListedItem:
    """The raw values selected from one listed item, ``None`` where absent.

    A stored reason is whatever a client posted, so the repr names the type alone.
    """

    type: object = None
    id: object = None
    user_id: object = None
    created_at: object = None
    updated_at: object = None
    rating: object = None
    reason: object = None
    model_id: object = None
    chat_id: object = None
    message_id: object = None

    def __repr__(self) -> str:
        return type(self).__name__


def page_path(page: int) -> str:
    return f"{FEEDBACK_LIST_ROUTE}?page={page}"


def delete_path(feedback_id: str) -> str:
    return f"{FEEDBACK_DELETE_ROUTE}/{quote(feedback_id, safe='')}"


def read_envelope(body: object) -> tuple[list[object], int] | None:
    if not isinstance(body, Mapping):
        return None
    items = body.get(ITEMS_KEY)
    total = body.get(TOTAL_KEY)
    if not isinstance(items, list) or isinstance(total, bool) or not isinstance(total, int):
        return None
    return items, total


def read_listed_item(item: object) -> ListedItem:
    if not isinstance(item, Mapping):
        return ListedItem()
    data = item.get(DATA_KEY)
    meta = item.get(META_KEY)
    data_fields = data if isinstance(data, Mapping) else {}
    meta_fields = meta if isinstance(meta, Mapping) else {}
    return ListedItem(
        type=item.get(TYPE_KEY),
        id=item.get(ID_KEY),
        user_id=item.get(USER_ID_KEY),
        created_at=item.get(CREATED_AT_KEY),
        updated_at=item.get(UPDATED_AT_KEY),
        rating=data_fields.get(RATING_KEY),
        reason=data_fields.get(REASON_KEY),
        model_id=data_fields.get(MODEL_ID_KEY),
        chat_id=meta_fields.get(CHAT_ID_KEY),
        message_id=meta_fields.get(MESSAGE_ID_KEY),
    )


def decode_rating(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return RATING_VALUES.get(value)


def decode_reason(rating: str, value: object) -> str | None:
    if rating == "down" and isinstance(value, str) and value in DOWN_REASONS:
        return value
    return None


def snapshot_statement(start: int, end: int) -> str:
    """Build the one-row-per-rating query for a half-open time window."""

    for name, value in (("start", start), ("end", end)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{name} must be a non-negative integer")
    return f"""\\set {START_VARIABLE} {start}
\\set {END_VARIABLE} {end}
WITH selected AS (
    SELECT
        {ID_KEY},
        {CREATED_AT_KEY},
        {DATA_KEY}->'{RATING_KEY}' AS {RATING_KEY},
        {DATA_KEY}->'{REASON_KEY}' AS {REASON_KEY},
        {DATA_KEY}->>'{MODEL_ID_KEY}' AS {MODEL_ID_KEY},
        {META_KEY}->>'{CHAT_ID_KEY}' AS {CHAT_ID_KEY},
        {META_KEY}->>'{MESSAGE_ID_KEY}' AS {MESSAGE_ID_KEY},
        {SNAPSHOT_KEY}{_SNAPSHOT_MESSAGES} AS messages
    FROM {FEEDBACK_TABLE}
    WHERE {TYPE_KEY} = '{RATING_TYPE}'
      AND {CREATED_AT_KEY} >= :{START_VARIABLE}
      AND {CREATED_AT_KEY} < :{END_VARIABLE}
), rated AS (
    SELECT
        {ID_KEY},
        {CREATED_AT_KEY},
        {RATING_KEY},
        {REASON_KEY},
        {MODEL_ID_KEY},
        {CHAT_ID_KEY},
        {MESSAGE_ID_KEY},
        messages,
        messages->{MESSAGE_ID_KEY} AS rated_message
    FROM selected
)
SELECT json_build_object(
    '{ID_KEY}', {ID_KEY},
    '{CREATED_AT_KEY}', {CREATED_AT_KEY},
    '{RATING_KEY}', {RATING_KEY},
    '{REASON_KEY}', {REASON_KEY},
    '{MODEL_ID_KEY}', {MODEL_ID_KEY},
    '{CHAT_ID_KEY}', {CHAT_ID_KEY},
    '{MESSAGE_ID_KEY}', {MESSAGE_ID_KEY},
    '{ANSWER_KEY}', rated_message->>'{CONTENT_KEY}',
    '{ANSWER_ROLE_KEY}', rated_message->>'{ROLE_KEY}',
    '{QUESTION_KEY}', messages->(rated_message->>'{PARENT_ID_KEY}')->>'{CONTENT_KEY}'
)::text
FROM rated
ORDER BY {CREATED_AT_KEY}, {ID_KEY};"""


def capture_statement(model_id: str) -> str:
    """Build a model's capture query with a clock line before the rating lines."""

    if not isinstance(model_id, str) or not ID_SHAPE.fullmatch(model_id):
        raise ValueError("model_id must be id-shaped")

    # CASE guards JSON extraction even if Postgres inlines the classification.
    # The question and answer stay JSON values, so the decoder reads an object
    # or array there as unreadable instead of as its JSON text. Line breaks in
    # the JSON whitespace are stripped; escapes inside strings stay intact.
    return f"""WITH classified AS (
    SELECT {ID_KEY}, {CREATED_AT_KEY}, {UPDATED_AT_KEY}, {DATA_KEY}, {META_KEY}, {SNAPSHOT_KEY},
        CASE
            WHEN {DATA_KEY} IS NULL THEN NULL
            WHEN NOT pg_input_is_valid({DATA_KEY}::text, 'jsonb') THEN false
            WHEN {DATA_KEY}->>'{MODEL_ID_KEY}' = '{model_id}' THEN
                CASE
                    WHEN ({META_KEY} IS NOT NULL AND NOT pg_input_is_valid({META_KEY}::text, 'jsonb'))
                      OR ({SNAPSHOT_KEY} IS NOT NULL AND NOT pg_input_is_valid({SNAPSHOT_KEY}::text, 'jsonb'))
                    THEN false
                    ELSE true
                END
        END AS readable
    FROM {FEEDBACK_TABLE}
    WHERE {TYPE_KEY} = '{RATING_TYPE}'
)
SELECT translate(payload::text, chr(10) || chr(13), '')
FROM (
    SELECT 0 AS line_order, NULL AS {CREATED_AT_KEY}, NULL AS {ID_KEY},
        json_build_object('{READ_SECOND_KEY}', floor(extract(epoch FROM statement_timestamp()))::bigint) AS payload
    UNION ALL
    SELECT 1, {CREATED_AT_KEY}, {ID_KEY},
        CASE WHEN readable THEN (
            SELECT json_build_object(
                '{ID_KEY}', {ID_KEY},
                '{CREATED_AT_KEY}', {CREATED_AT_KEY},
                '{UPDATED_AT_KEY}', {UPDATED_AT_KEY},
                '{RATING_KEY}', {DATA_KEY}->'{RATING_KEY}',
                '{REASON_KEY}', {DATA_KEY}->'{REASON_KEY}',
                '{MODEL_ID_KEY}', {DATA_KEY}->>'{MODEL_ID_KEY}',
                '{CHAT_ID_KEY}', {CHAT_ID_KEY},
                '{CHAT_PRESENT_KEY}', CASE WHEN {CHAT_ID_KEY} IS NOT NULL THEN EXISTS (
                    SELECT 1 FROM {CHAT_TABLE} WHERE {CHAT_TABLE}.{ID_KEY} = snapshot_fields.{CHAT_ID_KEY}
                ) END,
                '{MESSAGE_ID_KEY}', {MESSAGE_ID_KEY},
                '{ANSWER_KEY}', rated_message->'{CONTENT_KEY}',
                '{ANSWER_ROLE_KEY}', rated_message->>'{ROLE_KEY}',
                '{QUESTION_KEY}', messages->(rated_message->>'{PARENT_ID_KEY}')->'{CONTENT_KEY}'
            )
            FROM (
                SELECT {SNAPSHOT_KEY}{_SNAPSHOT_MESSAGES} AS messages,
                    {META_KEY}->>'{CHAT_ID_KEY}' AS {CHAT_ID_KEY},
                    {META_KEY}->>'{MESSAGE_ID_KEY}' AS {MESSAGE_ID_KEY}
            ) AS snapshot_fields
            CROSS JOIN LATERAL (SELECT messages->{MESSAGE_ID_KEY} AS rated_message) AS rated
        )
        ELSE json_build_object('{ID_KEY}', {ID_KEY}, '{UNREADABLE_KEY}', true)
        END
    FROM classified
    WHERE readable IS NOT NULL
) AS lines
ORDER BY line_order, {CREATED_AT_KEY}, {ID_KEY};"""
