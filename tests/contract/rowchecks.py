"""Frontend dependency rows and checks over observed HTTP replies and table rows."""

import re
from collections.abc import Iterable, Mapping
from types import MappingProxyType
from typing import NamedTuple

UPLOAD = "A file's upload"
ADD = "A file added to a knowledge base"
REMOVE = "A file removed from a knowledge base"
DELETION = "A file's deletion"
SHARED = "A knowledge base shared"
UNSHARED = "A knowledge base unshared"
DELETED_CHAT = "A deleted chat's files"


class Row(NamedTuple):
    routes: tuple[str, ...]
    keys: tuple[str, ...] = ()
    words: tuple[str, ...] = ()
    columns: tuple[str, ...] = ()


_FILE = ("file.id", "file.user_id")
_MEMBERSHIP = ("knowledge_file.knowledge_id", "knowledge_file.file_id")
_DELETE = "DELETE /api/v1/files/{id}"
_ACCESS = ("POST /api/v1/knowledge/{id}/access/update", "GET /api/v1/knowledge/{id}")
_GRANTS = ("access_grants", "principal_type", "principal_id", "permission", "id", "detail")

ROWS = MappingProxyType({
    UPLOAD: Row(
        ("POST /api/v1/files/", "GET /api/v1/files/{id}/process/status"),
        ("id", "status"), ("pending", "processing", "completed", "failed"), _FILE,
    ),
    ADD: Row(
        ("POST /api/v1/files/", "POST /api/v1/knowledge/{id}/file/add"), ("id",),
        columns=(*_MEMBERSHIP, "knowledge_file.user_id", "knowledge_file.created_at"),
    ),
    REMOVE: Row(
        ("POST /api/v1/knowledge/{id}/file/remove",),
        words=("delete_file=false",), columns=(*_MEMBERSHIP, *_FILE),
    ),
    DELETION: Row(
        (_DELETE, "GET /api/v1/files/{id}", "GET /api/v1/knowledge/{id}/files",
         "POST /api/v1/chats/new", "GET /api/v1/chats/{id}"),
        ("user_id", "items", "id", "updated_at", "chat", "files", "history", "messages", "type"),
        ("file",), (*_MEMBERSHIP, "knowledge.id", *_FILE),
    ),
    SHARED: Row(
        (*_ACCESS, "GET /api/v1/users/default/permissions"), (*_GRANTS, "sharing", "public_knowledge"),
        ("user", "group", "read", "write"),
    ),
    UNSHARED: Row(_ACCESS, _GRANTS, ("read", "write")),
    DELETED_CHAT: Row(
        ("POST /api/chat/completions", "DELETE /api/v1/chats/{id}", "GET /api/v1/chats/{id}", _DELETE),
        ("user_message", "files", "id", "type"), ("file",), ("chat_file.chat_id", "chat_file.file_id", *_FILE),
    ),
})


class RowFailure(AssertionError):
    def __init__(self, row: str, kind: str, thing: str) -> None:
        self.row = row
        self.kind = kind
        self.thing = thing
        super().__init__(f'frontend contract row "{row}": {kind} {thing}')


def check_statement(row: str, returncode: int, stderr: str) -> None:
    if returncode == 0:
        return
    # Quote only identifiers from the contract, even when psql echoes the query.
    match = re.search(r'ERROR:\s+(?:column|relation) "([^"]+)"', stderr)
    if match:
        name = match[1].removeprefix("public.")
        for column in ROWS[row].columns:
            if name in (column, *column.split(".")):
                raise RowFailure(row, "column", name)
    raise RowFailure(row, "column", "psql statement failed")


def _upload_value(route: str, code: int, body: object, key: str) -> str:
    if code != 200:
        raise RowFailure(UPLOAD, "route", f"{route} returned {code}")
    if not isinstance(body, Mapping) or key not in ROWS[UPLOAD].keys:
        raise RowFailure(UPLOAD, "key", key)
    value = body.get(key)
    if not isinstance(value, str):
        raise RowFailure(UPLOAD, "key", key)
    return value


def check_upload(code: int, body: object) -> str:
    row = ROWS[UPLOAD]
    file_id = _upload_value(row.routes[0], code, body, "id")
    if not re.fullmatch(
        r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", file_id,
    ):
        raise RowFailure(UPLOAD, "key", "id must be a lowercase UUID4")
    return file_id


def check_status(code: int, body: object) -> str:
    row = ROWS[UPLOAD]
    status = _upload_value(row.routes[1], code, body, "status")
    if status not in row.words:
        raise RowFailure(UPLOAD, "status word", "expected one of " + ", ".join(row.words))
    return status


def check_terminal(status: str, expected: str) -> None:
    if expected not in ("completed", "failed"):
        raise RowFailure(UPLOAD, "status word", "expected completed or failed")
    if status != expected:
        raise RowFailure(UPLOAD, "status word", f"expected {expected}")


def check_upload_file(files: Iterable[tuple[str, str]], file_id: str, uploader: str) -> None:
    if [owner for key, owner in files if key == file_id] != [uploader]:
        raise RowFailure(UPLOAD, "column", "file.id and file.user_id must identify the upload and uploader")


def check_add(code: int, *, via_upload: bool) -> None:
    if code != 200:
        route = ROWS[ADD].routes[0 if via_upload else 1]
        raise RowFailure(ADD, "route", f"{route} returned {code}")


def check_membership(
    memberships: Iterable[tuple[str, str, str, int]], knowledge_id: str, file_id: str, adder: str,
) -> None:
    matches = [(user, created) for base, key, user, created in memberships if (base, key) == (knowledge_id, file_id)]
    if len(matches) != 1:
        raise RowFailure(ADD, "column", "expected one knowledge_file.knowledge_id and knowledge_file.file_id pair")
    user, created = matches[0]
    if user != adder:
        raise RowFailure(ADD, "column", "knowledge_file.user_id must identify the adder")
    if type(created) is not int:
        raise RowFailure(ADD, "column", "knowledge_file.created_at must be a whole number")


def check_remove(
    code: int, memberships: Iterable[tuple[str, str, str, int]], files: Iterable[tuple[str, str]],
    file_id: str, *, kept: tuple[str, str, str, int] | None = None, owner: str | None = None,
) -> None:
    row = ROWS[REMOVE]
    if code != 200:
        raise RowFailure(REMOVE, "route", f"{row.routes[0]} returned {code}")
    remaining = [link for link in memberships if link[1] == file_id]
    if remaining != ([] if kept is None else [kept]):
        raise RowFailure(REMOVE, "column", "unexpected knowledge_file.knowledge_id for knowledge_file.file_id")
    owners = [user for key, user in files if key == file_id]
    if kept is None:
        if owners:
            raise RowFailure(REMOVE, "column", "file.id still present")
    elif owners != [owner]:
        raise RowFailure(REMOVE, "status word", f"{row.words[0]} must preserve file.id and file.user_id")


def check_delete(code: int, *, outsider: bool = False) -> None:
    if code != (404 if outsider else 200):
        caller = "outsider" if outsider else "owner or administrator"
        raise RowFailure(DELETION, "route", f"{_DELETE} as {caller} returned {code}")


def check_file_read(code: int, body: object, owner: str) -> None:
    if code != 200:
        raise RowFailure(DELETION, "route", f"{ROWS[DELETION].routes[1]} returned {code}")
    if not isinstance(body, Mapping) or body.get("user_id") != owner:
        raise RowFailure(DELETION, "key", "user_id must identify the owner")


def check_gone(code: int) -> None:
    if code != 404:
        raise RowFailure(DELETION, "status word", f"{ROWS[DELETION].routes[1]} expected 404 after deletion")


def check_deleted_file(
    files: Iterable[tuple[str, str]], memberships: Iterable[tuple[str, str, str, int]],
    bases: Iterable[tuple[str, str, int]], knowledge_id: str, file_id: str,
) -> None:
    if any(key == file_id for key, _ in files):
        raise RowFailure(DELETION, "column", "file.id still present")
    if any(link[1] == file_id for link in memberships):
        raise RowFailure(DELETION, "column", "knowledge_file.file_id still present")
    if not any(base[0] == knowledge_id for base in bases):
        raise RowFailure(DELETION, "column", "knowledge.id missing after deletion")


def check_listing_route(code: int) -> None:
    if code != 200:
        raise RowFailure(DELETION, "route", f"{ROWS[DELETION].routes[2]} returned {code}")


def check_listing(pages: Iterable[object], expected: set[str]) -> None:
    entries: list[object] = []
    ended = False
    for page in pages:
        items = page.get("items") if isinstance(page, Mapping) else None
        if not isinstance(items, list):
            raise RowFailure(DELETION, "key", "items must be a list")
        if ended and items:
            raise RowFailure(DELETION, "key", "items resumed after an empty page")
        ended = not items
        entries.extend(items)
    if not ended:
        raise RowFailure(DELETION, "key", "expected empty items past the last page")
    check_items(entries, expected)


def check_items(items: Iterable[object], expected: set[str]) -> None:
    identifiers: list[str] = []
    for item in items:
        identifier = item.get("id") if isinstance(item, Mapping) else None
        if not isinstance(identifier, str) or not identifier:
            raise RowFailure(DELETION, "key", "items entry lacks id")
        identifiers.append(identifier)
    if len(identifiers) != len(expected) or set(identifiers) != expected:
        raise RowFailure(DELETION, "key", "items must list every expected id exactly once")


def check_chat_record(code: int, body: object, chat_file: str, message_id: str, message_file: str) -> None:
    if code != 200:
        raise RowFailure(DELETION, "route", f"{ROWS[DELETION].routes[4]} returned {code}")
    if not isinstance(body, Mapping) or type(body.get("updated_at")) is not int:
        raise RowFailure(DELETION, "key", "updated_at must be a whole number")
    chat = body.get("chat")
    if not isinstance(chat, Mapping):
        raise RowFailure(DELETION, "key", "chat must be a mapping")
    history = chat.get("history")
    messages = history.get("messages") if isinstance(history, Mapping) else None
    message = messages.get(message_id) if isinstance(messages, Mapping) else None
    if not isinstance(message, Mapping):
        raise RowFailure(DELETION, "key", "chat.history.messages must contain the requested message")
    for path, source, expected in (
        ("chat.files", chat, chat_file),
        ("chat.history.messages[{id}].files", message, message_file),
    ):
        files = source.get("files")
        if not isinstance(files, list) or not any(
            isinstance(item, Mapping) and item.get("type") == "file" and item.get("id") == expected for item in files
        ):
            raise RowFailure(DELETION, "key", f"{path} must contain the expected file id")


def check_completion(code: int) -> None:
    if code != 200:
        raise RowFailure(DELETED_CHAT, "route", f"{ROWS[DELETED_CHAT].routes[0]} returned {code}")


def check_chat_links(links: Iterable[tuple[str, str]], chat_id: str, expected_file: str | None) -> None:
    linked = [file_id for chat, file_id in links if chat == chat_id]
    if linked != ([] if expected_file is None else [expected_file]):
        raise RowFailure(DELETED_CHAT, "column", "unexpected chat_file.file_id for chat_file.chat_id")


def check_chat_delete(confirmed: bool) -> None:
    if not confirmed:
        raise RowFailure(DELETED_CHAT, "route", f"{ROWS[DELETED_CHAT].routes[1]} was not confirmed")


def check_deleted_chat(code: int, not_found: Iterable[int]) -> None:
    if code not in not_found:
        raise RowFailure(DELETED_CHAT, "status word", f"{ROWS[DELETED_CHAT].routes[2]} expected not-found")


def check_chat_file(files: Iterable[tuple[str, str]], file_id: str, *, present: bool) -> None:
    if any(key == file_id for key, _ in files) != present:
        raise RowFailure(DELETED_CHAT, "column", "file.id must survive until the administrator deletes it")


def check_admin_delete(code: int) -> None:
    if code != 200:
        raise RowFailure(DELETED_CHAT, "route", f"{_DELETE} as administrator returned {code}")


def check_default_permissions(code: int, body: object) -> None:
    if code != 200:
        raise RowFailure(SHARED, "route", f"{ROWS[SHARED].routes[2]} returned {code}")
    sharing = body.get("sharing") if isinstance(body, Mapping) else None
    if not isinstance(sharing, Mapping) or sharing.get("public_knowledge") is not False:
        raise RowFailure(SHARED, "key", "sharing.public_knowledge must be false")


def _grant(row: str, item: object) -> tuple[str, str, str]:
    if not isinstance(item, Mapping):
        raise RowFailure(row, "key", "access_grants entry must be a mapping")
    principal, identifier, permission = item.get("principal_type"), item.get("principal_id"), item.get("permission")
    if not isinstance(principal, str) or not isinstance(identifier, str) or not isinstance(permission, str):
        raise RowFailure(row, "key", "access_grants requires principal_type, principal_id and permission")
    return principal, identifier, permission


def check_grants(row: str, code: int, body: object, expected: Iterable[Mapping[str, str]]) -> None:
    if code != 200:
        raise RowFailure(row, "route", f"{ROWS[row].routes[0]} returned {code}")
    grants = body.get("access_grants") if isinstance(body, Mapping) else None
    if not isinstance(grants, list):
        raise RowFailure(row, "key", "access_grants must be a list")
    observed = sorted(_grant(row, grant) for grant in grants)
    if any(identifier == "*" for _, identifier, _ in observed):
        raise RowFailure(row, "key", "access_grants retained a public principal_id")
    if observed != sorted(_grant(row, grant) for grant in expected):
        raise RowFailure(row, "key", "access_grants must match the retained principals and permissions")


def check_holder(row: str, code: int, body: object, knowledge_id: str) -> None:
    if code != 200:
        raise RowFailure(row, "status word", f"{ROWS[row].routes[1]} expected 200 for a holder")
    if not isinstance(body, Mapping) or body.get("id") != knowledge_id:
        raise RowFailure(row, "key", "id must identify the requested knowledge base")


def check_non_grantee(row: str, code: int, body: object, prohibited: str) -> None:
    if code != 401:
        raise RowFailure(row, "status word", f"{ROWS[row].routes[1]} expected 401 for a non-grantee")
    if not isinstance(body, Mapping) or body.get("detail") != prohibited:
        raise RowFailure(row, "status word", "detail must match the access-prohibited sentence")
