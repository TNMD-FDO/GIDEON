"""Hosted observations of frontend files, memberships, sharing and chat links."""

import importlib.util
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4


def load_rowchecks() -> Any:
    path = Path(__file__).parent / "contract" / "rowchecks.py"
    spec = importlib.util.spec_from_file_location("rowchecks", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rowchecks = load_rowchecks()

_OWNER = {"principal_type": "user", "principal_id": "fictitious-writer", "permission": "write"}
_READER = {"principal_type": "user", "principal_id": "fictitious-reader", "permission": "read"}
_GROUP = {"principal_type": "group", "principal_id": "fictitious-group", "permission": "read"}
_PUBLIC = {"principal_type": "user", "principal_id": "*", "permission": "read"}
_PROHIBITED = "Fictitious refusal of matter access."


class FileChecks(unittest.TestCase):
    def test_dependency_rows_name_the_contract_module(self) -> None:
        document = Path(__file__).resolve().parents[1] / "docs" / "frontend-contract.md"
        section = document.read_text(encoding="utf-8").partition("\n## 2. ")[2].partition("\n## ")[0]
        rows = [line.removesuffix("|").split("|") for line in section.splitlines() if line.startswith("|")]
        for name in rowchecks.ROWS:
            with self.subTest(dependency=name):
                matches = [cells for cells in rows if len(cells) >= 5 and cells[2].strip() == f"**{name}**"]
                self.assertEqual(len(matches), 1, f"Expected one Dependency cell for {name}")
                self.assertIn("`tests/contract/owui_files_matters.py`", matches[0][-1])

    def test_upload(self) -> None:
        uploader = "fictitious-uploader"
        for terminal in ("completed", "failed"):
            with self.subTest(terminal=terminal):
                file_id = str(uuid4())
                self.assertEqual(rowchecks.check_upload(200, {"id": file_id}), file_id)
                for word in ("pending", "processing", terminal):
                    status = rowchecks.check_status(200, {"status": word})
                    self.assertEqual(status, word)
                rowchecks.check_terminal(status, terminal)
                rowchecks.check_statement(rowchecks.UPLOAD, 0, "")
                rowchecks.check_upload_file({(file_id, uploader)}, file_id, uploader)

    def test_upload_changes(self) -> None:
        file_id = str(uuid4())
        for kind, check, args, thing in (
            ("route", rowchecks.check_upload, (404, {"id": file_id}), "POST /api/v1/files/"),
            ("route", rowchecks.check_status, (404, {"status": "completed"}), "GET /api/v1/files/{id}/process/status"),
            ("key", rowchecks.check_upload, (200, {}), "id"),
            ("key", rowchecks.check_upload, (200, {"id": "A" + file_id[1:]}), "id"),
            ("key", rowchecks.check_upload, (200, {"id": file_id[:14] + "1" + file_id[15:]}), "id"),
            ("key", rowchecks.check_status, (200, {}), "status"),
            ("status word", rowchecks.check_status, (200, {"status": "complete"}), "completed"),
            ("status word", rowchecks.check_terminal, ("failed", "completed"), "completed"),
            ("column", rowchecks.check_statement,
             (rowchecks.UPLOAD, 3, 'ERROR:  column "user_id" does not exist'), "user_id"),
            ("column", rowchecks.check_upload_file, ([], file_id, "fictitious-owner"), "file.id"),
            ("column", rowchecks.check_upload_file,
             ([(file_id, "fictitious-outsider")], file_id, "fictitious-owner"), "file.user_id"),
        ):
            with self.subTest(kind=kind, thing=thing):
                with self.assertRaises(rowchecks.RowFailure) as caught:
                    check(*args)
                message = str(caught.exception)
                self.assertTrue(message.startswith(f'frontend contract row "{rowchecks.UPLOAD}": {kind} '))
                self.assertIn(thing, message)

    def test_add(self) -> None:
        rowchecks.check_add(200, via_upload=True)
        first = ("fictitious-first", "fictitious-file", "fictitious-adder", 12)
        rowchecks.check_membership([first], *first[:3])
        rowchecks.check_add(200, via_upload=False)
        second = ("fictitious-second", "fictitious-file", "fictitious-adder", 13)
        rowchecks.check_membership([first, second], *second[:3])

    def test_add_changes(self) -> None:
        # The add row holds no status word. The durable observation is the membership.
        link = ("fictitious-base", "fictitious-file", "fictitious-adder", 12)
        for via_upload, route in enumerate(rowchecks.ROWS[rowchecks.ADD].routes):
            with self.subTest(route=route):
                with self.assertRaises(rowchecks.RowFailure) as caught:
                    rowchecks.check_add(404, via_upload=via_upload == 0)
                self.assertTrue(str(caught.exception).startswith(f'frontend contract row "{rowchecks.ADD}": route {route}'))
        for check, args, column in (
            (rowchecks.check_statement, (rowchecks.ADD, 3, 'ERROR: column "knowledge_file.file_id" does not exist'),
             "knowledge_file.file_id"),
            (rowchecks.check_membership, ([], *link[:3]), "knowledge_file.file_id"),
            (rowchecks.check_membership, ([link, (*link[:3], 13)], *link[:3]), "knowledge_file.file_id"),
            (rowchecks.check_membership, ([link], *link[:2], "fictitious-outsider"), "knowledge_file.user_id"),
            (rowchecks.check_membership, ([(*link[:3], 1.5)], *link[:3]), "knowledge_file.created_at"),
        ):
            with self.subTest(column=column):
                with self.assertRaises(rowchecks.RowFailure) as caught:
                    check(*args)
                message = str(caught.exception)
                self.assertTrue(message.startswith(f'frontend contract row "{rowchecks.ADD}": column '))
                self.assertIn(column, message)

    def test_remove(self) -> None:
        file_id, owner = "fictitious-file", "fictitious-owner"
        kept = ("fictitious-second", file_id, owner, 13)
        unrelated = ("fictitious-first", "fictitious-other", owner, 14)
        rowchecks.check_remove(200, [kept, unrelated], [(file_id, owner)], file_id, kept=kept, owner=owner)
        rowchecks.check_remove(200, [unrelated], [(unrelated[1], owner)], file_id)

    def test_remove_changes(self) -> None:
        file_id, owner = "fictitious-file", "fictitious-owner"
        first = ("fictitious-first", file_id, owner, 12)
        second = ("fictitious-second", file_id, owner, 13)
        files = [(file_id, owner)]
        keep = {"kept": second, "owner": owner}
        row = rowchecks.ROWS[rowchecks.REMOVE]
        for kind, code, memberships, observed, options, thing in (
            ("route", 404, [], [], {}, row.routes[0]),
            ("column", 200, [first, second], files, keep, "knowledge_file.file_id"),
            ("column", 200, [], files, keep, "knowledge_file.file_id"),
            ("column", 200, [first], [], {}, "knowledge_file.file_id"),
            ("column", 200, [], files, {}, "file.id"),
            ("status word", 200, [second], [], keep, row.words[0]),
        ):
            with self.subTest(kind=kind, thing=thing):
                with self.assertRaises(rowchecks.RowFailure) as caught:
                    rowchecks.check_remove(code, memberships, observed, file_id, **options)
                message = str(caught.exception)
                self.assertTrue(message.startswith(f'frontend contract row "{rowchecks.REMOVE}": {kind} '))
                self.assertIn(thing, message)

    def test_deletion(self) -> None:
        owner, base = "fictitious-owner", "fictitious-base"
        items = [{"id": f"fictitious-file-{index}"} for index in range(31)]
        expected = {item["id"] for item in items}
        rowchecks.check_file_read(200, {"user_id": owner}, owner)
        rowchecks.check_listing_route(200)
        rowchecks.check_listing([{"items": items[:-1]}, {"items": items[-1:]}, {"items": []}], expected)
        rowchecks.check_items(items, expected)
        rowchecks.check_delete(404, outsider=True)
        rowchecks.check_file_read(200, {"user_id": owner}, owner)
        rowchecks.check_delete(200)
        rowchecks.check_gone(404)
        rowchecks.check_delete(200)
        rowchecks.check_deleted_file(
            [(item["id"], owner) for item in items[1:]],
            [(base, item["id"], owner, 12) for item in items[1:]], [(base, owner, 11)], base, items[0]["id"],
        )
        chat_item = {"type": "file", "id": "fictitious-chat-file"}
        message_item = {"type": "file", "id": "fictitious-message-file"}
        record = {"updated_at": 12, "chat": {
            "files": [chat_item], "history": {"messages": {"fictitious-message": {"files": [message_item]}}},
        }}
        rowchecks.check_chat_record(200, record, chat_item["id"], "fictitious-message", message_item["id"])

    def _assert_change(self, row: str, kind: str, check: Callable[..., None], *args: object, **kwargs: object) -> None:
        with self.assertRaises(rowchecks.RowFailure) as caught:
            check(*args, **kwargs)
        self.assertTrue(str(caught.exception).startswith(f'frontend contract row "{row}": {kind} '))

    def test_deletion_changes(self) -> None:
        row = rowchecks.DELETION
        owner, base, file_id = "fictitious-owner", "fictitious-base", "fictitious-file"
        items = [{"id": f"fictitious-file-{index}"} for index in range(31)]
        expected = {item["id"] for item in items}
        first, last = {"items": items[:-1]}, {"items": items[-1:]}
        empty: dict[str, list[dict[str, str]]] = {"items": []}
        for kind, check, args in (
            ("route", rowchecks.check_delete, (404,)),
            ("route", rowchecks.check_listing_route, (404,)),
            ("key", rowchecks.check_chat_record, (200, {"updated_at": True}, file_id, "fictitious-message", file_id)),
            ("status word", rowchecks.check_gone, (200,)),
            ("key", rowchecks.check_file_read, (200, {}, owner)),
            ("key", rowchecks.check_file_read, (200, {"user_id": "fictitious-outsider"}, owner)),
            ("key", rowchecks.check_listing, ([{"results": items}, empty], expected)),
            ("key", rowchecks.check_listing, ([first, {"items": [{}]}, empty], expected)),
            ("key", rowchecks.check_listing, ([first, last, last], expected)),
            ("key", rowchecks.check_listing, ([first, empty, empty], expected)),
            ("key", rowchecks.check_items, (items[:-1], expected)),
            ("column", rowchecks.check_deleted_file, ([], [(base, file_id, owner, 12)], [(base, owner, 11)], base, file_id)),
            ("column", rowchecks.check_deleted_file, ([], [], [], base, file_id)),
            ("column", rowchecks.check_deleted_file, ([(file_id, owner)], [], [(base, owner, 11)], base, file_id)),
        ):
            with self.subTest(check=check.__name__, kind=kind):
                self._assert_change(row, kind, check, *args)
        self._assert_change(row, "route", rowchecks.check_delete, 200, outsider=True)

        top = [{"type": "file", "id": "fictitious-chat-file"}]
        nested = [{"type": "file", "id": "fictitious-message-file"}]
        for location, files, attachments in (
            ("wrong chat id", nested, nested), ("wrong message id", top, top),
            ("empty chat", [], nested), ("empty message", top, []),
            ("wrong list type", top[0], nested), ("wrong item type", [{**top[0], "type": "image"}], nested),
        ):
            with self.subTest(location=location):
                record = {"updated_at": 12, "chat": {
                    "files": files, "history": {"messages": {"fictitious-message": {"files": attachments}}},
                }}
                self._assert_change(
                    row, "key", rowchecks.check_chat_record, 200, record,
                    top[0]["id"], "fictitious-message", nested[0]["id"],
                )

    def test_deleted_chat_files(self) -> None:
        chat, file_id = "fictitious-chat", "fictitious-note"
        unrelated = ("fictitious-other", file_id)
        rowchecks.check_completion(200)
        rowchecks.check_chat_links([(chat, file_id), unrelated], chat, file_id)
        rowchecks.check_chat_delete(True)
        rowchecks.check_deleted_chat(401, {401, 404})
        rowchecks.check_chat_links([unrelated], chat, None)
        rowchecks.check_chat_file([(file_id, "fictitious-owner")], file_id, present=True)
        rowchecks.check_admin_delete(200)
        rowchecks.check_chat_file([], file_id, present=False)

    def test_deleted_chat_files_changes(self) -> None:
        row = rowchecks.DELETED_CHAT
        chat, file_id = "fictitious-chat", "fictitious-file"
        link = (chat, file_id)
        for kind, check, args in (
            ("route", rowchecks.check_completion, (400,)),
            ("route", rowchecks.check_chat_delete, (False,)),
            ("route", rowchecks.check_admin_delete, (404,)),
            ("status word", rowchecks.check_deleted_chat, (200, {404})),
            ("column", rowchecks.check_chat_links, ([], chat, file_id)),
            ("column", rowchecks.check_chat_links, ([link, link], chat, file_id)),
            ("column", rowchecks.check_chat_links, ([link], chat, None)),
        ):
            with self.subTest(check=check.__name__, kind=kind):
                self._assert_change(row, kind, check, *args)
        self._assert_change(row, "column", rowchecks.check_chat_file, [], file_id, present=True)
        self._assert_change(row, "column", rowchecks.check_chat_file, [(file_id, "fictitious-owner")], file_id, present=False)

    def test_shared(self) -> None:
        row = rowchecks.SHARED
        rowchecks.check_default_permissions(200, {"sharing": {"public_knowledge": False}})
        body = {"access_grants": [{**_GROUP, "id": "fictitious-grant"}, _READER, _OWNER]}
        rowchecks.check_grants(row, 200, body, [_OWNER, _READER, _GROUP])
        rowchecks.check_holder(row, 200, {"id": "fictitious-base"}, "fictitious-base")
        rowchecks.check_non_grantee(row, 401, {"detail": _PROHIBITED}, _PROHIBITED)

    def test_shared_changes(self) -> None:
        row = rowchecks.SHARED
        retained = [_OWNER, _READER, _GROUP]
        wrong_type = {**_GROUP, "principal_type": "user"}
        wrong_permission = {**_READER, "permission": "write"}
        for kind, check, args in (
            ("route", rowchecks.check_default_permissions, (404, {})),
            ("key", rowchecks.check_default_permissions, (200, {"sharing": {}})),
            ("key", rowchecks.check_default_permissions, (200, {"sharing": {"public_knowledge": True}})),
            ("route", rowchecks.check_grants, (row, 404, {}, retained)),
            ("key", rowchecks.check_grants, (row, 200, {}, retained)),
            ("key", rowchecks.check_grants, (row, 200, {"access_grants": [_OWNER, _READER]}, retained)),
            ("key", rowchecks.check_grants, (row, 200, {"access_grants": [_OWNER, _READER, wrong_type]}, retained)),
            ("key", rowchecks.check_grants, (row, 200, {"access_grants": [_OWNER, wrong_permission, _GROUP]}, retained)),
            ("key", rowchecks.check_grants, (row, 200, {"access_grants": [*retained, _PUBLIC]}, retained)),
            ("key", rowchecks.check_holder, (row, 200, {}, "fictitious-base")),
            ("key", rowchecks.check_holder, (row, 200, {"id": "fictitious-other"}, "fictitious-base")),
            ("status word", rowchecks.check_holder, (row, 401, {"detail": _PROHIBITED}, "fictitious-base")),
            ("status word", rowchecks.check_non_grantee, (row, 200, {"id": "fictitious-base"}, _PROHIBITED)),
        ):
            with self.subTest(check=check.__name__, kind=kind):
                self._assert_change(row, kind, check, *args)

    def test_unshared(self) -> None:
        row = rowchecks.UNSHARED
        rowchecks.check_grants(row, 200, {"access_grants": [_OWNER]}, [_OWNER])
        rowchecks.check_non_grantee(row, 401, {"detail": _PROHIBITED}, _PROHIBITED)
        rowchecks.check_holder(row, 200, {"id": "fictitious-base"}, "fictitious-base")

    def test_unshared_changes(self) -> None:
        row = rowchecks.UNSHARED
        for kind, check, args in (
            ("route", rowchecks.check_grants, (row, 404, {}, [_OWNER])),
            ("key", rowchecks.check_grants, (row, 200, {"access_grants": [_OWNER, _READER]}, [_OWNER])),
            ("key", rowchecks.check_grants, (row, 200, {"access_grants": [_OWNER, _GROUP]}, [_OWNER])),
            ("status word", rowchecks.check_non_grantee, (row, 200, {"id": "fictitious-base"}, _PROHIBITED)),
            ("status word", rowchecks.check_non_grantee, (row, 401, {"detail": "Fictitious changed reply."}, _PROHIBITED)),
            ("status word", rowchecks.check_holder, (row, 401, {"detail": _PROHIBITED}, "fictitious-base")),
        ):
            with self.subTest(check=check.__name__, kind=kind):
                self._assert_change(row, kind, check, *args)

    def test_no_message_leaks(self) -> None:
        marker = "fictitious-private-value"
        private_grant = {**_READER, "principal_id": marker}
        body = {"detail": marker, "filename": marker + ".txt", "access_grants": [private_grant]}
        private_file = {"type": "file", "id": marker, "name": marker + ".txt"}
        record = {"updated_at": 12, "chat": {
            "files": [private_file], "history": {"messages": {marker: {"files": [private_file]}}},
        }}
        for check, args in (
            (rowchecks.check_upload, (404, body)),
            (rowchecks.check_upload, (200, {**body, "id": marker})),
            (rowchecks.check_status, (404, body)),
            (rowchecks.check_status, (200, {**body, "status": marker})),
            (rowchecks.check_terminal, (marker, "completed")),
            (rowchecks.check_upload_file, ([("fictitious-id", marker)], "fictitious-id", "fictitious-owner")),
            (rowchecks.check_statement, (rowchecks.UPLOAD, 3, f'ERROR: column "{marker}" does not exist')),
            (rowchecks.check_statement, (rowchecks.UPLOAD, 3, f'ERROR: column "id" does not exist\n{marker}')),
            (rowchecks.check_statement, (rowchecks.ADD, 3, f'ERROR: column "file_id" does not exist\n{marker}')),
            (rowchecks.check_membership, ([(marker, marker, marker, 12)], marker, marker, "fictitious-adder")),
            (rowchecks.check_remove, (200, [(marker, marker, marker, 12)], [], marker)),
            (rowchecks.check_remove, (200, [], [(marker, marker)], marker)),
            (rowchecks.check_delete, (404,)),
            (rowchecks.check_file_read, (200, {**body, "user_id": marker}, "fictitious-owner")),
            (rowchecks.check_gone, (200,)),
            (rowchecks.check_deleted_file, ([], [(marker, marker, marker, 12)], [], marker, marker)),
            (rowchecks.check_listing_route, (404,)),
            (rowchecks.check_listing, ([body], {marker})),
            (rowchecks.check_items, ([{**body, "id": marker}], {"fictitious-file"})),
            (rowchecks.check_chat_record, (200, {**body, "updated_at": marker}, marker, marker, marker)),
            (rowchecks.check_chat_record, (200, record, marker, marker, "fictitious-other")),
            (rowchecks.check_completion, (400,)),
            (rowchecks.check_chat_links, ([(marker, marker)], marker, None)),
            (rowchecks.check_chat_delete, (False,)),
            (rowchecks.check_deleted_chat, (200, {404})),
            (rowchecks.check_statement, (rowchecks.DELETED_CHAT, 3, f'ERROR: column "chat_id" does not exist\n{marker}')),
            (rowchecks.check_admin_delete, (404,)),
            (rowchecks.check_default_permissions, (200, {**body, "sharing": {"public_knowledge": marker}})),
            (rowchecks.check_grants, (rowchecks.SHARED, 200, body, [_READER])),
            (rowchecks.check_grants, (rowchecks.UNSHARED, 200, body, [_OWNER])),
            (rowchecks.check_holder, (rowchecks.SHARED, 200, {**body, "id": marker}, "fictitious-base")),
            (rowchecks.check_holder, (rowchecks.UNSHARED, 200, body, marker)),
            (rowchecks.check_non_grantee, (rowchecks.SHARED, 200, body, _PROHIBITED)),
            (rowchecks.check_non_grantee, (rowchecks.UNSHARED, 401, body, _PROHIBITED)),
        ):
            with self.subTest(check=check.__name__):
                with self.assertRaises(rowchecks.RowFailure) as caught:
                    check(*args)
                self.assertNotIn(marker, str(caught.exception))
        for present in (True, False):
            with self.assertRaises(rowchecks.RowFailure) as caught:
                rowchecks.check_chat_file([] if present else [(marker, marker)], marker, present=present)
            self.assertNotIn(marker, str(caught.exception))
