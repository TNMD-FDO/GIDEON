"""Files and matters against the pinned frontend on a throwaway stack.

Run with ``python3 -m unittest tests/contract/owui_files_matters.py``.
For a hand run from the checkout root, use
``sudo -H -u gh-runner env DOCKER_CONTEXT=gideon-runner python3 -B -m unittest tests/contract/owui_files_matters.py``
for the runner's daemon or ``sudo python3 -B -m unittest tests/contract/owui_files_matters.py``
for the system daemon. Both take the same stack lock.

An upload yields a file id, a processing outcome and a row owned by the uploader.
An add records who linked a file to a knowledge base and when.
A removal can keep the file or delete it with its other memberships.
Deletion depends on file access and the sweep's reads of bases and chats.
Sharing admits named users and group members while excluding outsiders.
Unsharing revokes the withdrawn readers' access on their next read.
Deleting a chat drops its file links and leaves the file for the sweep.
"""

import csv
import http.client
import io
import json
import sys
import time
import unittest
from contextlib import closing
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))

import owui_apply_manifest as manifest_contract
import rowchecks

from gideon.host import owui, owuitables, owuiturn
from gideon.host.render.owui import GENERAL_MODEL_ID


class _KnowledgeReader(owui.Client):
    """Keep the reply behind knowledge_read so a changed key can be named on the same read."""

    reply: owui.Response | None = None

    def request(self, method: str, path: str, body: object | None = None) -> owui.Response:
        self.reply = super().request(method, path, body)
        return self.reply


class FilesMattersContract(manifest_contract.FrontendContract):
    admin: owui.Client
    owner: owui.User
    grantee: owui.User
    owner_token: str
    grantee_token: str
    outsider_token: str
    member_token: str
    group: owui.Group

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        try:
            report = owui.bootstrap(
                manifest_contract.ContractHost(), manifest_contract.client_factory, cls.manifest(),
                rendered_dir=cls.stack.directory,
            )
            assert report.ok, report.problem
            fixture = cls()
            cls.admin = fixture.admin_session()
            cls.owner_token = fixture._users_group_token(cls.admin, "fictitious-owner")
            cls.grantee_token = fixture._users_group_token(cls.admin, "fictitious-grantee")
            cls.outsider_token = fixture._users_group_token(cls.admin, "fictitious-outsider")
            cls.member_token = fixture._users_group_token(cls.admin, "fictitious-member")
            accounts = {user.email: user for user in cls.admin.users_all()}
            cls.owner = accounts["fictitious-owner@example.invalid"]
            cls.grantee = accounts["fictitious-grantee@example.invalid"]
            member = accounts["fictitious-member@example.invalid"]
            cls.group = cls.admin.create_group("Fictitious readers", {})
            cls.admin.add_group_users(cls.group.id, [member.id])
            assert member.id in cls.admin.group_members(cls.group.id)
        except BaseException:
            cls.tearDownClass()
            raise

    def _rows(self, row: str, statement: str) -> list[list[str]]:
        result = self.stack.compose(
            "exec", "-T", "postgres", "psql", "-X", "-w", "-U", "postgres", "-d", "openwebui",
            "-v", "ON_ERROR_STOP=1", "-q", "--csv", "-t", "-f", "-", input=statement,
        )
        rowchecks.check_statement(row, result.returncode, result.stderr)
        return list(csv.reader(io.StringIO(result.stdout)))

    def _snapshot(self, row: str) -> owuitables.Snapshot:
        return owuitables.build_snapshot(*(self._rows(row, sql) for sql in owuitables.STATEMENTS.values()))

    def _delete_file(self, file_id: str) -> None:
        # A cleanup: a case that already deleted its file reads 404 here.
        response = self.admin.request("DELETE", f"/api/v1/files/{file_id}")
        self.assertIn(response.status, (200, 404))

    def _delete_knowledge(self, knowledge_id: str) -> None:
        response = self.admin.request("DELETE", f"/api/v1/knowledge/{quote(knowledge_id, safe='')}/delete")
        self.assertIn(response.status, (200, 404))

    def _created_id(self, body: object) -> str:
        identifier = body.get("id") if isinstance(body, dict) else None
        if not isinstance(identifier, str) or not identifier:
            self.fail("Expected a non-empty id in the creation reply.")
        return identifier

    def _owner_grants(self) -> list[dict[str, str]]:
        # The frontend's read check matches a read grant alone, so a write grant
        # without one leaves its holder refused at GET /api/v1/knowledge/{id}.
        return [
            {"principal_type": "user", "principal_id": self.owner.id, "permission": permission}
            for permission in ("write", "read")
        ]

    def _create_knowledge(self, name: str) -> str:
        response = self.admin.request("POST", "/api/v1/knowledge/create", {
            "name": name, "description": "Fictitious matter.",
            "access_grants": self._owner_grants(),
        })
        self.assertEqual(response.status, 200)
        knowledge_id = self._created_id(response.body)
        self.addCleanup(self._delete_knowledge, knowledge_id)
        return knowledge_id

    def _upload_into(self, knowledge_id: str | None, note: str = "Fictitious note.") -> owui.Response:
        boundary = "gideon-membership-boundary"
        metadata = json.dumps({"knowledge_id": knowledge_id} if knowledge_id else {})
        body = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="metadata"\r\n\r\n{metadata}\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="fictitious-note.txt"\r\n'
            f"Content-Type: text/plain\r\n\r\n{note}\r\n--{boundary}--\r\n"
        ).encode()
        with closing(http.client.HTTPConnection("127.0.0.1", manifest_contract.PORT, timeout=60)) as connection:
            connection.request("POST", "/api/v1/files/?process_in_background=false", body=body, headers={
                "Authorization": f"Bearer {self.owner_token}", "Content-Type": f"multipart/form-data; boundary={boundary}",
            })
            response = connection.getresponse()
            raw = response.read()
            return owui.Response(response.status, json.loads(raw) if response.status == 200 else None)

    def _file_in_two_bases(self) -> tuple[str, str, str, owuitables.Snapshot]:
        first = self._create_knowledge(f"Fictitious first {self._testMethodName}")
        second = self._create_knowledge(f"Fictitious second {self._testMethodName}")
        self.assertNotEqual(first, second)
        uploaded = self._upload_into(first)
        rowchecks.check_add(uploaded.status, via_upload=True)
        file_id = self._created_id(uploaded.body)
        self.addCleanup(self._delete_file, file_id)
        rowchecks.check_membership(self._snapshot(rowchecks.ADD).memberships, first, file_id, self.owner.id)
        owner = manifest_contract.client_factory(token=self.owner_token)
        added = owner.request("POST", f"/api/v1/knowledge/{quote(second, safe='')}/file/add", {"file_id": file_id})
        rowchecks.check_add(added.status, via_upload=False)
        snapshot = self._snapshot(rowchecks.ADD)
        rowchecks.check_membership(snapshot.memberships, second, file_id, self.owner.id)
        return first, second, file_id, snapshot

    def test_add(self) -> None:
        self._file_in_two_bases()

    def test_remove(self) -> None:
        first, second, file_id, before = self._file_in_two_bases()
        owner = manifest_contract.client_factory(token=self.owner_token)
        kept, = (link for link in before.memberships if link[:2] == (second, file_id))
        self.assertTrue((file_id, self.owner.id) in before.files, "Expected an owned file before removal.")
        form = {"file_id": file_id}
        response = owner.request("POST", f"/api/v1/knowledge/{quote(first, safe='')}/file/remove?delete_file=false", form)
        after = self._snapshot(rowchecks.REMOVE)
        rowchecks.check_remove(response.status, after.memberships, after.files, file_id, kept=kept, owner=self.owner.id)
        response = owner.request("POST", f"/api/v1/knowledge/{quote(second, safe='')}/file/remove", form)
        after = self._snapshot(rowchecks.REMOVE)
        rowchecks.check_remove(response.status, after.memberships, after.files, file_id)

    def _note(self, knowledge_id: str | None = None) -> str:
        uploaded = self._upload_into(knowledge_id, f"Fictitious note {uuid4()}.")
        self.assertEqual(uploaded.status, 200)
        file_id = self._created_id(uploaded.body)
        self.addCleanup(self._delete_file, file_id)
        return file_id

    def _cleanup_chat(self, owner: owui.Client, chat_id: str) -> None:
        response = owner.request("GET", f"/api/v1/chats/{quote(chat_id, safe='')}")
        if response.status not in owuiturn.NOT_FOUND_STATUSES:
            self.assertEqual(response.status, 200)
            self.assertIsNone(owuiturn.delete_chat(owner, chat_id))

    def _save_chat(self, owner: owui.Client, chat: dict[str, object]) -> str:
        created = owner.request("POST", "/api/v1/chats/new", {"chat": chat})
        self.assertEqual(created.status, 200)
        chat_id = self._created_id(created.body)
        self.addCleanup(self._cleanup_chat, owner, chat_id)
        return chat_id

    @staticmethod
    def _file_item(file_id: str) -> dict[str, str]:
        return {"type": "file", "id": file_id, "name": "fictitious-note.txt"}

    def _check_listing(self, knowledge_id: str, expected: set[str]) -> None:
        path = f"/api/v1/knowledge/{quote(knowledge_id, safe='')}/files"
        pages = []
        for page in (1, 2, 3):
            response = self.admin.request("GET", f"{path}?page={page}")
            rowchecks.check_listing_route(response.status)
            pages.append(response.body)
        # Prove the stop page before calling the sweep's walk, which waits for it.
        rowchecks.check_listing(pages, expected)
        try:
            items = self.admin.paged_items(path)
        except owui.OwuiError:
            raise rowchecks.RowFailure(rowchecks.DELETION, "key", "items could not be read by paged_items") from None
        rowchecks.check_items(items, expected)

    def test_deletion(self) -> None:
        owner = manifest_contract.client_factory(token=self.owner_token)
        outsider = manifest_contract.client_factory(token=self.outsider_token)
        base = self._create_knowledge("Fictitious sweep listing")
        # Cross the frontend's 30-item page boundary.
        members = [self._note(base) for _ in range(31)]
        self.assertEqual(len(set(members)), len(members))
        loose, chat_file, message_file = (self._note() for _ in range(3))
        self.assertEqual(len({loose, chat_file, message_file}), 3)

        target = f"/api/v1/files/{members[0]}"
        read = self.admin.request("GET", target)
        rowchecks.check_file_read(read.status, read.body, self.owner.id)
        self._check_listing(base, set(members))

        path = f"/api/v1/files/{loose}"
        rowchecks.check_delete(outsider.request("DELETE", path).status, outsider=True)
        read = self.admin.request("GET", path)
        rowchecks.check_file_read(read.status, read.body, self.owner.id)
        rowchecks.check_delete(owner.request("DELETE", path).status)
        rowchecks.check_gone(self.admin.request("GET", path).status)
        rowchecks.check_delete(self.admin.request("DELETE", target).status)
        snapshot = self._snapshot(rowchecks.DELETION)
        rowchecks.check_deleted_file(snapshot.files, snapshot.memberships, snapshot.knowledge_bases, base, members[0])

        message_id = str(uuid4())
        message = {
            "id": message_id, "role": "user", "content": "Fictitious sweep request.",
            "parentId": None, "childrenIds": [], "files": [self._file_item(message_file)],
        }
        chat_id = self._save_chat(owner, {
            "title": "Fictitious sweep record", "models": [GENERAL_MODEL_ID], "files": [self._file_item(chat_file)],
            "history": {"currentId": message_id, "messages": {message_id: message}}, "messages": [message],
        })
        record = self.admin.request("GET", f"/api/v1/chats/{quote(chat_id, safe='')}")
        rowchecks.check_chat_record(record.status, record.body, chat_file, message_id, message_file)

    def _chat_links(self) -> list[tuple[str, str]]:
        rows = self._rows(rowchecks.DELETED_CHAT, "SELECT chat_id, file_id FROM public.chat_file;")
        return [(chat, file) for chat, file in rows]

    def test_deleted_chat_files(self) -> None:
        owner = manifest_contract.client_factory(token=self.owner_token)
        file_id = self._note()
        self.assertIn(GENERAL_MODEL_ID, owui.list_live_model_ids(owner))
        chat_id = self._save_chat(owner, {
            "title": "Fictitious General contract", "models": [GENERAL_MODEL_ID],
            "history": {"currentId": None, "messages": {}}, "messages": [],
        })
        assistant_id = str(uuid4())
        prompt = "Summarize the fictitious note."
        files = [self._file_item(file_id)]
        completion = owner.request("POST", owuiturn.COMPLETIONS_PATH, {
            "model": GENERAL_MODEL_ID, "stream": False, "chat_id": chat_id,
            "id": assistant_id, "parent_id": None, "files": files,
            "messages": [{"role": "user", "content": prompt}],
            "user_message": {
                "id": str(uuid4()), "role": "user", "content": prompt, "parentId": None,
                "childrenIds": [assistant_id], "timestamp": int(time.time()), "models": [GENERAL_MODEL_ID],
                "files": files,
            },
        })
        rowchecks.check_completion(completion.status)
        rowchecks.check_chat_links(self._chat_links(), chat_id, file_id)
        rowchecks.check_chat_delete(owuiturn.delete_chat(owner, chat_id) is None)
        read = self.admin.request("GET", f"/api/v1/chats/{quote(chat_id, safe='')}")
        rowchecks.check_deleted_chat(read.status, owuiturn.NOT_FOUND_STATUSES)
        rowchecks.check_chat_links(self._chat_links(), chat_id, None)
        rowchecks.check_chat_file(self._snapshot(rowchecks.DELETED_CHAT).files, file_id, present=True)
        rowchecks.check_admin_delete(self.admin.request("DELETE", f"/api/v1/files/{file_id}").status)
        rowchecks.check_chat_file(self._snapshot(rowchecks.DELETED_CHAT).files, file_id, present=False)

    def _knowledge_read(self, row: str, token: str, knowledge_id: str) -> tuple[bool | None, owui.Response]:
        # The product's read runs first; its reply is kept so a changed reply
        # fails on the row's check rather than on the product's raise.
        reader = _KnowledgeReader(manifest_contract.BASE_URL, token=token)
        try:
            permitted: bool | None = reader.knowledge_read(knowledge_id)
        except owui.OwuiError:
            permitted = None
        if reader.reply is None:
            raise rowchecks.RowFailure(row, "route", f"{rowchecks.ROWS[row].routes[1]} was unreadable")
        return permitted, reader.reply

    def _check_holder(self, row: str, token: str, knowledge_id: str) -> None:
        permitted, reply = self._knowledge_read(row, token, knowledge_id)
        rowchecks.check_holder(row, reply.status, reply.body, knowledge_id)
        if permitted is not True:
            raise rowchecks.RowFailure(row, "status word", "expected knowledge_read to permit the holder")

    def _check_non_grantee(self, row: str, token: str, knowledge_id: str) -> None:
        permitted, reply = self._knowledge_read(row, token, knowledge_id)
        rowchecks.check_non_grantee(row, reply.status, reply.body, owui._ACCESS_PROHIBITED)
        if permitted is not False:
            raise rowchecks.RowFailure(row, "status word", "expected knowledge_read to refuse a non-grantee")

    def _update_access(self, knowledge_id: str, grants: list[dict[str, str]]) -> owui.Response:
        owner = manifest_contract.client_factory(token=self.owner_token)
        path = f"/api/v1/knowledge/{quote(knowledge_id, safe='')}/access/update"
        return owner.request("POST", path, {"access_grants": grants})

    def _shared_base(self) -> str:
        knowledge_id = self._create_knowledge(f"Fictitious sharing {self._testMethodName}")
        for token in (self.outsider_token, self.grantee_token):
            self._check_non_grantee(rowchecks.SHARED, token, knowledge_id)
        defaults = self.admin.request("GET", "/api/v1/users/default/permissions")
        rowchecks.check_default_permissions(defaults.status, defaults.body)
        retained = [
            *self._owner_grants(),
            {"principal_type": "user", "principal_id": self.grantee.id, "permission": "read"},
            {"principal_type": "group", "principal_id": self.group.id, "permission": "read"},
        ]
        public = {"principal_type": "user", "principal_id": "*", "permission": "read"}
        updated = self._update_access(knowledge_id, [*retained, public])
        rowchecks.check_grants(rowchecks.SHARED, updated.status, updated.body, retained)
        for token in (self.grantee_token, self.member_token):
            self._check_holder(rowchecks.SHARED, token, knowledge_id)
        self._check_non_grantee(rowchecks.SHARED, self.outsider_token, knowledge_id)
        return knowledge_id

    def test_share(self) -> None:
        self._shared_base()

    def test_unshare(self) -> None:
        knowledge_id = self._shared_base()
        retained = self._owner_grants()
        updated = self._update_access(knowledge_id, retained)
        rowchecks.check_grants(rowchecks.UNSHARED, updated.status, updated.body, retained)
        for token in (self.grantee_token, self.member_token):
            self._check_non_grantee(rowchecks.UNSHARED, token, knowledge_id)
        self._check_holder(rowchecks.UNSHARED, self.owner_token, knowledge_id)

    def test_upload(self) -> None:
        for expected, reply in (
            ("completed", {"status": 200, "text": "Fictitious note."}),
            ("failed", {"status": 422, "body": "Fictitious refusal."}),
        ):
            with self.subTest(expected=expected):
                owner, uploaded = self._upload_to_frontend(
                    "fictitious-note.txt", "text/plain", b"Fictitious note.", reply=reply, token=self.owner_token,
                )
                file_id = rowchecks.check_upload(uploaded.status, uploaded.body)
                self.addCleanup(self._delete_file, file_id)
                path = f"/api/v1/files/{file_id}/process/status?stream=false"
                deadline = time.monotonic() + manifest_contract.UPLOAD_STATUS_TIMEOUT_SECONDS
                while True:
                    response = owner.request("GET", path)
                    status = rowchecks.check_status(response.status, response.body)
                    if status in ("completed", "failed") or time.monotonic() >= deadline:
                        break
                    time.sleep(0.5)
                rowchecks.check_terminal(status, expected)
                rowchecks.check_upload_file(self._snapshot(rowchecks.UPLOAD).files, file_id, self.owner.id)


if __name__ == "__main__":
    unittest.main()
