"""Shared managed turns for the pinned Open WebUI frontend.

Each managed turn first reads the signed-in caller's live model listing to
refresh the frontend's model cache. The post requires the model that read
showed.

The recipe relies on the pinned routes' behaviour: the managed completion
returns ``null`` and persists the turn, the chat list is the way to learn the
created chat id, and the stored history holds the answer as the service
released it (on a trip, the released prefix and the refusal). Deletion reports
a boolean, omitting the background-task key avoids follow-up work, and
the session token is not limited to an allowlist of endpoints.
Its four callers are ``gideon.evaluation.turns.run.ApiTurnDriver``, ``engine verify``'s
frontend case, ``tests/contract/search_sentinel.py``, and the new-chat case in
``tests/contract/owui_legal_pipe.py``. Each new-chat caller identifies its own turn's chat
through ``find_turn_chat`` — the one chat, among those new since the turn,
whose stored ``history.messages`` holds both minted ids — and deletes that
chat alone, so two sessions signed in as the one eval identity at once
neither read nor delete each other's records.
The follow-up form used by ``ApiTurnDriver`` names that chat and the answer
it replies to, sending the stored history before the new user message. It
reads the new messages by chat id, without another chat listing.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from http.client import HTTPException
from typing import Final, cast

from gideon.host import owui, owuifeedbackshapes, stack
from gideon.host.owui import Client, OwuiError, OwuiTimeout, Response
from gideon.host.render.api import API_SERVICE_NAME
from gideon.host.report import Problem, Timeout
from gideon.host.sysio import PathLike

PRODUCTION_RENDERED_DIR: Final = "/etc/gideon/rendered"
# Omitting ``page`` leaves the frontend's chat list unpaged, so the listing
# difference is the whole candidate set.
_CHAT_LIST_PATH: Final = "/api/v1/chats/list"
COMPLETIONS_PATH: Final = "/api/chat/completions"
# A chat the caller cannot read answers 401 with the not-found detail, the one
# status the route gives whether the chat never existed or belongs to another
# account; 404 is also admitted as a not-found response. The body's wording is
# the frontend's own and is not read.
NOT_FOUND_STATUSES: Final = (401, 404)
_DELETE_FIX: Final = "Delete the chat through the frontend, then retry."
_FIND_FIX: Final = (
    "List the account's chats through the frontend and delete the turn's chat "
    "by its prompt tag, then retry."
)


def logs_fix(rendered_dir: PathLike) -> str:
    """Return the command to read the frontend logs for this rendered stack."""

    return stack.logs_fix(rendered_dir, "open-webui")


@dataclass(frozen=True, slots=True)
class ListedModel:
    """The requested model confirmed in the signed-in caller's live listing."""

    id: str


@dataclass(frozen=True, slots=True)
class StoredTurn:
    """The stored user and assistant messages and any record problem."""

    assistant: Mapping[str, object] | None = field(default=None, repr=False)
    user: Mapping[str, object] | None = field(default=None, repr=False)
    problem: Problem | None = None


@dataclass(frozen=True, slots=True)
class TurnChat:
    """The chat identified for a turn, its stored messages, or a refusal.

    ``chat_id`` and ``stored`` are both set, or both ``None`` with ``problem``
    carrying the refusal; ``candidates`` counts the chats considered either way.
    """

    chat_id: str | None
    stored: StoredTurn | None
    candidates: int
    problem: Problem | None

    def refusal(self) -> Problem:
        """Why no chat was identified, for the caller's row or assertion."""

        return self.problem or Problem(
            "the turn's chat was not identified.", _FIND_FIX
        )


def _invalid(path: str) -> OwuiError:
    return OwuiError(f"Open WebUI returned an invalid response for {path}.")


def _decoded(path: str, response: Response) -> object | None:
    """The response's body, or a refusal naming the status that denied it."""

    if response.status < 200 or response.status >= 300:
        raise OwuiError(f"Open WebUI {path} returned HTTP {response.status}.")
    return response.body


def _json(client: Client, method: str, path: str) -> object | None:
    """One request whose success is its status; the decoded body, or a refusal."""

    return _decoded(path, client.request(method, path))


def signin(
    client_factory: Callable[..., Client], email: str, password: str
) -> str:
    """Sign in with a credential-free client and return its session token."""

    return client_factory().signin(email, password)


def chat_ids(client: Client) -> frozenset[str]:
    """Return the signed-in account's unpaged chat ids."""

    body = _json(client, "GET", _CHAT_LIST_PATH)
    if not isinstance(body, list):
        raise _invalid(_CHAT_LIST_PATH)
    identifiers: set[str] = set()
    for value in body:
        if not isinstance(value, Mapping):
            raise _invalid(_CHAT_LIST_PATH)
        identifier = value.get("id")
        if not isinstance(identifier, str) or not identifier:
            raise _invalid(_CHAT_LIST_PATH)
        identifiers.add(identifier)
    return frozenset(identifiers)


def require_listed_model(
    client: Client, model: str, *, rendered_dir: PathLike = PRODUCTION_RENDERED_DIR,
) -> ListedModel | Problem:
    """Refresh the model cache once and confirm the model is available to post."""

    try:
        ids = owui.list_live_model_ids(client)
    except OwuiError as exc:
        problem = exc.problem
    except (OSError, HTTPException):
        problem = "Open WebUI live model listing request failed."
    else:
        if model in ids:
            return ListedModel(model)
        return Problem(
            f"Open WebUI live model listing /api/models did not show {model}.",
            f"Run {stack.logs_fix(rendered_dir, API_SERVICE_NAME)}, then retry.",
        )
    return Problem(problem, logs_fix(rendered_dir))


def managed_turn(
    client: Client,
    *,
    listed_model: ListedModel,
    prompt: str,
    user_id: str,
    assistant_id: str,
    timestamp: int,
    features: Mapping[str, bool] | None = None,
    rendered_dir: PathLike = PRODUCTION_RENDERED_DIR,
    chat_id: str | None = None,
    parent_message_id: str | None = None,
    history_messages: Sequence[Mapping[str, str]] | None = None,
) -> Problem | None:
    """Submit a managed turn into a new or named chat and require ``null``.

    The new-chat form has ``parent_id`` null, the
    ``user_message`` with the two ids the caller mints, no
    ``session_id`` (that selects the background fan-out branch) and no
    ``background_tasks`` (absent, no title or tag task runs — one engine call).
    A follow-up names its chat and the previous assistant as both parent ids,
    and sends the chat's history before the new user message.
    ``features`` is the machine-caller mapping read by the completions route;
    when supplied it is carried under the top-level ``features`` key. A new
    chat without features retains the existing shape used by the API driver
    and ``engine verify``'s frontend case. A client bound expiry returns a
    ``Timeout`` problem.
    """

    if (chat_id is None) != (parent_message_id is None):
        raise ValueError("A managed follow-up requires both chat id and parent message id.")
    messages = [dict(message) for message in history_messages or ()]
    messages.append({"role": "user", "content": prompt})
    body = {
        "model": listed_model.id,
        "stream": True,
        "messages": messages,
        "parent_id": parent_message_id,
        "user_message": {
            "id": user_id,
            "role": "user",
            "content": prompt,
            "parentId": parent_message_id,
            "childrenIds": [assistant_id],
            "timestamp": timestamp,
            "models": [listed_model.id],
        },
        "id": assistant_id,
    }
    if chat_id is not None:
        body["chat_id"] = chat_id
    if features is not None:
        body["features"] = dict(features)
    return _post(client, body, rendered_dir)


def managed_regeneration(
    client: Client,
    *,
    listed_model: ListedModel,
    chat_id: str,
    user_id: str,
    previous_assistant_id: str,
    assistant_id: str,
    regeneration_prompt: str,
    before_post: Callable[[], None] | None = None,
    rendered_dir: PathLike = PRODUCTION_RENDERED_DIR,
) -> Problem | None:
    """Request a sibling answer to the stored question in a saved chat."""

    try:
        path, _, messages = _history(client, chat_id)
        question = messages.get(user_id)
        answer = messages.get(previous_assistant_id)
        if (
            not isinstance(question, Mapping)
            or question.get("id") != user_id
            or question.get("role") != "user"
            or not isinstance(answer, Mapping)
            or answer.get("role") != "assistant"
            or answer.get("parentId") != user_id
        ):
            raise _invalid(path)
        children = question.get("childrenIds")
        if (
            not isinstance(children, list)
            or not all(isinstance(child, str) and child for child in children)
            or previous_assistant_id not in children
        ):
            raise _invalid(path)
        chain = _parent_chain(path, messages, previous_assistant_id)
    except OwuiTimeout as exc:
        return Timeout(exc.problem, logs_fix(rendered_dir))
    except OwuiError as exc:
        return Problem(exc.problem, logs_fix(rendered_dir))

    if before_post is not None:
        before_post()
    return _post(client, {
        "model": listed_model.id,
        "stream": True,
        "messages": chain,
        "parent_id": question["parentId"],
        "user_message": {**question, "childrenIds": [*children, assistant_id]},
        "id": assistant_id,
        "chat_id": chat_id,
        "regeneration_prompt": regeneration_prompt,
    }, rendered_dir)


def _post(client: Client, body: Mapping[str, object], rendered_dir: PathLike) -> Problem | None:
    """Require a successful managed completion with a null body."""

    try:
        response = client.request("POST", COMPLETIONS_PATH, body)
    except OwuiTimeout as exc:
        return Timeout(exc.problem, logs_fix(rendered_dir))
    except OwuiError as exc:
        return Problem(exc.problem, logs_fix(rendered_dir))
    if response.status != 200:
        return Problem(
            f"Open WebUI {COMPLETIONS_PATH} returned HTTP {response.status}.",
            logs_fix(rendered_dir),
        )
    if response.body is not None:
        return Problem(
            "Open WebUI managed turn returned a non-null response body.",
            logs_fix(rendered_dir),
        )
    return None


def _record(
    path: str, body: object | None
) -> tuple[Mapping[str, object], Mapping[str, object]]:
    """The ``history`` and ``history.messages`` of one decoded chat record."""

    if not isinstance(body, Mapping):
        raise _invalid(path)
    chat = body.get("chat")
    if not isinstance(chat, Mapping):
        raise _invalid(path)
    history = chat.get("history")
    if not isinstance(history, Mapping):
        raise _invalid(path)
    messages = history.get("messages")
    if not isinstance(messages, Mapping):
        raise _invalid(path)
    return history, messages


def _history(
    client: Client, chat_id: str
) -> tuple[str, Mapping[str, object], Mapping[str, object]]:
    """Read a chat's record and return its path, ``history``, and ``history.messages``."""

    path = owuifeedbackshapes.chat_path(chat_id)
    history, messages = _record(path, _json(client, "GET", path))
    return path, history, messages


def candidate_messages(client: Client, chat_id: str) -> Mapping[str, object] | None:
    """Read one candidate chat's ``history.messages``, or ``None`` when it is gone.

    A not-found status is the skip: between the listing and this read another
    session deleted the chat it made, and the route reports that the same way
    it reports a chat this account never owned.
    """

    path = owuifeedbackshapes.chat_path(chat_id)
    response = client.request("GET", path)
    if response.status in NOT_FOUND_STATUSES:
        return None
    _history_value, messages = _record(path, _decoded(path, response))
    return messages


def _stored_messages(
    messages: Mapping[str, object],
    *,
    user_id: str,
    assistant_id: str,
    rendered_dir: PathLike,
) -> StoredTurn:
    """Apply the finished-and-error-free rules to two message ids in one record."""

    raw_assistant = messages.get(assistant_id)
    raw_user = messages.get(user_id)
    assistant = (
        cast(Mapping[str, object], raw_assistant)
        if isinstance(raw_assistant, Mapping)
        else None
    )
    user = cast(Mapping[str, object], raw_user) if isinstance(raw_user, Mapping) else None
    if assistant is None:
        return StoredTurn(
            assistant=None,
            user=user,
            problem=Problem(
                f"assistant message {assistant_id} is missing from the chat record.",
                logs_fix(rendered_dir),
            ),
        )
    if "error" in assistant:
        return StoredTurn(
            assistant=assistant,
            user=user,
            problem=Problem(
                f"assistant message {assistant_id} carries an error.",
                logs_fix(rendered_dir),
            ),
        )
    if assistant.get("done") is not True:
        return StoredTurn(
            assistant=assistant,
            user=user,
            problem=Problem(
                f"assistant message {assistant_id} is unfinished.",
                logs_fix(rendered_dir),
            ),
        )
    return StoredTurn(assistant=assistant, user=user)


def find_turn_chat(
    client: Client,
    *,
    ids_before: frozenset[str],
    user_id: str,
    assistant_id: str,
    rendered_dir: PathLike = PRODUCTION_RENDERED_DIR,
) -> TurnChat:
    """Identify a turn's own chat among those new since it, by its minted ids.

    The listing difference is the candidate filter — the pinned frontend
    has no route to find the chat holding a message id — and the read by id is
    the proof. Every candidate is read, so a second match is
    a refusal rather than an arbitrary first one, and a candidate another
    session has deleted since the listing is skipped, not raised.
    """

    candidate_ids = sorted(chat_ids(client) - ids_before)
    matches: list[tuple[str, StoredTurn]] = []
    vanished = 0
    for chat_id in candidate_ids:
        messages = candidate_messages(client, chat_id)
        if messages is None:
            vanished += 1
            continue
        if user_id not in messages or assistant_id not in messages:
            continue
        stored = _stored_messages(
            messages, user_id=user_id, assistant_id=assistant_id, rendered_dir=rendered_dir,
        )
        matches.append((chat_id, stored))
    if len(matches) == 1:
        matched_id, stored = matches[0]
        return TurnChat(matched_id, stored, len(candidate_ids), None)
    if not matches:
        return TurnChat(
            None,
            None,
            len(candidate_ids),
            Problem(
                f"the turn's chat was not found; {len(candidate_ids)} new chats, "
                f"{vanished} of them gone.",
                _FIND_FIX,
            ),
        )
    return TurnChat(
        None,
        None,
        len(candidate_ids),
        Problem(
            f"the turn's ids are in {len(matches)} of {len(candidate_ids)} new chats.",
            _FIND_FIX,
        ),
    )


def read_turn_chat(
    client: Client,
    chat_id: str,
    *,
    user_id: str,
    assistant_id: str,
    rendered_dir: PathLike = PRODUCTION_RENDERED_DIR,
) -> TurnChat:
    """Read a managed follow-up by its two minted ids in its named chat."""

    messages = candidate_messages(client, chat_id)
    if messages is None:
        return TurnChat(None, None, 1, Problem("the turn's chat was not found.", _FIND_FIX))
    if user_id not in messages and assistant_id not in messages:
        return TurnChat(None, None, 1, Problem("the named chat does not hold the turn's ids.", _FIND_FIX))
    stored = _stored_messages(messages, user_id=user_id, assistant_id=assistant_id, rendered_dir=rendered_dir)
    return TurnChat(chat_id, stored, 1, None)


def chat_history(client: Client, chat_id: str, assistant_id: str) -> list[dict[str, str]]:
    """Read role and content along the stored parent chain ending at an assistant."""

    path, _history_value, messages = _history(client, chat_id)
    return _parent_chain(path, messages, assistant_id)


def _parent_chain(path: str, messages: Mapping[str, object], assistant_id: str) -> list[dict[str, str]]:
    """Walk one branch of a decoded chat through the named answer."""

    chain: list[dict[str, str]] = []
    seen: set[str] = set()
    message_id: str | None = assistant_id
    while message_id is not None:
        if not message_id or message_id in seen:
            raise _invalid(path)
        seen.add(message_id)
        message = messages.get(message_id)
        if not isinstance(message, Mapping):
            raise _invalid(path)
        role, content = message.get("role"), message.get("content")
        if role not in ("user", "assistant") or not isinstance(content, str):
            raise _invalid(path)
        if not chain and role != "assistant":
            raise _invalid(path)
        parent_id = message.get("parentId")
        if "parentId" not in message or (parent_id is not None and (not isinstance(parent_id, str) or not parent_id)):
            raise _invalid(path)
        chain.append({"role": role, "content": content})
        message_id = parent_id
    chain.reverse()
    return chain


def stored_current(
    client: Client, chat_id: str, *, rendered_dir: PathLike = PRODUCTION_RENDERED_DIR,
) -> StoredTurn:
    """Read the current assistant message and its parent user message.

    The browser mints both ids, so the record's ``history.currentId`` names the
    assistant message and its ``parentId`` the user message it answers.
    """

    path, history, messages = _history(client, chat_id)
    current_id = history.get("currentId")
    if not isinstance(current_id, str) or not current_id:
        raise _invalid(path)
    raw_assistant = messages.get(current_id)
    if not isinstance(raw_assistant, Mapping):
        raise _invalid(path)
    parent_id = raw_assistant.get("parentId")
    if not isinstance(parent_id, str) or not parent_id:
        raise _invalid(path)
    return _stored_messages(
        messages, user_id=parent_id, assistant_id=current_id, rendered_dir=rendered_dir,
    )


def delete_chat(
    client: Client, chat_id: str, *, rendered_dir: PathLike = PRODUCTION_RENDERED_DIR,
) -> Problem | None:
    """Delete one chat and require Open WebUI's boolean success response."""

    path = owuifeedbackshapes.chat_path(chat_id)
    try:
        response = client.request("DELETE", path)
    except OwuiError as exc:
        return Problem(exc.problem, logs_fix(rendered_dir))
    if response.status != 200:
        return Problem(
            f"Open WebUI {path} returned HTTP {response.status} while deleting.",
            logs_fix(rendered_dir),
        )
    if response.body is not True:
        return Problem("Open WebUI did not confirm chat deletion.", _DELETE_FIX)
    return None
