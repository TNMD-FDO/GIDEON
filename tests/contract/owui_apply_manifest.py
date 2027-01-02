"""The frontend contract: the apply manifest is desired state.

Runs on the self-hosted runner after ``mirror-images`` (never on a hosted
runner: it needs Docker and the release registry's mirrored digests) as
``python3 -m unittest tests/contract/owui_apply_manifest.py`` — the file has
no ``test_`` prefix so the hosted pytest run never collects it.  It brings up
a throwaway Compose project (Postgres, Open WebUI, and a standard-library model
stub on loopback) in production order — Postgres, ``stores.converge``, then the
frontend — adds a Function by hand, pushes the rendered example manifest with
``owui.bootstrap``, and proves the added Function is removed and both Legal
Functions, both baseless model records, groups, and keys match. The live listing shows
General followed by Legal to the admin, the evaluation identity, and a users-group member.
A user outside the granted groups sees General alone and gets a model-not-found
response on a Legal request. The next push restores both hand-edited records and
the changed group and removes the added model. Another push changes nothing.
The Copy Action is listed only on Legal for a users-group member. Bootstrap
clears a hand attachment on General and removes and restores the Action as the
manifest changes.

It also proves that the rendered default model, model order, and disabled arena
are visible through signed-in config routes and return to their rendered values
after a frontend restart clears the panel edits. The banner list follows the
supplied set and starts empty after a restart.

The feedback cases list and delete another account's rating with the
break-glass session. After an account delete, the sweep case finds its rating
through the ids route and by id while the listing omits it and its chat is gone.
The capture cases check the notice boundary and concurrent switch writes.
The Legal rating case copies a rating and its update,
distinguishes unrated and unreadable rows, and reads the chat before and after
its owner deletes it. It also checks
that both reader roles are refused the question and answer, that the metrics role
reads only its granted columns and the session role none, and that the Postgres log
holds no text after a forced write failure.

The session reader retains socket access to GIDEON, lacks access to the frontend
database, creates no large object, and can only set a password that stays expired
until reconvergence clears it. The upload cases exercise the schema's guarded
attempt transitions, frontend file id binding, transaction rollback, row locking and role permissions.
The folder import cases check name ownership, atomic batches, path keys, the walk
seal, document identity shared with uploads, list outcomes and counts, table
permissions, and the server log after a refused batch.
The build hold cases exercise upload admission, generation state writes and the
worker's room readings against the same migrated record.
The matter cases check ownership events, litigation holds through ownership and
binding changes, both views, audit rows, reader and writer privileges, and the
frontend totals for users and a multi-page knowledge listing.

The frontend upload cases send text, audio and video/webm files to the stub
extraction hook, check a staged media refusal in the stored file, and prove
that zero-byte uploads and oversized decompressed document archives are
refused before reaching the hook.

Database access lists carry no PUBLIC privileges, connections outside the
roles' databases are refused, and the worker alone among the non-owner
application roles can create a temporary table. Reconvergence preserves the
access lists.

Environment: ``GIDEON_CONTRACT_REGISTRY`` (default ``127.0.0.1:5000``),
``GIDEON_CONTRACT_PORT`` (default ``18081``), and ``GIDEON_CONTRACT_LOCK_WAIT``
(seconds, default 900). For a hand run from the checkout root, use
``sudo -H -u gh-runner env DOCKER_CONTEXT=gideon-runner python3 -B -m unittest tests/contract/owui_apply_manifest.py``
for the runner's daemon, or ``sudo python3 -B -m unittest tests/contract/owui_apply_manifest.py``
for the system daemon. The two daemons do not see each other's projects.
The run takes the shared contract lock, clears both throwaway projects before
startup, and holds the lock through teardown.
"""

import ast
import hashlib
import http.client
import io
import json
import os
import secrets as token_secrets
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
import wave
import zipfile
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import ANY, Mock, patch
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import stackguard

import gideon
import gideon.host.secrets as secret_files
from gideon.evaluation.turns import browser, chromium, run
from gideon.host import (
    documentends,
    keepingrecord,
    keptturns,
    matterhold,
    matterimport,
    matterowners,
    owui,
    owuifeedbackshapes,
    owuiturn,
    partitiondrops,
    stores,
)
from gideon.host.announcements import Announcement
from gideon.host.audit import set_variable
from gideon.host.images import load_image_lock, parse_registry, reference
from gideon.host.index import generations, matters, room
from gideon.host.index import record as indexrecord
from gideon.host.models import HardwareProfile, load_models_lock, select_profile
from gideon.host.render import worker
from gideon.host.render.api import (
    EXTRACTION_SIZE_LIMIT_MB,
    TURN_READER_ROLE,
    UPLOAD_ROLE,
)
from gideon.host.render.owui import (
    ALLOWED_ENDPOINTS,
    AUDIO_STT_PLACEHOLDER_CONTENT_TYPE,
    BANNER_TIMESTAMP,
    BANNERS_ROUTE,
    BREAK_GLASS,
    EVAL_IDENTITY,
    GENERAL_CAPABILITIES,
    GENERAL_MODEL_ID,
    LEGAL_COPY_ID,
    LEGAL_COPY_NAME,
    LEGAL_PIPE_ID,
    SERVICE_GROUP,
    model_order_list,
)
from gideon.host.render.worker import METRICS_ROLE
from gideon.host.report import Problem
from gideon.host.site import group_name, load_site
from gideon.host.sysio import RealHost
from gideon.improvement import keptfeedback, owuifeedback
from gideon.improvement.feedback import DOWN_REASONS, FeedbackReading, FeedbackRecord
from gideon.parse import limits
from tools.turns.cli import TEST_ACCOUNT

_HOLD_LABEL = "corpus-2099-01-08"
_OTHER_COLLECTION = generations.generation_name("caselaw", _HOLD_LABEL, "fictitious-other")
_THIRD_COLLECTION = generations.generation_name("caselaw", _HOLD_LABEL, "fictitious-third")

MANIFEST = ROOT / "tests/fixtures/render/example/open-webui/manifest.yaml"
COMPOSE_TEMPLATE = ROOT / "tests/contract/compose.yaml"
STUB_TEMPLATE = ROOT / "tests/contract/sentinel/stub.py"
EXAMPLE_SITE = ROOT / "config/site.example.yaml"
REGISTRY = os.environ.get("GIDEON_CONTRACT_REGISTRY", "127.0.0.1:5000")
PORT = int(os.environ.get("GIDEON_CONTRACT_PORT", "18081"))
BASE_URL = f"http://127.0.0.1:{PORT}"
READY_ATTEMPTS = 90
HEALTHY_ATTEMPTS = 60
UPLOAD_STATUS_TIMEOUT_SECONDS = 60.0
_MODELS_CONFIG_ROUTE = "/api/v1/configs/models"

HAND_ADDED_FUNCTION = {
    "id": "hand_added",
    "name": "Hand Added",
    "content": "class Filter:\n    def __init__(self):\n        pass\n\n    def inlet(self, body, __user__=None):\n        return body\n",
    "meta": {"description": "contract probe"},
}
_BANNER = Announcement(
    "moon-observatory", "info", "The moon observatory will close at dusk.", True
)
_STRAY_BANNER = Announcement(
    "moon-arcade", "warning", "The moon arcade is out of tokens.", False
)


def _banner_row(announcement: Announcement) -> dict[str, object]:
    return {
        "id": announcement.id,
        "type": announcement.level,
        "content": announcement.text,
        "dismissible": announcement.dismissible,
        "timestamp": BANNER_TIMESTAMP,
    }


def stub_model_id() -> str:
    """Return the service model id the connection stub lists."""

    return GENERAL_MODEL_ID


def engine_served_name() -> str:
    """Return the selected generator's served name for a stray-row edit."""

    site_result = load_site(EXAMPLE_SITE)
    models_result = load_models_lock(ROOT / "models.lock")
    assert site_result.config is not None and not site_result.errors
    assert models_result.lock is not None and not models_result.errors
    profile = select_profile(models_result.lock, site_result.config.hardware_profile)
    assert isinstance(profile, HardwareProfile)
    generator = profile.model("generator")
    assert generator is not None
    return generator.serve.served_name


def image_references() -> dict[str, str]:
    lock = load_image_lock(ROOT / "images.lock").lock
    target = parse_registry(REGISTRY)
    assert lock is not None and target is not None
    return {pin.name: reference(target, pin) for pin in lock.images}


def _post_file(token: str, filename: str, content_type: str, contents: bytes) -> owui.Response:
    """Upload a fictitious file as a multipart form under a session bearer."""

    boundary = token_secrets.token_hex(24)
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode("ascii") + contents + f"\r\n--{boundary}--\r\n".encode("ascii")
    connection = http.client.HTTPConnection("127.0.0.1", PORT, timeout=15)
    try:
        connection.request("POST", "/api/v1/files/", body=body, headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Accept": "application/json",
        })
        response = connection.getresponse()
        return owui.Response(response.status, json.loads(response.read()))
    finally:
        connection.close()


def _media_uploads() -> tuple[tuple[str, str, bytes], ...]:
    """A silent WAV and invented binary WebM bytes for the media routes."""

    audio = io.BytesIO()
    with wave.open(audio, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(8000)
        wav.writeframes(b"\x00\x00" * 80)
    # The NUL and binary bytes keep the video on the frontend's media path.
    video = b"\x1a\x45\xdf\xa3\x00\xffFictitious video bytes."
    return (
        ("fictitious-silence.wav", "audio/wav", audio.getvalue()),
        ("fictitious-video.webm", "video/webm", video),
    )


class ContractStack:
    """The throwaway project: a temp directory holding the Compose file, secrets, and env."""

    def __init__(self, guard: stackguard.LockHandle) -> None:
        self.guard = guard
        self.directory = Path(tempfile.mkdtemp(prefix="gideon-ci-contract-"))
        self.turn_scripts = self.directory / "turns" / "scripts"
        self.turn_scripts.mkdir(parents=True)
        self.turn_verdicts = self.directory / "turns" / "verdicts"
        self.turn_verdicts.mkdir()
        self.secrets = self.directory / "secrets"
        self.secrets.mkdir(mode=0o700)
        self.site_path = self.directory / "site.yaml"
        shutil.copy(EXAMPLE_SITE, self.site_path)
        # Derive the password files from the release's role table so the
        # harness covers every role with a file.
        self.passwords = {
            "postgres_superuser_password": token_secrets.token_urlsafe(24),
            **{
                spec.secret_name: token_secrets.token_urlsafe(24)
                for spec in stores.ROLE_SPECS
                if spec.secret_name is not None
            },
            "webui_secret_key": token_secrets.token_urlsafe(24),
            "gideon_admin_password": token_secrets.token_urlsafe(24),
            "gideon_eval_password": token_secrets.token_urlsafe(24),
        }
        for name, value in self.passwords.items():
            path = self.secrets / name
            path.write_text(value + "\n")
            path.chmod(0o440)
        shutil.copy(COMPOSE_TEMPLATE, self.directory / "compose.yaml")
        shutil.copy2(STUB_TEMPLATE, self.directory / "stub.py")
        database_url = (
            f"postgresql://openwebui:{quote(self.passwords['postgres_openwebui_password'], safe='')}"
            "@postgres:5432/openwebui"
        )
        extraction_key = "contract-extraction-key"
        (self.directory / "open-webui.env").write_text(
            f"DATABASE_URL={database_url}\nWEBUI_ADMIN_PASSWORD={self.passwords['gideon_admin_password']}\n"
            f"EXTERNAL_DOCUMENT_LOADER_API_KEY={extraction_key}\n"
        )
        (self.directory / "open-webui.env").chmod(0o600)
        images = image_references()
        # Compose reads the project directory's .env for interpolation, so the
        # product's own invocations (stack.exec_argv) resolve the same values.
        (self.directory / ".env").write_text(
            f"POSTGRES_IMAGE={images['postgres']}\n"
            f"OPEN_WEBUI_IMAGE={images['open-webui']}\n"
            f"CONTRACT_PORT={PORT}\n"
            f"ALLOWED_ENDPOINTS={','.join(ALLOWED_ENDPOINTS)}\n"
            f"DEFAULT_MODELS={GENERAL_MODEL_ID}\n"
            f"MODEL_ORDER_LIST={model_order_list()}\n"
            "CONTRACT_API_KEY=contract-test-key\n"
            f"CONTRACT_EXTRACTION_KEY={extraction_key}\n"
            f"AUDIO_STT_SUPPORTED_CONTENT_TYPES={AUDIO_STT_PLACEHOLDER_CONTENT_TYPE}\n"
            f"RAG_FILE_MAX_SIZE={EXTRACTION_SIZE_LIMIT_MB}\n"
            "STUB_MODE=ok\n"
            f"STUB_MODEL_ID={stub_model_id()}\n"
        )

    def compose(
        self, *args: str, input: str | None = None, env: Mapping[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        argv = ["docker", "compose", "--project-directory", str(self.directory), "-f", str(self.directory / "compose.yaml"), *args]
        return subprocess.run(
            argv,
            input=input,
            env=None if env is None else {**os.environ, **env},
            capture_output=True,
            text=True,
            check=False,
            pass_fds=(self.guard.fd,),
        )

    def wait_healthy(self, service: str) -> None:
        for _ in range(HEALTHY_ATTEMPTS):
            result = self.compose("ps", "--all", "--format", "json")
            for line in result.stdout.splitlines():
                if not line.strip():
                    continue
                row = json.loads(line)
                if row.get("Service") == service and row.get("Health") == "healthy":
                    return
            time.sleep(5)
        raise AssertionError(f"{service} did not become healthy: {self.compose('logs', service).stdout[-2000:]}")

    def down(self) -> None:
        self.compose("down", "-v", "--remove-orphans")
        shutil.rmtree(self.directory, ignore_errors=True)


class ContractHost(RealHost):
    """The real host, except that ownership is not this harness's concern.

    The product writes every secret as ``root:gideon`` (v0.0.22); the job runs
    as the runner user, which may not give a file to root, and the stack's
    secrets live in a temporary directory only this process reads.
    """

    def chown(self, path: object, uid: int, gid: int) -> None:
        del path, uid, gid


def client_factory(*, api_key: str | None = None, token: str | None = None) -> owui.Client:
    return owui.Client(BASE_URL, api_key=api_key, token=token)


class FrontendContract(unittest.TestCase):
    """Share the throwaway stack lifecycle and session helpers."""

    guard: stackguard.LockHandle
    stack: ContractStack
    original_secrets_dir: Path
    signed_in_admin_token: str | None = None

    @classmethod
    def setUpClass(cls) -> None:
        cls.guard = stackguard.guard()
        try:
            cls.signed_in_admin_token = None
            cls.original_secrets_dir = secret_files.SECRETS_DIR
            cls.stack = ContractStack(cls.guard)
            # The product resolves secret paths at call time through the secrets
            # module; pointing that one constant at the stack's directory is the
            # harness's seam (never the real /etc/gideon/secrets).
            setattr(secret_files, "SECRETS_DIR", cls.stack.secrets)  # noqa: B010
            up = cls.stack.compose("up", "-d", "postgres")
            assert up.returncode == 0, up.stderr
            cls.stack.wait_healthy("postgres")
            converged = stores.converge(ContractHost(), cls.stack.directory, root=ROOT)
            assert converged.ok, converged.problem
            # Derived from the release's tables, so a new role or migration
            # moves the product and the fixture together, never this assertion.
            assert converged.created_roles == tuple(spec.name for spec in stores.ROLE_SPECS), converged
            assert converged.applied_migrations == tuple(
                sorted(path.stem for path in (ROOT / "migrations").glob("*.sql"))
            ), converged
            up = cls.stack.compose("up", "-d", "open-webui")
            assert up.returncode == 0, up.stderr
            ready = owui.wait_ready(client_factory(), attempts=READY_ATTEMPTS, sleep=time.sleep)
            assert ready.ok, f"{ready.problem} {cls.stack.compose('logs', 'open-webui').stdout[-2000:]}"
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            # Absent when the stack's construction itself raised.
            if hasattr(cls, "stack"):
                setattr(secret_files, "SECRETS_DIR", cls.original_secrets_dir)  # noqa: B010
                cls.stack.down()
        finally:
            cls.guard.release()

    @staticmethod
    def manifest() -> dict[str, object]:
        document = owui.load_manifest(ContractHost(), MANIFEST)
        return dict(document)

    def admin_token(self) -> str:
        # The pinned frontend admits 15 sign-ins per email in 3 minutes
        # (routers/auths.py's signin_rate_limiter, not configurable), so the
        # break-glass account signs in once per stack and the token is reused;
        # it survives the frontend restart case.
        cls = type(self)
        if cls.signed_in_admin_token is None:
            cls.signed_in_admin_token = owuiturn.signin(
                client_factory, BREAK_GLASS.email, self.stack.passwords["gideon_admin_password"]
            )
        return cls.signed_in_admin_token

    def admin_session(self) -> owui.Client:
        return client_factory(token=self.admin_token())

    def _bootstrap_admin(self) -> owui.Client:
        report = owui.bootstrap(ContractHost(), client_factory, self.manifest(), rendered_dir=self.stack.directory)
        self.assertTrue(report.ok, report.problem)
        return client_factory(api_key=(self.stack.secrets / "gideon_admin_api_key").read_text().strip())

    def _users_group_token(self, admin: owui.Client, name: str) -> str:
        site = load_site(self.stack.site_path).config
        assert site is not None
        groups = {group.name: group for group in admin.groups()}
        users_group = groups[group_name(site.auth.ldap.users_group)]
        password = token_secrets.token_urlsafe(24)
        user = admin.add_user(name, f"{name}@example.invalid", password, "user")
        self.assertEqual(user.role, "user")
        admin.add_group_users(users_group.id, [user.id])
        self.assertIn(user.id, admin.group_members(users_group.id))
        self.assertNotIn(user.id, admin.group_members(groups[SERVICE_GROUP].id))
        return owuiturn.signin(client_factory, user.email, password)

    def _clear_process_stub(self) -> None:
        (self.stack.turn_scripts / "process.json").unlink(missing_ok=True)
        (self.stack.turn_scripts / "process-name.txt").unlink(missing_ok=True)
        for path in self.stack.turn_verdicts.glob("process-*"):
            path.unlink()

    def _upload_to_frontend(
        self, filename: str, content_type: str, contents: bytes, *,
        reply: Mapping[str, object] | None = None, token: str | None = None,
    ) -> tuple[owui.Client, owui.Response]:
        self._clear_process_stub()
        self.addCleanup(self._clear_process_stub)
        (self.stack.turn_scripts / "process-name.txt").write_bytes(filename.encode("utf-8"))
        if reply is not None:
            (self.stack.turn_scripts / "process.json").write_text(json.dumps(dict(reply)), encoding="utf-8")
        if token is None:
            token = self.admin_token()
        return client_factory(token=token), _post_file(token, filename, content_type, contents)

    def _processed_file(self, reader: owui.Client, uploaded: owui.Response) -> Mapping[str, object]:
        """Wait for the background extraction's terminal status, then read the stored data."""

        self.assertEqual(uploaded.status, 200)
        assert isinstance(uploaded.body, dict)
        file_id = uploaded.body["id"]
        assert isinstance(file_id, str) and file_id
        path = f"/api/v1/files/{quote(file_id, safe='')}"
        deadline = time.monotonic() + UPLOAD_STATUS_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            response = reader.request("GET", f"{path}/process/status?stream=false")
            self.assertEqual(response.status, 200)
            assert isinstance(response.body, Mapping)
            status = response.body["status"]
            if status in ("completed", "failed"):
                stored = reader.request("GET", path)
                self.assertEqual(stored.status, 200)
                assert isinstance(stored.body, Mapping)
                data = stored.body["data"]
                assert isinstance(data, Mapping)
                self.assertEqual(data["status"], status)
                return data
            self.assertIn(status, ("pending", "processing"))
            time.sleep(0.5)
        self.fail(f"File did not reach a terminal status within {UPLOAD_STATUS_TIMEOUT_SECONDS:g} seconds.")

    def _base_models(self, admin: owui.Client) -> dict[str, dict[str, Any]]:
        base = admin.request("GET", "/api/v1/models/base")
        self.assertEqual(base.status, 200, base.body)
        assert isinstance(base.body, list)
        rows = {row["id"]: row for row in base.body}
        self.assertEqual(len(rows), len(base.body), "Duplicate model IDs in the base listing.")
        return rows

    def _assert_manifest_model_state(
        self, admin: owui.Client, admin_id: str, users_group_name: str, *,
        legal_description: str | None = None,
    ) -> None:
        """Hold both discovered model records and the empty preset listing to the manifest."""

        rendered_models = self.manifest()["models"]
        assert isinstance(rendered_models, list)
        self.assertCountEqual([row["id"] for row in rendered_models], [GENERAL_MODEL_ID, LEGAL_PIPE_ID])
        observed = self._base_models(admin)
        self.assertEqual(set(observed), {GENERAL_MODEL_ID, LEGAL_PIPE_ID})
        groups = {group.name: group for group in admin.groups()}
        grants_by_model = {
            GENERAL_MODEL_ID: [("user", "*", "read")],
            LEGAL_PIPE_ID: [
                ("group", groups[users_group_name].id, "read"),
                ("group", groups[SERVICE_GROUP].id, "read"),
            ],
        }
        for rendered in rendered_models:
            model_id = rendered["id"]
            with self.subTest(model=model_id):
                model = observed[model_id]
                self.assertIsNone(rendered["base_model_id"])
                self.assertIsNone(model["base_model_id"])
                self.assertIs(model["is_active"], True)
                self.assertEqual(model["name"], rendered["name"])
                self.assertEqual(model["params"], rendered["params"])
                self.assertEqual(model["user_id"], admin_id)
                meta = model["meta"]
                rendered_meta = rendered["meta"]
                for field in ("description", "capabilities", "suggestion_prompts", "filterIds", "actionIds"):
                    expected = rendered_meta[field]
                    if model_id == LEGAL_PIPE_ID and field == "description" and legal_description is not None:
                        expected = legal_description
                    self.assertEqual(meta[field], expected, f"meta.{field}")
                self.assertEqual(meta["filterIds"], [])
                self.assertTrue(all(value is None for key, value in meta.items() if key not in rendered_meta))
                if model_id == LEGAL_PIPE_ID:
                    self.assertEqual(meta["capabilities"], {
                        "builtin_tools": False,
                        "file_upload": False,
                        "file_context": False,
                        "vision": False,
                        "memory": False,
                        "code_interpreter": False,
                        "image_generation": False,
                        "web_search": False,
                        "terminal": False,
                    })
                grants = model["access_grants"]
                self.assertCountEqual(
                    [(grant["principal_type"], grant["principal_id"], grant["permission"]) for grant in grants],
                    grants_by_model[model_id],
                )
                for grant in grants:
                    self.assertEqual((grant["resource_type"], grant["resource_id"]), ("model", model_id))

        presets = admin.request("GET", "/api/v1/models/list?page=1")
        self.assertEqual(presets.status, 200, presets.body)
        assert isinstance(presets.body, dict)
        self.assertEqual(presets.body["items"], [])

        for group in groups.values():
            chat = group.permissions.get("chat")
            self.assertIsInstance(chat, dict)
            assert isinstance(chat, dict)
            self.assertFalse(chat["web_upload"])
            self.assertTrue(chat["rate_response"])

    def _assert_live_model_listing(
        self, client: owui.Client, expected: list[str], *, arena: bool = False,
        legal_description: str | None = None,
    ) -> list[dict[str, Any]]:
        """Check and return the visible models in order for the signed-in role."""

        listing = client.request("GET", "/api/models")
        self.assertEqual(listing.status, 200, listing.body)
        self.assertIsInstance(listing.body, dict)
        assert isinstance(listing.body, dict)
        rows = listing.body["data"]
        self.assertIsInstance(rows, list)
        assert isinstance(rows, list)
        ids = [
            row["id"]
            for row in rows
            if isinstance(row, dict) and isinstance(row.get("id"), str)
        ]
        self.assertEqual(len(ids), len(rows))
        if arena:
            self.assertEqual(len(ids), len(expected) + 1)
            self.assertEqual(ids[:-1], expected)
            self.assertNotIn(ids[-1], expected)
        else:
            self.assertEqual(ids, expected)
        if legal_description is not None:
            legal = next(row for row in rows if row["id"] == LEGAL_PIPE_ID)
            self.assertEqual(legal["info"]["meta"]["description"], legal_description)
        return rows

    def _assert_office_model_access(
        self, admin: owui.Client, users_group: owui.Group, service_group: owui.Group
    ) -> None:
        """Prove the users-group grant and the frontend refusal for an ungranted user."""

        for in_users_group, expected in (
            (True, [GENERAL_MODEL_ID, LEGAL_PIPE_ID]),
            (False, [GENERAL_MODEL_ID]),
        ):
            with self.subTest(in_users_group=in_users_group):
                name = "fictitious-group-member" if in_users_group else "fictitious-ungrouped-user"
                password = token_secrets.token_urlsafe(24)
                user = admin.add_user(name, f"{name}@example.invalid", password, "user")
                self.assertEqual(user.role, "user")
                if in_users_group:
                    admin.add_group_users(users_group.id, [user.id])
                self.assertEqual(user.id in admin.group_members(users_group.id), in_users_group)
                self.assertNotIn(user.id, admin.group_members(service_group.id))
                token = owuiturn.signin(client_factory, user.email, password)
                client = client_factory(token=token)
                self._assert_live_model_listing(client, expected)
                if not in_users_group:
                    refused = client.request("POST", owuiturn.COMPLETIONS_PATH, {
                        "model": LEGAL_PIPE_ID,
                        "messages": [{"role": "user", "content": "A fictitious Legal request."}],
                        "stream": False,
                    })
                    self.assertEqual(refused.status, 400, refused.body)
                    self.assertEqual(refused.body, {"detail": "Model not found"})

    def _assert_manifest_function_state(self, admin: owui.Client) -> None:
        """Hold the live Function rows and their valves to the manifest."""

        rendered = self.manifest()["functions"]
        assert isinstance(rendered, list)
        expected_by_id = {row["id"]: row for row in rendered}
        listing = admin.request("GET", "/api/v1/functions/")
        self.assertEqual(listing.status, 200)
        assert isinstance(listing.body, list)
        self.assertCountEqual([row["id"] for row in listing.body], list(expected_by_id))
        for function_id, expected in expected_by_id.items():
            observed = admin.function_by_id(function_id)
            self.assertIsNotNone(observed, function_id)
            assert observed is not None
            difference = owui._function_difference(expected, observed, admin.function_valves(function_id))
            self.assertIsNone(difference)


class ApplyManifestContract(FrontendContract):
    def _assert_copy_on_legal_alone(self, client: owui.Client) -> None:
        rows = self._assert_live_model_listing(client, [GENERAL_MODEL_ID, LEGAL_PIPE_ID])
        actions = [
            (row["id"], action["id"], action["name"])
            for row in rows for action in (row.get("actions") or [])
        ]
        self.assertEqual(actions, [(LEGAL_PIPE_ID, LEGAL_COPY_ID, LEGAL_COPY_NAME)])

    def _assert_banner_list(
        self, response: owui.Response, announcements: tuple[Announcement, ...]
    ) -> None:
        self.assertEqual(response.status, 200, BANNERS_ROUTE)
        if not isinstance(response.body, list):
            self.fail("Banner response must be a list.")
        self.assertEqual(len(response.body), len(announcements), "Banner count differs.")
        for row, announcement in zip(response.body, announcements, strict=True):
            if not isinstance(row, dict):
                self.fail(f"Banner {announcement.id} response row must be a mapping.")
            for field, value in {**_banner_row(announcement), "title": None}.items():
                self.assertTrue(
                    field in row and type(row[field]) is type(value) and row[field] == value,
                    f"Banner {announcement.id} field {field} differs.",
                )

    def _bootstrap_banners(self, announcements: tuple[Announcement, ...]) -> owui.BootstrapReport:
        report = owui.bootstrap(
            ContractHost(),
            client_factory,
            self.manifest(),
            rendered_dir=self.stack.directory,
            announcements=announcements,
        )
        self.assertTrue(report.ok, report.problem)
        return report

    def test_legal_coverage_is_written_by_both_manifest_entries(self) -> None:
        host = ContractHost()
        manifest = self.manifest()
        rendered_models = manifest["models"]
        assert isinstance(rendered_models, list)
        rendered_legal = next(row for row in rendered_models if row["id"] == LEGAL_PIPE_ID)
        sentence = "Covers: Fictitious Harbor Court. Case law as of February 3, 2099."
        description = f"{rendered_legal['meta']['description']} {sentence}"
        rendered_dir = self.stack.directory

        def restore_manifest() -> None:
            restored = owui.bootstrap(host, client_factory, manifest, rendered_dir=rendered_dir)
            self.assertTrue(restored.ok, restored.problem)

        bootstrapped = owui.bootstrap(
            host, client_factory, manifest, rendered_dir=rendered_dir, legal_coverage=sentence,
        )
        self.assertTrue(bootstrapped.ok, bootstrapped.problem)
        self.addCleanup(restore_manifest)
        admin = client_factory(api_key=(self.stack.secrets / "gideon_admin_api_key").read_text().strip())
        eval_client = client_factory(api_key=(self.stack.secrets / "gideon_eval_api_key").read_text().strip())
        session = self.admin_session()
        admin_id = next(user.id for user in admin.users_all() if user.email == BREAK_GLASS.email)
        site = load_site(self.stack.site_path).config
        assert site is not None
        users_group_name = group_name(site.auth.ldap.users_group)

        def read_back() -> None:
            self._assert_manifest_model_state(admin, admin_id, users_group_name, legal_description=description)
            self._assert_live_model_listing(
                eval_client, [GENERAL_MODEL_ID, LEGAL_PIPE_ID], legal_description=description,
            )

        def hand_edit() -> None:
            edited = "Fictitious hand-edited Legal description."
            changed = session.request("POST", "/api/v1/models/model/update", {
                **rendered_legal,
                "meta": {**rendered_legal["meta"], "description": edited},
                "access_grants": [],
            })
            self.assertEqual(changed.status, 200, changed.body)
            legal = self._base_models(admin)[LEGAL_PIPE_ID]
            self.assertEqual(legal["meta"]["description"], edited)
            self.assertEqual(legal["access_grants"], [])

        read_back()
        hand_edit()
        bootstrapped = owui.bootstrap(
            host, client_factory, manifest, rendered_dir=rendered_dir, legal_coverage=sentence,
        )
        self.assertTrue(bootstrapped.ok, bootstrapped.problem)
        read_back()

        hand_edit()
        synced = owui.sync_legal_coverage(
            host, client_factory, manifest, rendered_dir=rendered_dir, legal_coverage=sentence,
            missing_key_fix="Bootstrap the contract stack to mint the admin key.",
            missing_group_fix="Bootstrap the contract stack to converge the model groups.",
        )
        self.assertTrue(synced.ok, synced.problem)
        self.assertTrue(synced.has_legal)
        self.assertIs(synced.state, owui.ModelWriteState.WRITTEN)
        read_back()

    def test_legal_copy_is_listed_only_on_legal_for_a_users_group_member(self) -> None:
        admin = self._bootstrap_admin()
        site = load_site(self.stack.site_path).config
        assert site is not None
        groups = {group.name: group for group in admin.groups()}
        users_group = groups[group_name(site.auth.ldap.users_group)]
        name = "fictitious-legal-copy-listing-member"
        password = token_secrets.token_urlsafe(24)
        user = admin.add_user(name, f"{name}@example.invalid", password, "user")
        self.assertEqual(user.role, "user")
        admin.add_group_users(users_group.id, [user.id])
        self.assertIn(user.id, admin.group_members(users_group.id))
        self.assertNotIn(user.id, admin.group_members(groups[SERVICE_GROUP].id))
        token = owuiturn.signin(client_factory, user.email, password)
        self._assert_copy_on_legal_alone(client_factory(token=token))

    def test_legal_copy_hand_attached_to_general_is_cleared_by_bootstrap(self) -> None:
        admin = self._bootstrap_admin()
        general = self._base_models(admin)[GENERAL_MODEL_ID]
        edited = {
            field: general[field]
            for field in ("id", "base_model_id", "name", "params", "access_grants", "is_active")
        }
        edited["meta"] = {**general["meta"], "actionIds": [LEGAL_COPY_ID]}
        try:
            changed = self.admin_session().request("POST", "/api/v1/models/model/update", edited)
            self.assertEqual(changed.status, 200, changed.body)
            general_live, _ = self._assert_live_model_listing(admin, [GENERAL_MODEL_ID, LEGAL_PIPE_ID])
            self.assertEqual(general_live["info"]["meta"]["actionIds"], [LEGAL_COPY_ID])
            self.assertEqual([action["id"] for action in general_live["actions"]], [LEGAL_COPY_ID])
        finally:
            self._bootstrap_admin()

        self.assertEqual(self._base_models(admin)[GENERAL_MODEL_ID]["meta"]["actionIds"], [])
        self._assert_copy_on_legal_alone(admin)

    def test_manifest_without_legal_copy_removes_it_and_the_full_manifest_restores_it(self) -> None:
        admin = self._bootstrap_admin()
        self._assert_copy_on_legal_alone(admin)
        older = self.manifest()
        functions, models = older["functions"], older["models"]
        assert isinstance(functions, list) and isinstance(models, list)
        kept_functions = [row for row in functions if row["id"] != LEGAL_COPY_ID]
        older["functions"] = kept_functions
        for model in models:
            model["meta"].pop("actionIds", None)

        try:
            removed = owui.bootstrap(ContractHost(), client_factory, older, rendered_dir=self.stack.directory)
            self.assertTrue(removed.ok, removed.problem)
            self.assertEqual(removed.removed_functions, (LEGAL_COPY_ID,))
            listing = admin.request("GET", "/api/v1/functions/")
            self.assertEqual(listing.status, 200)
            assert isinstance(listing.body, list)
            self.assertCountEqual([row["id"] for row in listing.body], [row["id"] for row in kept_functions])
            for row in self._assert_live_model_listing(admin, [GENERAL_MODEL_ID, LEGAL_PIPE_ID]):
                self.assertIsNone(row["info"]["meta"].get("actionIds"))
                self.assertEqual(row.get("actions") or [], [])
        finally:
            self._bootstrap_admin()
        self._assert_manifest_function_state(admin)
        self._assert_copy_on_legal_alone(admin)

    def _assert_model_order_config(self, admin: owui.Client, expected: list[str]) -> None:
        config = admin.request("GET", _MODELS_CONFIG_ROUTE)
        self.assertEqual(config.status, 200, config.body)
        assert isinstance(config.body, dict)
        self.assertEqual(config.body["MODEL_ORDER_LIST"], expected)

    def test_rendered_environment_facts_return_after_frontend_restart(self) -> None:
        """Restart restores the rendered environment and clears process-local banners."""

        self._bootstrap_banners(())
        admin = self.admin_session()
        config = admin.request("GET", "/api/config")
        self.assertEqual(config.status, 200, config.body)
        assert isinstance(config.body, dict)
        self.assertIsInstance(config.body["default_models"], str)
        self.assertEqual(config.body["default_models"], GENERAL_MODEL_ID)
        features = config.body["features"]
        self.assertIsInstance(features, dict)
        assert isinstance(features, dict)
        self.assertIs(features["enable_message_rating"], True)

        both_models = [GENERAL_MODEL_ID, LEGAL_PIPE_ID]
        self._assert_model_order_config(admin, both_models)
        self._assert_live_model_listing(admin, both_models)

        panel_order = [LEGAL_PIPE_ID, GENERAL_MODEL_ID]
        edited_models = admin.request(
            "POST",
            _MODELS_CONFIG_ROUTE,
            {
                "DEFAULT_MODELS": "fictitious-panel-default",
                "DEFAULT_PINNED_MODELS": None,
                "MODEL_ORDER_LIST": panel_order,
            },
        )
        self.assertEqual(edited_models.status, 200, edited_models.body)
        self._assert_model_order_config(admin, panel_order)

        admin_form = admin.request("GET", "/api/v1/auths/admin/config")
        self.assertEqual(admin_form.status, 200, admin_form.body)
        self.assertIsInstance(admin_form.body, dict)
        assert isinstance(admin_form.body, dict)
        edited_form = dict(admin_form.body)
        edited_form["ENABLE_MESSAGE_RATING"] = False
        rating_edit = admin.request(
            "POST", "/api/v1/auths/admin/config", edited_form
        )
        self.assertEqual(rating_edit.status, 200, rating_edit.body)
        edited_rating_config = admin.request("GET", "/api/config")
        self.assertEqual(edited_rating_config.status, 200, edited_rating_config.body)
        assert isinstance(edited_rating_config.body, dict)
        edited_features = edited_rating_config.body["features"]
        self.assertIsInstance(edited_features, dict)
        assert isinstance(edited_features, dict)
        self.assertIs(edited_features["enable_message_rating"], False)

        edited_config = admin.request("GET", "/api/config")
        self.assertEqual(edited_config.status, 200, edited_config.body)
        assert isinstance(edited_config.body, dict)
        self.assertEqual(edited_config.body["default_models"], "fictitious-panel-default")

        edited_arena = admin.request(
            "POST",
            "/api/v1/evaluations/config",
            {"ENABLE_EVALUATION_ARENA_MODELS": True},
        )
        self.assertEqual(edited_arena.status, 200, edited_arena.body)
        arena_config = admin.request("GET", "/api/v1/evaluations/config")
        self.assertEqual(arena_config.status, 200, arena_config.body)
        assert isinstance(arena_config.body, dict)
        self.assertTrue(arena_config.body["ENABLE_EVALUATION_ARENA_MODELS"])

        # The arena entry follows the two models in the panel's order.
        self._assert_live_model_listing(admin, panel_order, arena=True)

        announcements = (_BANNER,)
        raised = self._bootstrap_banners(announcements)
        self.assertEqual(raised.added_banners, (_BANNER.id,))
        self._assert_banner_list(admin.request("GET", BANNERS_ROUTE), announcements)

        restarted = self.stack.compose("restart", "open-webui")
        self.assertEqual(restarted.returncode, 0, restarted.stderr)
        ready = owui.wait_ready(client_factory(), attempts=READY_ATTEMPTS, sleep=time.sleep)
        self.assertTrue(ready.ok, ready.problem)
        self._assert_banner_list(admin.request("GET", BANNERS_ROUTE), ())

        restored_config = admin.request("GET", "/api/config")
        self.assertEqual(restored_config.status, 200, restored_config.body)
        assert isinstance(restored_config.body, dict)
        self.assertEqual(restored_config.body["default_models"], GENERAL_MODEL_ID)
        restored_features = restored_config.body["features"]
        self.assertIsInstance(restored_features, dict)
        assert isinstance(restored_features, dict)
        self.assertIs(restored_features["enable_message_rating"], True)
        self.assertIs(restored_features["enable_notes"], False)
        self.assertIs(restored_features["enable_calendar"], False)
        self.assertIs(restored_features["enable_channels"], False)
        self.assertIs(restored_features["enable_folders"], True)
        self._assert_model_order_config(admin, both_models)
        self._assert_live_model_listing(admin, both_models)
        restored_arena = admin.request("GET", "/api/v1/evaluations/config")
        self.assertEqual(restored_arena.status, 200, restored_arena.body)
        assert isinstance(restored_arena.body, dict)
        self.assertFalse(restored_arena.body["ENABLE_EVALUATION_ARENA_MODELS"])

        restored = self._bootstrap_banners(announcements)
        self.assertEqual(restored.added_banners, (_BANNER.id,))
        self._assert_banner_list(admin.request("GET", BANNERS_ROUTE), announcements)
        cleared = self._bootstrap_banners(())
        self.assertEqual(cleared.removed_banners, (_BANNER.id,))
        self._assert_banner_list(admin.request("GET", BANNERS_ROUTE), ())

    def _process_records(self) -> list[object]:
        return [
            json.loads(path.read_text(encoding="utf-8"))
            for path in sorted(self.stack.turn_verdicts.glob("process-*.json"))
        ]

    def _assert_process_record(
        self, uploaded: owui.Response, content_type: str, contents: bytes, status: int, *, boundary: str = "underscore",
    ) -> None:
        assert isinstance(uploaded.body, Mapping)
        file_id = uploaded.body["id"]
        assert isinstance(file_id, str)
        self.assertRegex(file_id, r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z")
        self.assertEqual(self._process_records(), [{
            "key_matched": True,
            "file_id": file_id,
            "boundary": boundary,
            "name_matched": boundary == "underscore",
            "content_type": content_type,
            "byte_count": len(contents),
            "sha256": hashlib.sha256(contents).hexdigest(),
            "status": status,
        }])

    def test_upload_text_audio_and_video_reach_the_extraction_hook(self) -> None:
        text = "Fictitious text returned by the extraction hook."
        for filename, content_type, contents in (
            ("fictitious-original.txt", "text/plain", b"Fictitious original text.\r\n"),
            *_media_uploads(),
        ):
            with self.subTest(content_type=content_type):
                admin, uploaded = self._upload_to_frontend(
                    filename, content_type, contents, reply={"status": 200, "text": text},
                )
                data = self._processed_file(admin, uploaded)
                self.assertEqual(data["status"], "completed")
                self.assertEqual(data["content"], text)
                self._assert_process_record(uploaded, content_type, contents, 200)

    def test_oversized_basename_reaches_the_hook_with_the_id_and_extension(self) -> None:
        # The basename fits alone but exceeds the filesystem limit with the id prepended.
        filename = "FICTITIOUS_LONG_NAME_" + "x" * 220 + ".txt"
        contents = b"FICTITIOUS_LONG_NAME_CONTENT"
        admin, uploaded = self._upload_to_frontend(filename, "text/plain", contents)
        data = self._processed_file(admin, uploaded)
        self.assertEqual(data["status"], "completed")
        self._assert_process_record(uploaded, "text/plain", contents, 200, boundary="dot")

    def test_upload_media_refusals_keep_the_hooks_error_text(self) -> None:
        refusal = "Fictitious media refusal."
        for filename, content_type, contents in _media_uploads():
            with self.subTest(content_type=content_type):
                admin, uploaded = self._upload_to_frontend(
                    filename, content_type, contents, reply={"status": 422, "body": refusal},
                )
                data = self._processed_file(admin, uploaded)
                self.assertEqual(data["status"], "failed")
                self.assertEqual(data["error"], f"Error loading document: 422 {refusal}")
                self._assert_process_record(uploaded, content_type, contents, 422)

    def test_zero_byte_upload_is_refused_before_the_extraction_hook(self) -> None:
        _, uploaded = self._upload_to_frontend("fictitious-empty.txt", "text/plain", b"")
        self.assertEqual(uploaded.status, 400, uploaded.body)
        assert isinstance(uploaded.body, Mapping)
        detail = uploaded.body["detail"]
        assert isinstance(detail, str)
        self.assertIn("Error uploading file", detail)
        self.assertEqual(self._process_records(), [])

    def test_oversized_decompressed_docx_is_refused_before_the_extraction_hook(self) -> None:
        document = io.BytesIO()
        with zipfile.ZipFile(document, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("[Content_Types].xml", (
                '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                '<Override PartName="/word/document.xml" '
                'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
                '</Types>'
            ))
            archive.writestr("_rels/.rels", (
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
                'Target="word/document.xml"/></Relationships>'
            ))
            archive.writestr("word/document.xml", (
                b'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                b'<w:body><w:p><w:r><w:t>' + b'a' * (11 * 1024 * 1024)
                + b'</w:t></w:r></w:p></w:body></w:document>'
            ))
        contents = document.getvalue()
        with zipfile.ZipFile(io.BytesIO(contents)) as archive:
            unpacked = sum(member.file_size for member in archive.infolist())
        limit = EXTRACTION_SIZE_LIMIT_MB * 1024 * 1024
        # The frontend checks the upload size first and then the archive's
        # member sizes against this decompression bound.
        self.assertLess(len(contents), limit)
        self.assertGreater(unpacked, min(max(10 * 1024 * 1024, 100 * len(contents)), limit))
        admin, uploaded = self._upload_to_frontend(
            "fictitious-oversized.docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            contents,
        )
        data = self._processed_file(admin, uploaded)
        self.assertEqual(data["status"], "failed")
        self.assertEqual(data["error"], "Document archive is too large after decompression")
        self.assertEqual(self._process_records(), [])

    @staticmethod
    def _listed_rating(admin: owui.Client, feedback_id: str) -> owuifeedbackshapes.ListedItem | None:
        for row in admin.paged_items(owuifeedbackshapes.FEEDBACK_LIST_ROUTE):
            item = owuifeedbackshapes.read_listed_item(row)
            if item.id == feedback_id:
                return item
        return None

    def _cleanup_rating(self, feedback_id: str) -> None:
        admin = self.admin_session()
        path = owuifeedbackshapes.delete_path(feedback_id)
        response = admin.request("DELETE", path)
        if response.status != 200 or response.body is not owuifeedbackshapes.FEEDBACK_DELETE_CONFIRMATION:
            self.assertEqual(
                admin.request("GET", path).status, 404,
                f"Feedback cleanup returned HTTP {response.status}",
            )

    def _eval_session(self) -> owui.Client:
        token = client_factory().signin(
            EVAL_IDENTITY.email,
            self.stack.passwords["gideon_eval_password"],
        )
        return client_factory(token=token)

    def _post_rating(
        self,
        chat_id: str,
        message_id: str,
        *,
        model_id: str = GENERAL_MODEL_ID,
        data: Mapping[str, object] | None = None,
        snapshot: Mapping[str, object] | None = None,
        session: owui.Client | None = None,
    ) -> tuple[str, dict[str, object]]:
        payload: dict[str, object] = {
            "type": "rating",
            "data": {"rating": -1, **(data or {}), "model_id": model_id},
            "meta": {
                "arena": False,
                "chat_id": chat_id,
                "message_id": message_id,
                "message_index": 0,
                "model_id": model_id,
            },
        }
        if snapshot is not None:
            payload["snapshot"] = snapshot
        if session is None:
            session = self._eval_session()
        posted = session.request("POST", "/api/v1/evaluations/feedback", payload)
        self.assertEqual(posted.status, 200, posted.body)
        self.assertIsInstance(posted.body, dict)
        assert isinstance(posted.body, dict)
        feedback_id = posted.body[owuifeedbackshapes.ID_KEY]
        assert isinstance(feedback_id, str) and feedback_id
        self.addCleanup(self._cleanup_rating, feedback_id)
        return feedback_id, posted.body

    def _capture_psql(
        self, sql: str, *, role: str = keptturns.SUPERUSER, database: str = keptturns.KEEPER_DATABASE,
    ) -> subprocess.CompletedProcess[str]:
        return self.stack.compose(
            "exec", "-T", keptturns.POSTGRES_SERVICE, "psql", "-X", "-q", "-tA",
            "-U", role, "-d", database, "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=sqlstate", "-f", "-",
            input=sql,
        )

    def _upload_sql(self, sql: str, *, role: str = "gideon_worker") -> str:
        result = self._capture_psql(sql, role=role)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def _upload_open(self, sha256: str, seconds: int = 600) -> dict[str, Any]:
        return json.loads(self._upload_sql(
            f"SELECT row_to_json(r) FROM upload_open('{sha256}', {seconds}) AS r;",
            role="gideon_upload",
        ))

    def _upload_row(self, doc_id: str) -> dict[str, Any]:
        return json.loads(self._upload_sql(
            f"SELECT row_to_json(d) FROM documents AS d WHERE doc_id = '{doc_id}';",
        ))

    def _upload_state(self, doc_id: str, *, expire: bool = False) -> dict[str, Any]:
        function = "upload_expire" if expire else "upload_state"
        return json.loads(self._upload_sql(
            f"SELECT row_to_json(r) FROM {function}('{doc_id}') AS r;",
            role="gideon_upload",
        ))

    def _new_upload(self, text: bytes) -> tuple[str, str, int]:
        sha256 = hashlib.sha256(text).hexdigest()
        opened = self._upload_open(sha256)
        doc_id = opened["doc_id"]
        self.assertEqual(opened["state"], "opened")
        self.assertEqual(doc_id, hashlib.sha256(b"matter\n" + sha256.encode("ascii")).hexdigest())
        self.assertIsNotNone(opened["deadline_at"])
        self.assertIsNone(opened["failure_reason"])
        self.assertIsNone(opened["canonical_text_sha256"])
        row = self._upload_row(doc_id)
        self.assertEqual((row["profile"], row["source"], row["source_snapshot"]), ("matter", None, None))
        self.assertEqual((row["status"], row["attempts"], row["sha256"]), ("processing", 0, None))
        self.assertEqual(row["deadline_at"], opened["deadline_at"])
        self.assertIsInstance(row["job_id"], int)
        return sha256, doc_id, row["job_id"]

    def _reserve_upload(self, doc_id: str, job_id: int, chunks: int = 1) -> None:
        # The stack runs no worker: record the reading its minute task would
        # take, with room to spare, then reserve as the upload job does before
        # a finish, which refuses a document holding no room.
        self._upload_sql("SELECT room_read(1000000, 0, 0, 0, 600);")
        self.assertEqual(self._upload_sql(
            f"SELECT upload_reserve('{doc_id}', {job_id}, {chunks});",
        ), "reserved")

    def _pass_upload_deadline(self, doc_id: str) -> None:
        # Move the throwaway row's clock as the superuser so the contract need
        # not spend a real upload's deadline on each failure case.
        self._upload_sql(
            "UPDATE documents SET deadline_at = clock_timestamp() - interval '1 second' "
            f"WHERE doc_id = '{doc_id}';", role=keptturns.SUPERUSER,
        )

    def _worker_sql(self, module: str, statement: str, *values: str | int) -> str:
        """Use the worker's literal SQL with psql bindings on the stdlib-only runner."""

        # Importing the worker would require its database and HTTP clients.
        path = ROOT / "gideon" / "worker" / f"{module}.py"
        for node in ast.parse(path.read_text(encoding="utf-8"), filename=str(path)).body:
            if (
                isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
                and node.target.id == statement and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                keys = [f"arg{i}" for i in range(len(values))]
                bindings = [set_variable(key, str(value)) for key, value in zip(keys, values, strict=True)]
                sql = node.value.value % tuple(f":'{key}'" for key in keys)
                return self._upload_sql("\n".join([*bindings, sql + ";"]))
        self.fail(f"{path.name}: {statement} is not a literal SQL statement")

    def _building_generation(self) -> str:
        """Give the case its own corpus row and return the shared room to uploads on exit."""

        label, space, pipeline = _HOLD_LABEL, "fictitious-hold-space", "1.0.0"
        name = generations.generation_name("caselaw", label, space)
        self._upload_sql(
            f"INSERT INTO corpus_lockfiles (label, \"schema\", pipeline, cut_at, reason, state) "
            f"VALUES ('{label}', 1, '{pipeline}', now(), 'quarterly', 'cut');"
        )
        self.addCleanup(
            self._upload_sql,
            f"SELECT public.build_release('{name}');\n"
            f"DELETE FROM index_generations WHERE gen_id = '{name}';\n"
            f"DELETE FROM corpus_lockfiles WHERE label = '{label}';\n"
            "SELECT public.room_read(1000000, 0, 0, 0, 600);",
            role=keptturns.SUPERUSER,
        )
        inputs = generations.GenerationInputs(
            name, "caselaw", label, "fictitious-2099-01-07", (), {}, pipeline, space,
            hashlib.sha256(name.encode()).hexdigest(),
        )
        created = indexrecord.write_building(
            ContractHost(), self.stack.directory, inputs, command_path="index build caselaw",
        )
        self.assertEqual(created, indexrecord.BuildingOutcome("created", name, "building"))
        return name

    def _room_snapshot(self) -> dict[str, Any]:
        # room_left itself is private. Inspect the committed row as the superuser.
        return json.loads(self._upload_sql(
            "SELECT to_jsonb(r) || jsonb_build_object('room_left', public.room_left(r)) "
            "FROM public.search_room AS r WHERE r.id = 1;", role=keptturns.SUPERUSER,
        ))

    def _release_count(self) -> int:
        return int(self._worker_sql("room", "COUNTER_SQL"))

    def _room_read(self, counts: Mapping[str, int], counter: int, *, ceiling: int = 100, margin: int = 10) -> str:
        names = "{" + ",".join(counts) + "}"
        points = "{" + ",".join(str(count) for count in counts.values()) + "}"
        return self._worker_sql("room", "READ_SQL", ceiling, margin, 0, names, points, 600, counter)

    def _admit(self, name: str, chunks: int, counts: Mapping[str, int], *, ceiling: int = 100) -> str | Problem:
        return room.admit_build(
            ContractHost(), self.stack.directory, name, chunks, ceiling, counts, self._release_count(),
            command_path="index build caselaw",
        )

    def _reserved_document(self) -> tuple[str, int]:
        _, doc_id, job = self._new_upload(self.id().encode())
        self.addCleanup(self._upload_sql, f"DELETE FROM documents WHERE doc_id = '{doc_id}';", role=keptturns.SUPERUSER)
        return doc_id, job

    def test_build_hold_fills_the_upload_line_at_reserve_and_open(self) -> None:
        name = self._building_generation()
        doc_id, job = self._reserved_document()
        reserved = self._room_snapshot()["reserved_chunks"]
        self._room_read({}, self._release_count(), ceiling=reserved + 100)
        self.assertEqual(self._admit(name, 90, {}, ceiling=reserved + 100), "held")
        self.assertEqual(self._room_snapshot()["room_left"], 0)
        self.assertEqual(self._upload_sql(f"SELECT upload_reserve('{doc_id}', {job}, 1);"), "room")
        self.assertIsNone(self._upload_row(doc_id)["room_chunks"])
        refused = self._upload_open(hashlib.sha256(b"FICTITIOUS_HELD_ROOM").hexdigest())
        self.assertEqual((refused["state"], refused["failure_reason"]), ("failed", "room"))
        self.assertEqual(self._upload_sql(
            f"SELECT count(*) FROM documents WHERE doc_id = '{refused['doc_id']}';",
        ), "0")

    def test_build_hold_admission_counts_a_reservation_before_any_upload_point(self) -> None:
        name = self._building_generation()
        doc_id, job = self._reserved_document()
        self._reserve_upload(doc_id, job, 23)
        reserved = self._room_snapshot()["reserved_chunks"]
        self.assertGreaterEqual(reserved, 23)
        self.assertEqual(self._admit(name, 41, {}, ceiling=reserved + 40), "room")
        self.assertEqual(self._room_snapshot()["held_chunks"], 0)
        self.assertEqual(self._admit(name, 40, {}, ceiling=reserved + 40), "held")

    def _held_generation(self) -> str:
        name = self._building_generation()
        self._room_read({_OTHER_COLLECTION: 7}, self._release_count())
        self.assertEqual(self._admit(name, 31, {name: 11, _OTHER_COLLECTION: 7}), "held")
        self.assertEqual(self._room_snapshot()["held_chunks"], 31)
        return name

    def _assert_state_release(self, name: str, state: str, counter: int) -> None:
        self.assertEqual(self._upload_sql(f"SELECT state FROM index_generations WHERE gen_id = '{name}';"), state)
        self.assertEqual(self._upload_sql(f"SELECT count(*) FROM build_holds WHERE gen_id = '{name}';"), "0")
        row = self._room_snapshot()
        self.assertEqual((row["held_chunks"], row["other_points"], row["release_count"]), (0, 7 + 31, counter + 1))

    def test_build_hold_releases_when_the_dense_worker_completes_the_build(self) -> None:
        name = self._held_generation()
        counter = self._release_count()
        at = "2099-01-08T00:00:00Z"
        self._worker_sql("lexical", "FINISH_SQL", "{}", 17, at, at, name)
        self.assertEqual(self._room_snapshot()["held_chunks"], 31)
        self._worker_sql("dense", "FINISH_SQL", "{}", at, at, name)
        self._assert_state_release(name, "built", counter)

    def test_build_hold_releases_when_the_lexical_worker_completes_the_build(self) -> None:
        name = self._held_generation()
        counter = self._release_count()
        at = "2099-01-08T00:00:00Z"
        self._worker_sql("dense", "FINISH_SQL", "{}", at, at, name)
        self.assertEqual(self._room_snapshot()["held_chunks"], 31)
        self._worker_sql("lexical", "FINISH_SQL", "{}", 17, at, at, name)
        self._assert_state_release(name, "built", counter)

    def test_build_hold_releases_on_worker_failure(self) -> None:
        name = self._held_generation()
        counter = self._release_count()
        self._worker_sql("lexical", "FAIL_SQL", "store", name)
        self._assert_state_release(name, "failed", counter)

    def test_build_hold_releases_at_retirement(self) -> None:
        name = self._held_generation()
        counter = self._release_count()
        retired = indexrecord.retire_generation(
            ContractHost(), self.stack.directory, name, command_path=f"index retire {name}",
        )
        self.assertIsInstance(retired, indexrecord.RetirementOutcome)
        self._assert_state_release(name, "retired", counter)

    def test_build_hold_release_rejects_a_stale_reading_until_resampled(self) -> None:
        name = self._held_generation()
        prior = self._release_count()
        sample = {name: 13, _OTHER_COLLECTION: 7}
        self._worker_sql("lexical", "FAIL_SQL", "store", name)
        released = self._room_snapshot()
        self.assertEqual(released["other_points"], 7 + 31)
        self.assertEqual(released["release_count"], prior + 1)
        self.assertEqual(self._room_read(sample, prior), "")
        self.assertEqual(self._room_snapshot(), released)
        self.assertEqual(room.admit_build(
            ContractHost(), self.stack.directory, name, 31, 100, sample, prior, command_path="index build caselaw",
        ), "moved")
        self.assertEqual(self._room_snapshot(), released)
        counter = self._release_count()
        self.assertNotEqual(self._room_read(sample, counter), "")
        self.assertEqual(self._room_snapshot()["other_points"], sum(sample.values()))

    def _held_failed_generation(self) -> str:
        name = self._building_generation()
        self._room_read({}, self._release_count())
        self._worker_sql("lexical", "FAIL_SQL", "store", name)
        self.assertEqual(self._admit(name, 31, {name: 11, _OTHER_COLLECTION: 7}), "held")
        return name

    def test_build_hold_on_a_failed_row_survives_resume(self) -> None:
        name = self._held_failed_generation()
        counter = self._release_count()
        self._worker_sql("lexical", "RESUME_SQL", name)
        self.assertEqual(self._upload_sql(f"SELECT state FROM index_generations WHERE gen_id = '{name}';"), "building")
        resumed = self._room_snapshot()
        self.assertEqual((resumed["held_chunks"], resumed["release_count"]), (31, counter))

    def test_build_hold_releases_on_failed_over_failed(self) -> None:
        name = self._held_failed_generation()
        counter = self._release_count()
        self._worker_sql("lexical", "FAIL_SQL", "store", name)
        self._assert_state_release(name, "failed", counter)

    def test_build_hold_renewal_moves_partial_points_out_of_the_others_once(self) -> None:
        name = self._building_generation()
        doc_id, job = self._reserved_document()
        self._reserve_upload(doc_id, job, 19)
        counts = {name: 23, _OTHER_COLLECTION: 13}
        reserved = self._room_snapshot()["reserved_chunks"]
        ceiling, margin = reserved + 100, 11
        self._room_read(counts, self._release_count(), ceiling=ceiling, margin=margin)
        self.assertEqual(self._room_snapshot()["other_points"], sum(counts.values()))
        for chunks, answer in ((37, "held"), (41, "renewed")):
            with self.subTest(answer=answer):
                self.assertEqual(self._admit(name, chunks, counts, ceiling=ceiling), answer)
                row = self._room_snapshot()
                self.assertEqual((row["other_points"], row["held_chunks"]), (13, chunks))
                self.assertEqual(row["room_left"], ceiling - margin - 13 - reserved - chunks)
                self.assertEqual(self._upload_sql(
                    f"SELECT held_chunks, read_points FROM build_holds WHERE gen_id = '{name}';",
                ), f"{chunks}|{counts[name]}")

    def test_build_hold_run_release_returns_only_the_points_already_written(self) -> None:
        name = self._held_generation()
        before = self._room_snapshot()
        self.assertEqual(room.release_build(
            ContractHost(), self.stack.directory, name, command_path="index build caselaw",
        ), "released")
        released = self._room_snapshot()
        self.assertEqual((released["other_points"], released["held_chunks"]), (7 + 11, 0))
        self.assertEqual(released["room_left"], before["room_left"] + 31 - 11)
        self.assertEqual(released["release_count"], before["release_count"] + 1)
        self.assertEqual(room.release_build(
            ContractHost(), self.stack.directory, name, command_path="index build caselaw",
        ), "none")
        self.assertEqual(self._room_snapshot(), released)

    def test_build_hold_reading_sorts_the_holder_from_the_rest_even_above_its_projection(self) -> None:
        name = self._held_generation()
        counter = self._release_count()
        reserved = self._room_snapshot()["reserved_chunks"]
        for points, held in ((17, 31), (43, 43), (None, 31)):
            with self.subTest(points=points):
                counts = {_OTHER_COLLECTION: 13, _THIRD_COLLECTION: 5}
                if points is not None:
                    counts[name] = points
                reading = self._room_read(counts, counter, ceiling=100 + reserved)
                self.assertEqual(reading, f"0|18|{held}|{reserved}|{100 - 10 - 18 - held}")
                self.assertEqual(self._upload_sql(
                    f"SELECT read_points FROM build_holds WHERE gen_id = '{name}';",
                ), str(points or 0))

    def test_build_hold_before_the_first_reading_leaves_both_point_figures_unset(self) -> None:
        name = self._building_generation()
        # Other cases may already have written the stack's singleton.
        self._upload_sql(
            "UPDATE public.search_room SET read_at = NULL, valid_until = NULL, ceiling_chunks = NULL, "
            "margin_chunks = NULL, matters_points = NULL, other_points = NULL WHERE id = 1;",
            role=keptturns.SUPERUSER,
        )
        self.assertEqual(self._admit(name, 31, {name: 7, _OTHER_COLLECTION: 13}), "held")
        row = self._room_snapshot()
        self.assertEqual(row["held_chunks"], 31)
        self.assertIsNone(row["matters_points"])
        self.assertIsNone(row["other_points"])
        self.assertIsNone(row["read_at"])
        self.assertIsNone(row["room_left"])

    def test_build_hold_migration_keeps_the_five_argument_reading_writable(self) -> None:
        name = self._held_generation()
        self.assertEqual(room.release_build(
            ContractHost(), self.stack.directory, name, command_path="index build caselaw",
        ), "released")
        self._upload_sql("SELECT room_read(137, 11, 19, 23, 600);")
        row = self._room_snapshot()
        self.assertEqual((row["ceiling_chunks"], row["margin_chunks"]), (137, 11))
        self.assertEqual((row["matters_points"], row["other_points"], row["held_chunks"]), (19, 23, 0))
        self.assertIsNotNone(row["read_at"])
        self.assertEqual(row["room_left"], 137 - 11 - 23 - max(19, row["reserved_chunks"]))
    def _archive_upload(self) -> tuple[str, str, int]:
        # Each fictitious upload gets its own document and queue lock, even on a rerun.
        sha256, doc_id, job_id = self._new_upload(f"Invented archive {uuid.uuid4()}".encode())
        self.addCleanup(self._remove_archive_document, doc_id)
        return sha256, doc_id, job_id

    def _remove_archive_document(self, doc_id: str) -> None:
        self._upload_sql(
            f"DELETE FROM document_members WHERE container = '{doc_id}' OR member = '{doc_id}'; "
            f"DELETE FROM documents WHERE doc_id = '{doc_id}'; "
            f"DELETE FROM procrastinate_jobs WHERE lock = '{doc_id}';",
            role=keptturns.SUPERUSER,
        )

    def _put_member(
        self, container: str, job: int, position: int, *, digest: str | None = None, reason: str | None = None,
    ) -> dict[str, Any]:
        sha = f"'{digest}'" if digest else "NULL"
        word = f"'{reason}'" if reason else "NULL"
        return json.loads(self._upload_sql(
            f"SELECT row_to_json(m) FROM member_put('{container}', {job}, {position}, {sha}, {word}, 2) AS m;",
        ))

    def _check_upload_job(
        self, original: int, doc_id: str, args: dict[str, object], *, delayed: bool = False,
    ) -> None:
        # Compare queue routing with the job the upload hook actually deferred.
        rows = json.loads(self._upload_sql(
            "SELECT coalesce(json_agg(row_to_json(j)), '[]') FROM ("
            "SELECT (task.queue_name, task.task_name, task.priority, task.queueing_lock) IS NOT DISTINCT FROM "
            "(source.queue_name, source.task_name, source.priority, source.queueing_lock) AS same_route, "
            "task.lock, task.args, task.scheduled_at IS NOT NULL AS delayed "
            f"FROM procrastinate_jobs AS task JOIN procrastinate_jobs AS source ON source.id = {original} "
            f"WHERE task.lock = '{doc_id}' AND task.status = 'todo' AND task.id <> source.id"
            ") AS j;",
        ))
        self.assertEqual(rows, [{"same_route": True, "lock": doc_id, "args": args, "delayed": delayed}])

    def test_member_put_opens_joins_and_reopens_under_the_container_deadline(self) -> None:
        _, container, job = self._archive_upload()
        digest = hashlib.sha256(container.encode()).hexdigest()
        child = hashlib.sha256(b"matter\n" + digest.encode()).hexdigest()
        self.addCleanup(self._remove_archive_document, child)
        opened = self._put_member(container, job, 0, digest=digest)
        row = self._upload_row(child)
        deadline = self._upload_row(container)["deadline_at"]
        self.assertEqual((opened["state"], opened["doc_id"], opened["deadline_at"]), ("opened", child, deadline))
        self.assertEqual((row["status"], row["deadline_at"]), ("processing", deadline))
        self._check_upload_job(job, child, {"doc_id": child, "sha256": digest, "depth": 2})

        joined = self._put_member(container, job, 1, digest=digest)
        self.assertEqual((joined["state"], joined["doc_id"], joined["deadline_at"]), ("processing", child, deadline))
        self.assertEqual(self._upload_row(child), row)
        self.assertEqual(self._upload_sql(
            f"SELECT upload_finish_failed('{child}', {row['job_id']}, 'interrupted', '{digest}');",
        ), "t")
        self.assertEqual(self._put_member(container, job, 2, digest=digest)["state"], "opened")
        reopened = self._upload_row(child)
        self.assertNotEqual(reopened["job_id"], row["job_id"])
        self.assertEqual((reopened["status"], reopened["deadline_at"], reopened["failure_reason"]),
                         ("processing", deadline, None))
        self._reserve_upload(child, reopened["job_id"])
        self._upload_sql(
            f"SELECT upload_finish_ready('{child}', {reopened['job_id']}, '{digest}', '{digest}', clock_timestamp());",
        )
        ready = self._put_member(container, job, 3, digest=digest)
        self.assertEqual((ready["state"], ready["doc_id"], ready["canonical_text_sha256"]), ("ready", child, digest))
        self.assertEqual(self._upload_sql(
            f"SELECT count(*) FROM document_members WHERE container = '{container}' AND member = '{child}';",
        ), "4")
        self.assertEqual(self._upload_sql(f"SELECT count(*) FROM procrastinate_jobs WHERE lock = '{child}';"), "2")

    def test_member_put_joins_final_failure_and_replaces_a_link_with_a_reason(self) -> None:
        _, container, job = self._archive_upload()
        digest, child, attempt = self._archive_upload()
        self.assertEqual(self._upload_sql(
            f"SELECT upload_finish_failed('{child}', {attempt}, 'empty', '{digest}');",
        ), "t")
        before = self._upload_row(child)
        joined = self._put_member(container, job, 0, digest=digest)
        self.assertEqual((joined["state"], joined["doc_id"], joined["failure_reason"]), ("failed", child, "empty"))
        self.assertEqual(self._upload_row(child), before)
        self.assertEqual(self._upload_sql(f"SELECT member FROM document_members WHERE container = '{container}';"), child)
        refused = self._put_member(container, job, 0, reason="path")
        self.assertEqual((refused["state"], refused["doc_id"], refused["failure_reason"]), ("failed", None, "path"))
        self.assertEqual(self._upload_sql(
            f"SELECT member IS NULL, reason FROM document_members WHERE container = '{container}';",
        ), "t|path")

    def test_member_put_without_room_leaves_new_and_reopenable_documents_alone(self) -> None:
        _, container, job = self._archive_upload()
        digest, child, attempt = self._archive_upload()
        self.assertEqual(self._upload_sql(
            f"SELECT upload_finish_failed('{child}', {attempt}, 'interrupted', '{digest}');",
        ), "t")
        before = self._upload_row(child)
        other = hashlib.sha256(container.encode()).hexdigest()
        absent = hashlib.sha256(b"matter\n" + other.encode()).hexdigest()
        self.addCleanup(self._remove_archive_document, absent)
        self.addCleanup(self._upload_sql, "SELECT room_read(1000000, 0, 0, 0, 600);")
        self._upload_sql("SELECT room_read(0, 0, 0, 0, 600);")
        for position, name in enumerate((other, digest)):
            refused = self._put_member(container, job, position, digest=name)
            self.assertEqual((refused["doc_id"], refused["state"], refused["failure_reason"]), (None, "failed", "room"))
        self.assertEqual(self._upload_sql(
            f"SELECT count(*) FROM document_members WHERE container = '{container}' AND member IS NULL AND reason = 'room';",
        ), "2")
        self.assertEqual(self._upload_row(child), before)
        self.assertEqual(self._upload_sql(f"SELECT count(*) FROM documents WHERE doc_id = '{absent}';"), "0")
        self.assertEqual(self._upload_sql(
            f"SELECT count(*) FROM procrastinate_jobs WHERE lock IN ('{absent}', '{child}');",
        ), "1")

    def test_member_seal_requires_a_prefix_trims_the_tail_and_defers_once(self) -> None:
        digest, container, job = self._archive_upload()
        manifest = hashlib.sha256(b"An invented manifest.\n").hexdigest()
        self._put_member(container, job, 0, reason="path")
        self._put_member(container, job, 2, reason="empty")
        seal = f"SELECT member_seal('{container}', {job}, 2, '{manifest}', '{digest}');"
        gap = self._capture_psql(seal, role="gideon_worker")
        self.assertNotEqual(gap.returncode, 0)
        self.assertIn("P0001", gap.stderr)
        self.assertIsNone(self._upload_row(container)["manifest_sha256"])
        self._put_member(container, job, 1, reason="encrypted")
        for _ in range(2):
            self.assertEqual(self._upload_sql(seal), "sealed")
        self.assertEqual(self._upload_sql(
            f"SELECT position FROM document_members WHERE container = '{container}' ORDER BY position;",
        ).splitlines(), ["0", "1"])
        self.assertEqual(self._upload_row(container)["manifest_sha256"], manifest)
        self._check_upload_job(job, container, {"doc_id": container, "sha256": digest, "attempt": job})

    def test_member_close_start_skips_stale_jobs_and_expires_before_waiting(self) -> None:
        digest, container, job = self._archive_upload()
        child, _, _ = self._archive_upload()
        self._put_member(container, job, 0, digest=child)
        self._pass_upload_deadline(container)
        self.assertEqual(self._upload_sql(f"SELECT member_close_start('{container}', {job + 1}, '{digest}', 10);"), "skip")
        self.assertEqual(self._upload_row(container)["status"], "processing")
        self.assertEqual(self._upload_sql(f"SELECT member_close_start('{container}', {job}, '{digest}', 10);"), "deadline")
        row = self._upload_row(container)
        self.assertEqual((row["status"], row["failure_reason"], row["sha256"]), ("failed", "deadline", digest))

    def test_member_close_start_redefers_while_a_child_processes_even_beside_room(self) -> None:
        digest, container, job = self._archive_upload()
        child, _, _ = self._archive_upload()
        self._put_member(container, job, 0, digest=child)
        self._put_member(container, job, 1, reason="room")
        self.assertEqual(self._upload_sql(f"SELECT member_close_start('{container}', {job}, '{digest}', 60);"), "wait")
        self.assertEqual(self._upload_row(container)["status"], "processing")
        self._check_upload_job(job, container, {"doc_id": container, "sha256": digest, "attempt": job}, delayed=True)
        self.assertEqual(self._upload_sql(
            "SELECT scheduled_at > clock_timestamp() FROM procrastinate_jobs "
            f"WHERE lock = '{container}' AND args ? 'attempt';",
        ), "t")

    def test_member_close_start_propagates_transient_reasons_in_precedence_order(self) -> None:
        for reasons, link, expected in (
            (("interrupted", "deadline"), "room", "room"),
            (("interrupted", "deadline", "room"), "empty", "room"),
            (("interrupted", "deadline"), "empty", "deadline"),
            (("interrupted",), "empty", "interrupted"),
            (("empty",), "path", "run"),
        ):
            with self.subTest(reasons=reasons, link=link):
                digest, container, job = self._archive_upload()
                self._put_member(container, job, 0, reason=link)
                for position, reason in enumerate(reasons, 1):
                    sha, child, attempt = self._archive_upload()
                    self._put_member(container, job, position, digest=sha)
                    self.assertEqual(self._upload_sql(
                        f"SELECT upload_finish_failed('{child}', {attempt}, '{reason}', '{sha}');",
                    ), "t")
                self.assertEqual(self._upload_sql(
                    f"SELECT member_close_start('{container}', {job}, '{digest}', 10);",
                ), expected)
                row = self._upload_row(container)
                if expected == "run":
                    self.assertEqual((row["status"], row["failure_reason"]), ("processing", None))
                else:
                    self.assertEqual((row["status"], row["failure_reason"], row["sha256"]), ("failed", expected, digest))

    def test_member_close_finish_requires_one_offset_pair_per_position_and_clears_the_manifest(self) -> None:
        digest, container, job = self._archive_upload()
        manifest = hashlib.sha256(b"fictitious.txt\n\nlast.txt\n").hexdigest()
        for position, reason in enumerate(("empty", "path", "encrypted")):
            self._put_member(container, job, position, reason=reason)
        self.assertEqual(self._upload_sql(
            f"SELECT member_seal('{container}', {job}, 3, '{manifest}', '{digest}');",
        ), "sealed")
        self.assertEqual(self._upload_sql(
            f"SELECT member_close_start('{container}', {job}, '{digest}', 10);",
        ), "run")
        self._reserve_upload(container, job)
        ready = f"SELECT upload_finish_ready('{container}', {job}, '{digest}', '{manifest}', clock_timestamp());"
        finish = f"SELECT member_close_finish('{container}', {job}, "
        starts, ends = "ARRAY[12,NULL,71]", "ARRAY[26,NULL,79]"
        for left, right in (("ARRAY[12]", ends), (starts, "ARRAY[26]")):
            refused = self._capture_psql(f"BEGIN; {ready} {finish}{left}, {right}); COMMIT;", role="gideon_worker")
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("P0001", refused.stderr)
            row = self._upload_row(container)
            self.assertEqual((row["status"], row["manifest_sha256"]), ("processing", manifest))
        self._upload_sql(f"BEGIN; {ready} {finish}{starts}, {ends}); COMMIT;")
        self.assertEqual(self._upload_sql(
            f"SELECT path_start, path_end FROM document_members WHERE container = '{container}' ORDER BY position;",
        ).splitlines(), ["12|26", "|", "71|79"])
        self.assertIsNone(self._upload_row(container)["manifest_sha256"])

    def test_member_functions_are_worker_only(self) -> None:
        digest, container, job = self._archive_upload()
        calls = (
            f"SELECT * FROM member_put('{container}', {job}, 0, NULL, 'path', 2);",
            f"SELECT member_seal('{container}', {job}, 1, '{digest}', '{digest}');",
            f"SELECT member_close_start('{container}', {job}, '{digest}', 1);",
            f"SELECT member_close_finish('{container}', {job}, ARRAY[NULL]::int[], ARRAY[NULL]::int[]);",
        )
        for role in ("gideon_upload", "gideon_ro_metrics", "gideon_ro_session", "gideon_ro_sibling", "gideon_ro_turn"):
            for call in calls:
                with self.subTest(role=role, call=call):
                    refused = self._capture_psql(call, role=role)
                    self.assertNotEqual(refused.returncode, 0)
                    self.assertIn("42501", refused.stderr)
        self._reserve_upload(container, job)
        self._upload_sql(
            "BEGIN;\n" + "\n".join(calls[:3]) +
            f"\nSELECT upload_finish_ready('{container}', {job}, '{digest}', '{digest}', clock_timestamp());\n"
            + calls[-1] + "\nCOMMIT;",
        )
        self.assertEqual(self._upload_row(container)["status"], "ready")

    def _wait_for_member_lock(self, name: str) -> None:
        bound = time.monotonic() + 20
        while True:
            blocked = self._upload_sql(
                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                f"WHERE application_name = '{name}' AND cardinality(pg_blocking_pids(pid)) > 0);",
                role=keptturns.SUPERUSER,
            )
            if blocked == "t":
                return
            self.assertLess(time.monotonic(), bound, "The member transaction never waited on the row.")
            time.sleep(0.1)

    def test_member_put_keeps_expiry_behind_the_link_while_waiting_on_a_shared_child(self) -> None:
        _, container, job = self._archive_upload()
        digest, child, _ = self._archive_upload()
        self._pass_upload_deadline(container)
        # Release the child only when the lock graph shows expiry behind the waiting put.
        blocker = (
            "BEGIN;\n"
            f"SELECT doc_id FROM documents WHERE doc_id = '{child}' FOR UPDATE;\n"
            "DO $hold$ BEGIN FOR probe IN 1..400 LOOP "
            "IF EXISTS (SELECT 1 FROM pg_locks AS put JOIN pg_locks AS expiry "
            "ON put.pid = ANY(pg_blocking_pids(expiry.pid)) "
            "WHERE NOT put.granted AND NOT expiry.granted AND pg_backend_pid() = ANY(pg_blocking_pids(put.pid))) "
            "THEN RETURN; END IF; PERFORM pg_sleep(0.1); END LOOP; "
            "RAISE EXCEPTION 'expiry never waited behind member_put'; END; $hold$;\nCOMMIT;"
        )
        name = f"fictional-put-{job}"
        with ThreadPoolExecutor(max_workers=2) as pool:
            holding = pool.submit(self._capture_psql, blocker)
            bound = time.monotonic() + 20
            while self._upload_sql(
                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE query LIKE 'DO $hold$%' AND state = 'active');",
                role=keptturns.SUPERUSER,
            ) != "t":
                self.assertFalse(holding.done(), "The child lock was released early.")
                self.assertLess(time.monotonic(), bound, "The child lock was never taken.")
                time.sleep(0.1)
            writing = pool.submit(
                self._capture_psql,
                f"SET application_name = '{name}';\nSET statement_timeout = '45s';\n"
                f"SELECT state FROM member_put('{container}', {job}, 0, '{digest}', NULL, 2);",
                role="gideon_worker",
            )
            self._wait_for_member_lock(name)
            expired = self._upload_sql(
                "SET statement_timeout = '45s';\n"
                f"SELECT failure_reason FROM upload_expire('{container}');", role="gideon_upload",
            )
            for future in (holding, writing):
                result = future.result()
                self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(writing.result().stdout.strip(), "processing")
        self.assertEqual(expired, "deadline")
        self.assertEqual(self._upload_sql(f"SELECT member FROM document_members WHERE container = '{container}';"), child)

    def test_member_put_waiting_on_expiry_and_reopen_cannot_replace_the_new_attempts_link(self) -> None:
        digest, container, old = self._archive_upload()
        self._put_member(container, old, 0, reason="path")
        self._pass_upload_deadline(container)
        # The old put starts before commit and must recheck the job on the unlocked row.
        reopen = (
            f"SET application_name = 'invented-reopen-{old}';\nBEGIN;\n"
            f"SELECT failure_reason FROM upload_expire('{container}');\n"
            f"SELECT state FROM upload_open('{digest}', 600);\n"
            f"SELECT failure_reason FROM member_put('{container}', "
            f"(SELECT job_id FROM documents WHERE doc_id = '{container}'), 0, NULL, 'encrypted', 2);\n"
            "DO $wait$ BEGIN FOR probe IN 1..300 LOOP "
            "IF EXISTS (SELECT 1 FROM pg_locks WHERE NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid))) "
            "THEN RETURN; END IF; PERFORM pg_sleep(0.1); END LOOP; "
            "RAISE EXCEPTION 'old member_put never waited for reopen'; END; $wait$;\nCOMMIT;"
        )
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self._capture_psql, reopen)
            bound = time.monotonic() + 20
            while self._upload_sql(
                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                f"WHERE application_name = 'invented-reopen-{old}' AND query LIKE 'DO $wait$%' AND state = 'active');",
                role=keptturns.SUPERUSER,
            ) != "t":
                self.assertFalse(pending.done(), "The reopening transaction released its lock early.")
                self.assertLess(time.monotonic(), bound, "The reopening transaction never held its lock.")
                time.sleep(0.1)
            answer = self._upload_sql(
                "SET statement_timeout = '35s';\n"
                f"SELECT state FROM member_put('{container}', {old}, 0, NULL, 'empty', 2);",
            )
            result = pending.result()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.split(), ["deadline", "opened", "encrypted"])
        self.assertEqual(answer, "skip")
        self.assertNotEqual(self._upload_row(container)["job_id"], old)
        self.assertEqual(self._upload_sql(f"SELECT reason FROM document_members WHERE container = '{container}';"), "encrypted")

    def test_upload_open_joins_and_returns_the_ready_document(self) -> None:
        text = b"A fictional note from the moon observatory."
        sha256, doc_id, job_id = self._new_upload(text)
        standing = self._upload_row(doc_id)
        joined = self._upload_open(sha256, 1200)
        self.assertEqual(joined, {
            "doc_id": doc_id, "state": "processing", "failure_reason": None,
            "canonical_text_sha256": None, "deadline_at": standing["deadline_at"],
        })
        self.assertEqual(self._upload_row(doc_id), standing)
        self.assertEqual(self._upload_state(doc_id)["status"], "processing")
        self.assertEqual(self._upload_sql(f"SELECT upload_start('{doc_id}', {job_id});"), "run")
        self.assertEqual(self._upload_row(doc_id)["attempts"], 1)
        self._reserve_upload(doc_id, job_id)

        canonical_hash = hashlib.sha256(text.lower()).hexdigest()
        section_id = hashlib.sha256(b"fictional observatory section").hexdigest()
        self._upload_sql(
            "BEGIN;\n"
            f"SELECT upload_finish_ready('{doc_id}', {job_id}, '{sha256}', '{canonical_hash}', clock_timestamp());\n"
            "INSERT INTO sections (section_id, doc_id, pipeline, ordinal, section_type, typed_by, char_start, char_end) "
            f"VALUES ('{section_id}', '{doc_id}', '1.1.0', 0, 'unknown', 'none', 0, {len(text)});\n"
            "COMMIT;",
        )
        ready = self._upload_row(doc_id)
        self.assertEqual((ready["status"], ready["sha256"], ready["canonical_text_sha256"]),
                         ("ready", sha256, canonical_hash))
        self.assertEqual(ready["anchored_at"], ready["ingested_at"])
        state = self._upload_state(doc_id)
        self.assertEqual((state["status"], state["canonical_text_sha256"]), ("ready", canonical_hash))
        self.assertEqual(self._upload_open(sha256), {
            "doc_id": doc_id, "state": "ready", "failure_reason": None,
            "canonical_text_sha256": canonical_hash, "deadline_at": None,
        })
        self.assertEqual(self._upload_sql(f"SELECT upload_start('{doc_id}', {job_id});"), "skip")
        self.assertEqual(self._upload_state(doc_id, expire=True)["status"], "ready")
        self.assertEqual(self._upload_row(doc_id), ready)
        self.assertEqual(self._upload_sql(f"SELECT count(*) FROM sections WHERE doc_id = '{doc_id}';"), "1")
        jobs = json.loads(self._upload_sql(
            f"SELECT json_agg(json_build_object('id', id, 'args', args)) FROM procrastinate_jobs WHERE lock = '{doc_id}';",
        ))
        self.assertEqual(jobs, [{"id": job_id, "args": {"doc_id": doc_id, "sha256": sha256}}])

    def _upload_open_file(self, sha256: str, file_id: str) -> dict[str, Any]:
        return json.loads(self._upload_sql(
            f"SELECT row_to_json(r) FROM upload_open_file('{sha256}', 600, '{file_id}') AS r;",
            role="gideon_upload",
        ))

    def _session_upload(self, text: bytes) -> tuple[str, str]:
        digest, doc, job = self._new_upload(text)
        file = str(uuid.uuid4())
        self.assertEqual(self._upload_open_file(digest, file)["state"], "processing")
        self.assertEqual(self._upload_sql(f"SELECT upload_start('{doc}', {job});"), "run")
        self._reserve_upload(doc, job)
        self._upload_sql(f"SELECT upload_finish_ready('{doc}', {job}, '{digest}', '{digest}', clock_timestamp());")
        return file, doc

    def _session_tenant(self, chat: str) -> dict[str, Any] | None:
        rows = self._matter_rows(
            f"SELECT * FROM public.session_tenants() WHERE chat_id = '{chat}'", role=partitiondrops.RETENTION_ROLE,
        )
        self.assertLessEqual(len(rows), 1)
        return rows[0] if rows else None

    def _assert_session_files(self, chat: str, *files: str, bindings: int = 0) -> None:
        self.assertEqual(self._session_tenant(chat), {
            "chat_id": chat, "created_by": "person", "ended": False, "ended_at": None, "bindings": bindings,
            "files": [{"id": file, "added_by": "person"} for file in sorted(files)],
        })

    @staticmethod
    def _session_action(
        action: str, chat: str, files: list[dict[str, str]], run_id: str, ending: tuple[str, ...] = (),
    ) -> str:
        # The settle reads tonight's ending chats; the end takes none.
        chats = "" if action == "end" else ", ARRAY[" + ", ".join(f"'{c}'" for c in (chat, *ending)) + "]"
        return (
            f"SELECT public.session_{action}('{chat}', '{json.dumps(files)}'::jsonb, "
            f"'{run_id}'::uuid, '{gideon.__version__}'{chats});"
        )

    def _sweep_sql(self, statement: str) -> str:
        return self._upload_sql(statement, role=partitiondrops.RETENTION_ROLE)

    def _session_audit(self, run_id: str) -> list[dict[str, Any]]:
        return self._matter_rows(
            "SELECT kind, user_id, chat_id, release, detail FROM public.audit_log "
            f"WHERE run_id = '{run_id}' ORDER BY id"
        )

    def test_session_end_marks_once_and_closes_every_state_only_in_the_named_chat(self) -> None:
        chat, peer, matter = (uuid.uuid4().hex for _ in range(3))
        files: list[dict[str, str]] = []
        docs: list[str] = []
        for state in worker.BINDING_STATES:
            file, doc = self._session_upload(f"Fictitious {state} chat upload".encode())
            files.append({"id": file, "outcome": "gone"})
            docs.append(doc)
            self.assertEqual(self._upload_sql(
                f"SELECT state FROM session_bind('{chat}', '{file}', 'person');", role=UPLOAD_ROLE,
            ), "pending")
            if state == "indexed":
                self._upload_sql(
                    "UPDATE kb_documents SET state = 'indexed', indexed_at = now() "
                    f"WHERE kb_id = 'session:{chat}' AND doc_id = '{doc}';"
                )
            elif state == "removing":
                self.assertEqual(self._upload_sql(f"SELECT binding_close('session:{chat}', '{doc}');"), state)
        shared = docs[0]
        self.assertEqual(self._upload_sql(
            f"SELECT state FROM session_bind('{peer}', '{files[0]['id']}', 'person');", role=UPLOAD_ROLE,
        ), "pending")
        self.assertEqual(self._upload_sql(f"SELECT binding_open('{matter}', '{shared}', 'person');"), "pending")
        self.assertIsNone(self._session_tenant(matter))
        matter_before = self._matter_state(matter)

        def bindings() -> list[dict[str, Any]]:
            return self._matter_rows(
                "SELECT kb_id, doc_id, state FROM public.kb_documents "
                f"WHERE kb_id IN ('session:{chat}', 'session:{peer}', '{matter}') ORDER BY kb_id, doc_id"
            )

        before = bindings()
        self.assertCountEqual(
            [row["state"] for row in before if row["kb_id"] == f"session:{chat}"], worker.BINDING_STATES,
        )
        untouched = [row for row in before if row["kb_id"] != f"session:{chat}"]
        self.assertEqual(len(untouched), 2)
        peer_before = self._session_tenant(peer)
        undo_jobs = (
            f"FROM procrastinate_jobs WHERE task_name = '{worker.UNBIND_TASK}' "
            f"AND status = 'todo' AND args->>'kb_id' = 'session:{chat}'"
        )
        # A prior unbind can finish without removing the binding, so asking again must queue a replacement.
        marked: dict[str, Any] | None = None
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                if attempt:
                    self._upload_sql(
                        f"UPDATE procrastinate_jobs SET status = 'succeeded' WHERE id IN (SELECT id {undo_jobs});"
                    )
                run_id = str(uuid.uuid4())
                self.assertEqual(self._sweep_sql(self._session_action("end", chat, files, run_id)), str(len(docs)))
                self.assertCountEqual(bindings(), [
                    *untouched, *({"kb_id": f"session:{chat}", "doc_id": doc, "state": "removing"} for doc in docs),
                ])
                self.assertCountEqual(self._upload_sql(f"SELECT args->>'doc_id' {undo_jobs};").splitlines(), docs)
                self.assertEqual(self._session_audit(run_id), [{
                    "kind": "session_ended", "user_id": "person", "chat_id": chat, "release": gideon.__version__,
                    "detail": {"files": files, "bindings_asked": len(docs)},
                }])
                if attempt == 0:
                    self._upload_sql(
                        "UPDATE kb_registry SET expires_at = now() - interval '1 day' "
                        f"WHERE kb_id = 'session:{chat}' AND expires_at IS NOT NULL;", role=keptturns.SUPERUSER,
                    )
                    marked = self._session_tenant(chat)
                    assert marked is not None
                    self.assertTrue(marked["ended"])
                    self.assertIsInstance(marked["ended_at"], int)
                else:
                    self.assertEqual(self._session_tenant(chat), marked)
                self.assertEqual(self._session_tenant(peer), peer_before)
        run_id = str(uuid.uuid4())
        self.assertEqual(self._sweep_sql(self._session_action("settle", chat, files, run_id)), "waiting")
        self.assertEqual(self._session_audit(run_id), [])
        self._upload_sql(f"DELETE FROM kb_documents WHERE kb_id = 'session:{chat}';")
        self.assertEqual(self._sweep_sql(self._session_action("settle", chat, files, run_id)), "settled")
        self.assertEqual(bindings(), untouched)
        self.assertEqual(self._matter_state(matter), matter_before)
        self.assertEqual(self._session_tenant(peer), peer_before)

    def test_session_end_empties_a_chat_whose_zip_still_holds_its_own_members(self) -> None:
        root, *members = self._binding_archive()
        pending, _, removing = worker.BINDING_STATES
        docs = sorted((root, *members))
        # The zip alone attached, its members held by it; and every member also attached in
        # its own right, so some sort before the zip that holds them.
        for shape, attached in (("zip", (root,)), ("each", (root, *members))):
            with self.subTest(shape=shape):
                chat = uuid.uuid4().hex
                tenant = f"session:{chat}"
                # Registered after the archive's cleanups, so it runs first and frees their documents.
                self.addCleanup(
                    self._upload_sql,
                    f"DELETE FROM kb_documents WHERE kb_id = '{tenant}'; "
                    f"DELETE FROM kb_registry WHERE kb_id = '{tenant}';",
                    role=keptturns.SUPERUSER,
                )
                for doc in attached:
                    self.assertEqual(self._upload_sql(f"SELECT binding_open('{tenant}', '{doc}', 'person');"), pending)
                self.assertEqual(self._upload_sql(
                    f"SELECT doc_id, own FROM kb_documents WHERE kb_id = '{tenant}' ORDER BY doc_id;"
                ).splitlines(), [f"{doc}|{'t' if doc in attached else 'f'}" for doc in docs])
                # A second end finds every row removing with its unbind waiting and queues none.
                # A third follows refused unbinds and queues each row once again.
                jobs = (
                    f"FROM procrastinate_jobs WHERE task_name = '{worker.UNBIND_TASK}' "
                    f"AND status = 'todo' AND args->>'kb_id' = '{tenant}'"
                )
                for attempt in range(3):
                    if attempt == 2:
                        self._upload_sql(f"UPDATE procrastinate_jobs SET status = 'failed' WHERE id IN (SELECT id {jobs});")
                    run_id = str(uuid.uuid4())
                    self.assertEqual(self._sweep_sql(self._session_action("end", chat, [], run_id)), str(len(docs)))
                    self.assertEqual(self._upload_sql(
                        f"SELECT doc_id, state FROM kb_documents WHERE kb_id = '{tenant}' ORDER BY doc_id;"
                    ).splitlines(), [f"{doc}|{removing}" for doc in docs])
                    self.assertEqual(self._upload_sql(f"SELECT lock {jobs} ORDER BY lock;").splitlines(), docs)

    def test_session_close_rechecks_files_without_bindings_and_audits_only_committed_actions(self) -> None:
        chat = uuid.uuid4().hex
        first, later = str(uuid.uuid4()), str(uuid.uuid4())
        gone = [{"id": first, "outcome": "gone"}]
        deleted = [{"id": first, "outcome": "deleted"}]
        handled = [*gone, {"id": later, "outcome": "kept", "reason": "knowledge"}]

        def act(action: str, outcomes: list[dict[str, str]], expected: str, kind: str | None = None) -> None:
            run_id = str(uuid.uuid4())
            statement = self._session_action(action, chat, outcomes, run_id)
            self.assertEqual(self._sweep_sql(statement), expected)
            detail: dict[str, object] = {"files": outcomes}
            if kind == "session_ended":
                detail["bindings_asked"] = 0
            self.assertEqual(self._session_audit(run_id), [] if kind is None else [{
                "kind": kind, "user_id": "person", "chat_id": chat, "release": gideon.__version__, "detail": detail,
            }])

        act("end", gone, "absent")
        act("settle", gone, "absent")
        self.assertEqual(self._upload_sql(
            f"SELECT state FROM session_bind('{chat}', '{first}', 'person');", role=UPLOAD_ROLE,
        ), "unrecorded")
        self._assert_session_files(chat, first)
        act("settle", gone, "open")
        act("end", gone, "0", "session_ended")
        marked = self._session_tenant(chat)
        act("end", gone, "0")
        self.assertEqual(self._session_tenant(chat), marked)
        act("end", deleted, "0", "session_ended")
        self.assertEqual(self._upload_sql(
            f"SELECT state FROM session_bind('{chat}', '{later}', 'fixture-reader');", role=UPLOAD_ROLE,
        ), "unrecorded")
        act("settle", gone, "changed")
        current = self._session_tenant(chat)
        assert current is not None
        self.assertEqual(current["bindings"], 0)
        self.assertCountEqual(current["files"], [
            {"id": first, "added_by": "person"}, {"id": later, "added_by": "fixture-reader"},
        ])
        # Another chat's record of a file this tenant kept for knowledge holds the tenant open.
        peer = uuid.uuid4().hex
        self.assertEqual(self._upload_sql(
            f"SELECT state FROM session_bind('{peer}', '{later}', 'fixture-reader');", role=UPLOAD_ROLE,
        ), "unrecorded")
        act("settle", handled, "held")
        self.assertEqual(self._session_tenant(chat), current)
        # A peer ending in the same run holds nothing open, so the two chats close together.
        run_id = str(uuid.uuid4())
        statement = self._session_action("settle", chat, handled, run_id, (peer,))
        self.assertEqual(self._sweep_sql(statement), "settled")
        self.assertEqual(self._session_audit(run_id), [{
            "kind": "session_settled", "user_id": "person", "chat_id": chat, "release": gideon.__version__,
            "detail": {"files": handled},
        }])
        self.assertIsNotNone(self._session_tenant(peer))
        self.assertIsNone(self._session_tenant(chat))
        for table in ("kb_registry", "session_files"):
            self.assertEqual(self._upload_sql(
                f"SELECT count(*) FROM {table} WHERE kb_id = 'session:{chat}';", role=keptturns.SUPERUSER,
            ), "0")
        act("settle", handled, "absent")

    def test_session_audit_writers_refuse_invalid_outcomes_before_any_change(self) -> None:
        chat, file = uuid.uuid4().hex, str(uuid.uuid4())
        self._upload_sql(f"SELECT state FROM session_bind('{chat}', '{file}', 'person');", role=UPLOAD_ROLE)
        for action in ("end", "settle"):
            if action == "settle":
                self.assertEqual(self._sweep_sql(self._session_action("end", chat, [], str(uuid.uuid4()))), "0")
            before = self._session_tenant(chat)
            for item in (
                {"id": "invalid", "outcome": "deleted"},
                {"id": file, "outcome": "invented"},
                {"id": file, "outcome": "kept", "reason": "invented"},
                {"id": file, "outcome": "kept"},
                {"id": file, "outcome": "gone", "name": "invented.txt"},
            ):
                with self.subTest(action=action, outcome=item["outcome"]):
                    run_id = str(uuid.uuid4())
                    refused = self._capture_psql(
                        self._session_action(action, chat, [item], run_id), role=partitiondrops.RETENTION_ROLE,
                    )
                    self.assertNotEqual(refused.returncode, 0)
                    self.assertIn("P0001", refused.stderr)
                    self.assertEqual(self._session_tenant(chat), before)
                    self.assertEqual(self._session_audit(run_id), [])

    def test_session_file_claim_holds_renews_and_releases_an_interrupted_delete(self) -> None:
        file, doc = self._session_upload(b"Fictitious shared claim")
        chats = [uuid.uuid4().hex for _ in range(2)]
        for chat in chats:
            self.assertEqual(self._upload_sql(
                f"SELECT state FROM session_bind('{chat}', '{file}', 'person');", role=UPLOAD_ROLE,
            ), "pending")
        self.assertEqual(self._sweep_sql(f"SELECT session_file_claim('{file}', ARRAY['{chats[0]}']);"), "held")
        claim = f"SELECT session_file_claim('{file}', ARRAY['{chats[0]}', '{chats[1]}']);"
        self.assertEqual(self._sweep_sql(claim), "claimed")
        # Shorten the throwaway claim so renewal must extend its deadline without a real wait.
        table = f"public.session_file_claims WHERE file_id = '{file}'"
        prior = self._upload_sql(
            "UPDATE public.session_file_claims SET valid_until = clock_timestamp() + interval '1 minute' "
            f"WHERE file_id = '{file}' RETURNING valid_until;", role=keptturns.SUPERUSER,
        )
        self.assertEqual(self._sweep_sql(claim), "claimed")
        self.assertEqual(self._upload_sql(
            f"SELECT valid_until > '{prior}'::timestamptz FROM {table};", role=keptturns.SUPERUSER,
        ), "t")
        self._upload_sql(
            f"UPDATE public.session_file_claims SET valid_until = clock_timestamp() - interval '1 second' "
            f"WHERE file_id = '{file}';", role=keptturns.SUPERUSER,
        )
        renewed_chat = uuid.uuid4().hex
        self.assertEqual(self._upload_sql(
            f"SELECT doc_id = '{doc}', state FROM session_bind('{renewed_chat}', '{file}', 'person');", role=UPLOAD_ROLE,
        ), "t|pending")
        self.assertEqual(self._sweep_sql(f"SELECT session_file_claim('{uuid.uuid4()}', ARRAY[]::text[]);"), "claimed")
        self.assertEqual(self._upload_sql(f"SELECT count(*) FROM {table};", role=keptturns.SUPERUSER), "0")

    def _race_record_calls(
        self, first: str, first_role: str, second: str, second_role: str,
        *, locktype: str = "advisory",
    ) -> tuple[str, str]:
        """Wait for the peer's lock request so both transactions overlap even on a slow host."""

        name = f"fixture-file-{uuid.uuid4().hex}"
        winner = f"""
            SET application_name = '{name}';
            BEGIN;
            SET LOCAL ROLE {first_role};
            {first}
            RESET ROLE;
            DO $blocked$ BEGIN
                FOR probe IN 1..300 LOOP
                    IF EXISTS (SELECT FROM pg_locks WHERE locktype = '{locktype}' AND NOT granted
                               AND pg_backend_pid() = ANY(pg_blocking_pids(pid))) THEN RETURN; END IF;
                    PERFORM pg_sleep(0.1);
                END LOOP;
                RAISE EXCEPTION 'the other session never waited for the upload';
            END; $blocked$;
            COMMIT;
        """
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self._capture_psql, winner)
            bound = time.monotonic() + 20
            while True:
                active = self._upload_sql(
                    "SELECT EXISTS (SELECT FROM pg_stat_activity "
                    f"WHERE application_name = '{name}' AND state = 'active' AND ltrim(query) LIKE 'DO $blocked$%');",
                    role=keptturns.SUPERUSER,
                )
                if active == "t":
                    break
                if pending.done():
                    early = pending.result()
                    self.fail(f"First upload call exited early ({early.returncode}): {early.stderr}")
                self.assertLess(time.monotonic(), bound, "The first call never acquired the upload lock.")
                time.sleep(0.1)
            other = self._upload_sql(f"SET statement_timeout = '35s';\n{second}", role=second_role)
            committed = pending.result()
        self.assertEqual(committed.returncode, 0, committed.stderr)
        return committed.stdout.strip(), other

    def test_session_claim_and_turn_serialize_on_the_upload_in_both_commit_orders(self) -> None:
        for bind_first in (True, False):
            with self.subTest(bind_first=bind_first):
                chat = uuid.uuid4().hex
                file, doc = self._session_upload(f"Fictitious competing attachment {chat}".encode())
                bind = f"SELECT doc_id, state FROM session_bind('{chat}', '{file}', 'person');"
                claim = f"SELECT session_file_claim('{file}', ARRAY[]::text[]);"
                if bind_first:
                    self.assertEqual(
                        self._race_record_calls(bind, UPLOAD_ROLE, claim, partitiondrops.RETENTION_ROLE),
                        (f"{doc}|pending", "held"),
                    )
                    self._assert_session_files(chat, file, bindings=1)
                else:
                    self.assertEqual(
                        self._race_record_calls(claim, partitiondrops.RETENTION_ROLE, bind, UPLOAD_ROLE),
                        ("claimed", "|unrecorded"),
                    )
                    self.assertIsNone(self._session_tenant(chat))
                    self.assertEqual(self._upload_sql(
                        f"SELECT count(*) FROM kb_documents WHERE doc_id = '{doc}';"
                    ), "0")

    def test_session_sweep_entry_points_are_private_to_retention_and_the_tables_to_the_owner(self) -> None:
        file, chat = str(uuid.uuid4()), uuid.uuid4().hex
        statements = (
            "SELECT * FROM public.session_tenants();",
            f"SELECT public.session_file_claim('{file}', ARRAY[]::text[]);",
            self._session_action("end", chat, [], str(uuid.uuid4())),
            self._session_action("settle", chat, [], str(uuid.uuid4())),
        )
        for spec in stores.ROLE_SPECS:
            if spec.name in ("gideon", partitiondrops.RETENTION_ROLE):
                continue
            for statement in statements:
                with self.subTest(role=spec.name, statement=statement):
                    denied = self._capture_psql(f"SET ROLE {spec.name};\n{statement}")
                    self.assertNotEqual(denied.returncode, 0)
                    self.assertIn("42501", denied.stderr)
        for table in ("session_files", "session_file_claims", "kb_documents", "kb_registry", "documents", "audit_log"):
            with self.subTest(table=table):
                self._assert_matter_denied(partitiondrops.RETENTION_ROLE, f"SELECT * FROM public.{table} LIMIT 0;")
                self.assertEqual(self._sweep_sql(
                    f"SELECT has_table_privilege(current_user, 'public.{table}', "
                    "'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER') OR "
                    f"has_any_column_privilege(current_user, 'public.{table}', 'SELECT, INSERT, UPDATE, REFERENCES');"
                ), "f")

    def test_session_bind_reports_missing_processing_and_failed_uploads(self) -> None:
        file = str(uuid.uuid4())

        def bind(chat: str) -> str:
            reply = self._upload_sql(
                f"SELECT doc_id IS NULL, state FROM session_bind('{chat}', '{file}', 'person');", role=UPLOAD_ROLE,
            )
            self._assert_session_files(chat, file)
            return reply

        self.assertEqual(bind("fixture-unrecorded"), "t|unrecorded")
        digest, doc, job = self._new_upload(b"Fictitious failed attachment")
        self._upload_open_file(digest, file)
        self.assertEqual(bind("fixture-processing"), "f|processing")
        self.assertEqual(self._upload_sql(f"SELECT upload_start('{doc}', {job});"), "run")
        self.assertEqual(self._upload_sql(
            f"SELECT upload_finish_failed('{doc}', {job}, 'undecodable', '{digest}');",
        ), "t")
        self.assertEqual(bind("fixture-failed"), "f|failed")
        self.assertEqual(self._upload_sql(f"SELECT count(*) FROM kb_documents WHERE doc_id = '{doc}';"), "0")

    def test_session_bind_shares_a_document_within_one_chat_and_keeps_chats_apart(self) -> None:
        text = b"Fictitious shared attachment"
        first, doc = self._session_upload(text)
        second = str(uuid.uuid4())
        self.assertEqual(self._upload_open_file(hashlib.sha256(text).hexdigest(), second)["state"], "ready")

        def bind(chat: str, file: str) -> str:
            return self._upload_sql(
                f"SELECT doc_id = '{doc}', state FROM session_bind('{chat}', '{file}', 'person');",
                role=UPLOAD_ROLE,
            )

        def states(chat: str) -> str:
            return self._upload_sql(
                f"SELECT doc_id = '{doc}', state FROM session_binding_states('{chat}', ARRAY['{doc}']);",
                role=UPLOAD_ROLE,
            )

        self.assertEqual(bind("first", first), "t|pending")
        self._assert_session_files("first", first, bindings=1)
        self.assertEqual(bind("first", second), "t|pending")
        self._assert_session_files("first", first, second, bindings=1)
        self.assertEqual(bind("first", first), "t|pending")
        self.assertEqual(self._upload_sql(f"SELECT count(*) FROM kb_documents WHERE doc_id = '{doc}';"), "1")
        self.assertEqual(self._upload_sql(
            f"SELECT count(*) FROM procrastinate_jobs WHERE task_name = '{worker.BIND_TASK}' "
            f"AND status = 'todo' AND args = jsonb_build_object('kb_id', 'session:first', 'doc_id', '{doc}');",
        ), "1")
        self.assertEqual(states("first"), "t|pending")
        self.assertEqual(states("second"), "")

        # The worker would mark the first binding once its points were searchable.
        self._upload_sql(
            "UPDATE kb_documents SET state = 'indexed', indexed_at = now() "
            f"WHERE kb_id = 'session:first' AND doc_id = '{doc}';",
        )
        third = str(uuid.uuid4())
        self.assertEqual(self._upload_open_file(hashlib.sha256(text).hexdigest(), third)["state"], "ready")
        self.assertEqual(bind("first", second), "t|indexed")
        self.assertEqual(bind("first", third), "t|indexed")
        self._assert_session_files("first", first, second, third, bindings=1)
        self.assertEqual(bind("second", first), "t|pending")
        self.assertEqual(states("second"), "t|pending")
        self._upload_sql(f"SELECT binding_close('session:second', '{doc}');")
        self.assertEqual(states("second"), "t|removing")
        self.assertEqual(states("first"), "t|indexed")

    def test_session_bind_distinguishes_full_room_from_an_expired_reading(self) -> None:
        file, doc = self._session_upload(b"Fictitious attachment needing more room")
        self._upload_sql(f"SELECT binding_open('invented-original', '{doc}', 'person');")
        # Only a further binding needs room. Roll back each reading so later cases inherit a valid one.
        for reading, expected in (
            ("SELECT room_read(0, 0, 0, 0, 600);", "room"),
            ("UPDATE search_room SET valid_until = read_at WHERE id = 1;", "unread"),
        ):
            with self.subTest(expected=expected):
                rows = self._upload_sql(f"""
                    BEGIN;
                    {reading}
                    SET LOCAL ROLE {UPLOAD_ROLE};
                    SELECT state FROM session_bind('extra', '{file}', 'person');
                    SELECT count(*) FROM session_binding_states('extra', ARRAY['{doc}']);
                    SET LOCAL ROLE {partitiondrops.RETENTION_ROLE};
                    SELECT files = jsonb_build_array(jsonb_build_object('id', '{file}', 'added_by', 'person'))
                    FROM session_tenants() WHERE chat_id = 'extra';
                    ROLLBACK;
                """, role=keptturns.SUPERUSER)
                self.assertEqual(rows.splitlines()[-3:], [expected, "0", "t"])

    def test_session_functions_refuse_every_application_role_except_upload(self) -> None:
        for statement in (
            f"SELECT * FROM session_bind('invented', '{uuid.uuid4()}', 'person');",
            "SELECT * FROM session_binding_states('invented', ARRAY[repeat('a', 64)]);",
        ):
            for spec in stores.ROLE_SPECS:
                # The function owner always has execute. SET ROLE also covers roles without login.
                if spec.name in ("gideon", UPLOAD_ROLE):
                    continue
                with self.subTest(role=spec.name):
                    refused = self._capture_psql(f"SET ROLE {spec.name};\n{statement}")
                    self.assertNotEqual(refused.returncode, 0)
                    self.assertIn("42501", refused.stderr)

    def test_session_bind_commits_each_reserved_document_before_taking_the_next(self) -> None:
        left, left_doc = self._session_upload(b"Fictitious left attachment")
        right, right_doc = self._session_upload(b"Fictitious right attachment")

        def bind_pair(chat: str, first: str, second: str, peer: str, peer_doc: str) -> str:
            # Each connection must see the other's first commit before either takes its second lock.
            return self._upload_sql(f"""
                SET statement_timeout = '20s';
                BEGIN;
                SELECT state FROM session_bind('{chat}', '{first}', 'person');
                COMMIT;
                DO $wait$ BEGIN
                    WHILE NOT EXISTS (SELECT FROM session_binding_states('{peer}', ARRAY['{peer_doc}'])) LOOP
                        PERFORM pg_sleep(0.05);
                    END LOOP;
                END; $wait$;
                BEGIN;
                SELECT state FROM session_bind('{chat}', '{second}', 'person');
                COMMIT;
                SELECT count(*) FROM session_binding_states('{chat}', ARRAY['{left_doc}', '{right_doc}']);
            """, role=UPLOAD_ROLE)

        with ThreadPoolExecutor(max_workers=2) as pool:
            forward = pool.submit(bind_pair, "forward", left, right, "reverse", right_doc)
            reverse = pool.submit(bind_pair, "reverse", right, left, "forward", left_doc)
            for result in (forward, reverse):
                self.assertEqual(result.result().splitlines(), ["pending", "pending", "2"])

    @staticmethod
    def _document_remove(doc: str, files: list[str], run_id: str) -> str:
        gone = ", ".join(f"'{file}'" for file in files)
        return (
            f"SELECT public.document_remove('{doc}', ARRAY[{gone}]::text[], "
            f"'{run_id}'::uuid, '{gideon.__version__}');"
        )

    def _document_rows(self, doc: str) -> dict[str, Any]:
        """Read all seven tables together so a refusal can be checked against the same snapshot."""

        fields = []
        for table in (
            "documents", "chunks", "anchors", "sections", "document_members", "owui_files", "document_citations",
        ):
            where = f"r.container = '{doc}' OR r.member = '{doc}'" if table == "document_members" else f"r.doc_id = '{doc}'"
            fields.append(
                f"'{table}', ARRAY(SELECT to_jsonb(r) FROM public.{table} AS r "
                f"WHERE {where} ORDER BY to_jsonb(r))"
            )
        return json.loads(self._upload_sql(
            f"SELECT jsonb_build_object({', '.join(fields)});", role=keptturns.SUPERUSER,
        ))

    def _document_drops(self, doc: str) -> list[dict[str, Any]]:
        return self._matter_rows(f"SELECT * FROM public.document_home_drops WHERE doc_id = '{doc}'")

    def _drop_hashes(self, doc: str, drop: str) -> list[str | None]:
        # An array preserves the null for a matched empty drop, which unaligned psql prints as a blank.
        return json.loads(self._upload_sql(
            f"SELECT array_to_json(ARRAY(SELECT public.document_drop_read('{doc}', '{drop}')));"
        ))

    def _settle_drop(self, doc: str, drop: str) -> str:
        return self._upload_sql(f"SELECT public.document_drop_settle('{doc}', '{drop}');")

    def _document_jobs(self, doc: str) -> list[dict[str, Any]]:
        # The upload and every drop share the execution lock, so identify the task as well.
        return self._matter_rows(
            "SELECT id, queue_name, task_name, priority, lock, queueing_lock, args, status, scheduled_at "
            f"FROM public.procrastinate_jobs WHERE task_name = '{worker.DROP_HOMES_TASK}' "
            f"AND (lock = '{doc}' OR args->>'doc_id' = '{doc}') ORDER BY id"
        )

    def _assert_document_defer(self, job: dict[str, Any], doc: str, drop: str) -> None:
        self.assertEqual(job, {
            "id": job["id"], "queue_name": worker.BINDING_QUEUE, "task_name": worker.DROP_HOMES_TASK,
            "priority": worker.BINDING_PRIORITY, "lock": doc, "queueing_lock": None,
            "args": {"doc_id": doc, "drop_id": drop}, "status": "todo", "scheduled_at": None,
        })

    def _document_refusal(self, doc: str, files: list[str], answer: str) -> None:
        before = self._document_rows(doc)
        drops, jobs = self._document_drops(doc), self._document_jobs(doc)
        reserved = self._room_snapshot()["reserved_chunks"]
        run_id = str(uuid.uuid4())
        self.assertEqual(self._sweep_sql(self._document_remove(doc, files, run_id)), answer)
        self.assertEqual(self._document_rows(doc), before)
        self.assertEqual(self._document_drops(doc), drops)
        self.assertEqual(self._document_jobs(doc), jobs)
        self.assertEqual(self._room_snapshot()["reserved_chunks"], reserved)
        self.assertEqual(self._session_audit(run_id), [])

    def _document_chat(self) -> str:
        """Clear session references before the archive cleanups delete the bound files."""

        chat = uuid.uuid4().hex
        self.addCleanup(
            self._upload_sql,
            f"DELETE FROM session_files WHERE kb_id = 'session:{chat}'; "
            f"DELETE FROM kb_documents WHERE kb_id = 'session:{chat}'; "
            f"DELETE FROM kb_registry WHERE kb_id = 'session:{chat}';",
            role=keptturns.SUPERUSER,
        )
        return chat

    def test_document_candidates_exclude_bindings_processing_and_corpus_and_mark_members(self) -> None:
        root, small, large, inner, leaf = self._binding_archive()
        _, processing, _ = self._archive_upload()
        matter = self._binding_tenant()
        self.assertEqual(self._upload_sql(f"SELECT binding_open('{matter}', '{large}', 'person');"), "pending")
        file, chat = str(uuid.uuid4()), self._document_chat()
        self.assertEqual(self._upload_open_file(self._upload_row(leaf)["sha256"], file)["doc_id"], leaf)
        self.assertEqual(self._upload_sql(
            f"SELECT state FROM session_bind('{chat}', '{file}', 'person');", role=UPLOAD_ROLE,
        ), "pending")
        self._assert_session_files(chat, file, bindings=1)
        files = sorted(str(uuid.uuid4()) for _ in range(2))
        digest = self._upload_row(root)["sha256"]
        for identifier in reversed(files):
            self.assertEqual(self._upload_open_file(digest, identifier)["doc_id"], root)

        # A ready corpus row would pass the status filter, so only its profile excludes it.
        corpus = hashlib.sha256(f"Invented corpus {uuid.uuid4()}".encode()).hexdigest()
        ids = ", ".join(f"'{doc}'" for doc in (root, small, large, inner, leaf, processing, corpus))
        rows = self._upload_sql(f"""
            BEGIN;
            INSERT INTO source_snapshots (source, snapshot_date, base_url, sidecar_sha256, fetched_at, verified_at)
            VALUES ('{corpus}', current_date, 'https://invented.invalid/', '{corpus}', now(), now());
            INSERT INTO documents (doc_id, profile, source, source_snapshot, status, attempts, begun_at,
                                   sha256, canonical_text_sha256, ingested_at)
            VALUES ('{corpus}', 'caselaw', '{corpus}', current_date, 'ready', 1, now(), '{corpus}', '{corpus}', now());
            SET LOCAL ROLE {partitiondrops.RETENTION_ROLE};
            SELECT row_to_json(c) FROM public.document_candidates() AS c WHERE doc_id IN ({ids});
            ROLLBACK;
        """, role=keptturns.SUPERUSER)
        self.assertEqual([json.loads(line) for line in rows.splitlines()], sorted([
            {"doc_id": root, "status": "ready", "is_member": False, "file_ids": files},
            {"doc_id": small, "status": "ready", "is_member": True, "file_ids": []},
            {"doc_id": inner, "status": "ready", "is_member": True, "file_ids": []},
        ], key=lambda row: str(row["doc_id"])))
        self._document_refusal(processing, [], "processing")
        self._document_refusal(large, [], "bound")
        self._document_refusal(leaf, [file], "bound")

    def test_document_remove_preserves_each_holder_and_releases_the_complete_record_once(self) -> None:
        child_hash, child, _ = self._archive_upload()
        digest, doc, job = self._archive_upload()
        self.addCleanup(self._upload_sql, f"DELETE FROM public.document_home_drops WHERE doc_id = '{doc}';",
                        role=keptturns.SUPERUSER)
        files = sorted(str(uuid.uuid4()) for _ in range(2))
        for file in files:
            self.assertEqual(self._upload_open_file(digest, file)["doc_id"], doc)
        self.assertEqual(self._put_member(doc, job, 0, digest=child_hash)["doc_id"], child)
        self._put_member(doc, job, 1, reason="empty")
        second_hash = hashlib.sha256(f"Invented additional text {doc}".encode()).hexdigest()
        self._reserve_upload(doc, job, 3)
        self._upload_sql(f"""
            BEGIN;
            SELECT upload_finish_ready('{doc}', {job}, '{digest}', '{digest}', clock_timestamp());
            INSERT INTO sections (section_id, doc_id, pipeline, ordinal, section_type, typed_by, char_start, char_end)
            VALUES ('{doc}', '{doc}', '99.88.77', 0, 'unknown', 'none', 0, 33);
            INSERT INTO chunks (chunk_id, doc_id, pipeline, ordinal, section_id, section_type,
                                char_start, char_end, content_hash, token_count)
            VALUES ('{doc}', '{doc}', '99.88.77', 0, '{doc}', 'unknown', 0, 11, '{digest}', 3),
                   ('{child}', '{doc}', '99.88.77', 1, '{doc}', 'unknown', 11, 22, '{second_hash}', 3),
                   ('{second_hash}', '{doc}', '99.88.77', 2, '{doc}', 'unknown', 22, 33, '{digest}', 3);
            INSERT INTO anchors (anchor_id, doc_id, pipeline, kind, label, char_start, char_end, attrs)
            VALUES ('{doc}', '{doc}', '99.88.77', 'bates', 'Invented', 0, 11, jsonb_build_object());
            INSERT INTO document_citations (doc_id, pipeline, ordinal, char_start, char_end,
                                            cite_type, cite_form, reporter_cite, pattern_id)
            VALUES ('{doc}', '99.88.77', 0, 0, 11, 'case_cite', 'full', '1 Example 2', 'invented-case');
            COMMIT;
        """)
        self._document_refusal(doc, files[:1], "held")

        _, container, attempt = self._archive_upload()
        self.assertEqual(self._put_member(container, attempt, 0, digest=digest)["doc_id"], doc)
        self._document_refusal(doc, files, "member")
        self._put_member(container, attempt, 0, reason="empty")
        self._upload_sql(
            f"UPDATE documents SET superseded_by = '{doc}' WHERE doc_id = '{container}';", role=keptturns.SUPERUSER,
        )
        self._document_refusal(doc, files, "superseded")
        self._upload_sql(
            f"UPDATE documents SET superseded_by = NULL WHERE doc_id = '{container}';", role=keptturns.SUPERUSER,
        )

        before = self._document_rows(doc)
        self.assertTrue(all(before.values()))
        reserved = self._room_snapshot()["reserved_chunks"]
        size = before["documents"][0]["room_chunks"]
        self.assertGreater(size, 0)
        run_id = str(uuid.uuid4())
        self.assertEqual(self._sweep_sql(self._document_remove(doc, files, run_id)), "removed")
        self.assertEqual(self._document_rows(doc), dict.fromkeys(before, []))
        self.assertEqual(self._room_snapshot()["reserved_chunks"], reserved - size)
        self.assertEqual(self._upload_row(child)["status"], "processing")
        owed, = self._document_drops(doc)
        self.assertEqual(owed["doc_id"], doc)
        self.assertEqual(owed["content_hashes"], sorted({chunk["content_hash"] for chunk in before["chunks"]}))
        self.assertIsNotNone(owed["removed_at"])
        deferred, = self._document_jobs(doc)
        self._assert_document_defer(deferred, doc, owed["drop_id"])
        self.assertEqual(self._session_audit(run_id), [{
            "kind": documentends.REMOVED_KIND, "user_id": None, "chat_id": None, "release": gideon.__version__,
            "detail": {
                "doc_id": doc, "gone_file_ids": files, "chunks": len(before["chunks"]),
                "anchors": len(before["anchors"]), "sections": len(before["sections"]),
                "member_links": len(before["document_members"]),
            },
        }])
        self._document_refusal(doc, files, "absent")

        # A second removal can contribute no hashes and still owe the first upload's points.
        first = owed["drop_id"]
        self.assertEqual(self._drop_hashes(doc, first), owed["content_hashes"])
        self.assertEqual(self._drop_hashes(child, first), [])
        self.assertEqual(self._settle_drop(child, first), "absent")
        self.assertEqual(self._upload_open(digest)["state"], "opened")
        fresh = self._upload_row(doc)
        self.assertEqual(self._upload_sql(
            f"SELECT upload_finish_failed('{doc}', {fresh['job_id']}, 'empty', '{digest}');"
        ), "t")
        self.assertEqual(self._document_rows(doc)["chunks"], [])
        self.assertEqual(self._sweep_sql(self._document_remove(doc, [], str(uuid.uuid4()))), "removed")
        rewritten, = self._document_drops(doc)
        second = rewritten["drop_id"]
        self.assertNotEqual(first, second)
        self.assertEqual(rewritten["content_hashes"], owed["content_hashes"])
        self.assertGreaterEqual(rewritten["removed_at"], owed["removed_at"])
        old, new = self._document_jobs(doc)
        self.assertEqual(old, deferred)
        self._assert_document_defer(new, doc, second)
        self.assertEqual(self._drop_hashes(doc, first), [])
        self.assertEqual(self._settle_drop(doc, first), "absent")
        self.assertEqual(self._drop_hashes(doc, second), owed["content_hashes"])
        # The older task still waits on this document lock, but it cannot finish the replacement's work.
        self._upload_sql(f"UPDATE procrastinate_jobs SET status = 'failed' WHERE id = {new['id']};")
        self.assertEqual(self._sweep_sql("SELECT * FROM public.document_drops_ask();"), "0|1")
        stale, failed, retry = self._document_jobs(doc)
        self.assertEqual(stale, old)
        self.assertEqual(failed, {**new, "status": "failed"})
        self._assert_document_defer(retry, doc, second)
        self.assertEqual(self._settle_drop(doc, second), "settled")
        self.assertEqual(self._drop_hashes(doc, second), [])
        self.assertEqual(self._settle_drop(doc, second), "absent")
        self.assertEqual(self._document_drops(doc), [])

    def test_document_drops_ask_waits_for_the_current_job_and_reasks_after_it_finishes(self) -> None:
        digest, doc, attempt = self._archive_upload()
        self.addCleanup(self._upload_sql, f"DELETE FROM public.document_home_drops WHERE doc_id = '{doc}';",
                        role=keptturns.SUPERUSER)
        self.assertEqual(self._upload_sql(f"SELECT upload_finish_failed('{doc}', {attempt}, 'empty', '{digest}');"), "t")
        self.assertEqual(self._sweep_sql(self._document_remove(doc, [], str(uuid.uuid4()))), "removed")
        row, = self._document_drops(doc)
        drop = row["drop_id"]
        self.assertEqual(row["content_hashes"], [])
        self.assertEqual(self._drop_hashes(doc, drop), [None])
        job, = self._document_jobs(doc)
        self._assert_document_defer(job, doc, drop)

        ask = "SELECT waiting, asked FROM public.document_drops_ask();"
        self.assertEqual(self._sweep_sql(ask), "1|0")
        self.assertEqual(self._document_jobs(doc), [job])
        self._upload_sql(f"UPDATE procrastinate_jobs SET status = 'doing' WHERE id = {job['id']};")
        self.assertEqual(self._sweep_sql(ask), "1|0")
        self._upload_sql(f"UPDATE procrastinate_jobs SET status = 'succeeded' WHERE id = {job['id']};")
        self.assertEqual(self._sweep_sql(ask), "0|1")
        finished, replacement = self._document_jobs(doc)
        self.assertEqual(finished, {**job, "status": "succeeded"})
        self.assertGreater(replacement["id"], job["id"])
        self._assert_document_defer(replacement, doc, drop)
        self.assertEqual(self._document_drops(doc), [row])
        self.assertEqual(self._sweep_sql(ask), "1|0")

        # A drop that met an upload of the same bytes left its row on purpose, so its re-ask is no failure.
        self._upload_sql(f"UPDATE procrastinate_jobs SET status = 'succeeded' WHERE id = {replacement['id']};")
        self.assertEqual(self._upload_open(digest)["state"], "opened")
        self.assertEqual(self._sweep_sql(ask), "1|0")
        *_, waited = self._document_jobs(doc)
        self.assertGreater(waited["id"], replacement["id"])
        self._assert_document_defer(waited, doc, drop)
        self._upload_sql(f"UPDATE procrastinate_jobs SET status = 'succeeded' WHERE id = {waited['id']};")
        fresh = self._upload_row(doc)
        self.assertEqual(self._upload_sql(
            f"SELECT upload_finish_failed('{doc}', {fresh['job_id']}, 'empty', '{digest}');"
        ), "t")
        self.assertEqual(self._sweep_sql(ask), "0|1")
        self.assertEqual(self._settle_drop(doc, drop), "settled")
        self.assertEqual(self._sweep_sql(ask), "0|0")

    def test_document_remove_refuses_malformed_arguments_before_writing(self) -> None:
        file, doc = self._session_upload(f"Invented invalid arguments {uuid.uuid4()}".encode())
        self.addCleanup(self._remove_archive_document, doc)
        run_id = str(uuid.uuid4())
        files = f"ARRAY['{file}']"
        valid = [f"'{doc}'", files, f"'{run_id}'::uuid", f"'{gideon.__version__}'"]
        before = self._document_rows(doc)
        reserved = self._room_snapshot()["reserved_chunks"]
        for index, invalid in enumerate((
            ("NULL", f"'{doc[:-1]}'", f"'A{doc[1:]}'", "repeat('g', 64)"),
            ("NULL", "ARRAY[NULL]::text[]", f"ARRAY['{file}', '{file}']", f"ARRAY[{files}]",
             f"ARRAY['{file}', 'invented']", f"ARRAY['{file.replace('-4', '-3')}']"),
            ("NULL", "'invented'::uuid"),
            ("NULL", "''", "'01.2.3'", "'1.2.3-'", "'1.2.3+invented'"),
        )):
            for value in invalid:
                with self.subTest(argument=index, value=value):
                    args = valid.copy()
                    args[index] = value
                    refused = self._capture_psql(
                        f"SELECT public.document_remove({', '.join(args)});", role=partitiondrops.RETENTION_ROLE,
                    )
                    self.assertNotEqual(refused.returncode, 0)
                    self.assertIn("22P02" if value == "'invented'::uuid" else "P0001", refused.stderr)
        self.assertEqual(self._document_rows(doc), before)
        self.assertEqual(self._document_drops(doc), [])
        self.assertEqual(self._document_jobs(doc), [])
        self.assertEqual(self._room_snapshot()["reserved_chunks"], reserved)
        self.assertEqual(self._session_audit(run_id), [])

    def test_document_foreign_key_lookups_use_their_indexes(self) -> None:
        key = hashlib.sha256(b"Invented section or document").hexdigest()
        for table, column in (
            ("chunks", "section_id"), ("citations", "section_id"),
            ("sections", "parent_section_id"), ("documents", "superseded_by"),
        ):
            with self.subTest(table=table, column=column):
                plan = self._upload_sql(f"""
                    BEGIN;
                    SET LOCAL enable_seqscan = off;
                    EXPLAIN SELECT 1 FROM public.{table} WHERE {column} = '{key}';
                    ROLLBACK;
                """, role=keptturns.SUPERUSER)
                self.assertIn(f"{table}_{column}_idx", plan)
                self.assertIn("Index Cond", plan)

    def test_document_functions_limit_each_role_and_the_owed_table_stays_private(self) -> None:
        doc = hashlib.sha256(b"Invented missing upload").hexdigest()
        pair = f"'{doc}', '{uuid.uuid4()}'::uuid"
        retention = (
            "SELECT * FROM public.document_candidates();",
            self._document_remove(doc, [], str(uuid.uuid4())),
            "SELECT * FROM public.document_drops_ask();",
        )
        drops = (f"SELECT public.document_drop_read({pair});", f"SELECT public.document_drop_settle({pair});")
        for spec in stores.ROLE_SPECS:
            if spec.name == "gideon":
                continue
            denied = ["SELECT * FROM public.document_home_drops LIMIT 0;"]
            if spec.name != partitiondrops.RETENTION_ROLE:
                denied.extend(retention)
            if spec.name != worker.WORKER_ROLE:
                denied.extend(drops)
            for statement in denied:
                with self.subTest(role=spec.name, statement=statement):
                    self._assert_matter_denied(keptturns.SUPERUSER, f"SET ROLE {spec.name};\n{statement}")

    def _race_document_remove(
        self, doc: str, file: str, action: str, role: str, *, remove_first: bool,
    ) -> tuple[str, str]:
        """A waiter on a document row needs the owning transaction to finish before it can proceed."""

        self.addCleanup(self._upload_sql, f"DELETE FROM public.document_home_drops WHERE doc_id = '{doc}'; "
                        f"DELETE FROM procrastinate_jobs WHERE task_name = '{worker.DROP_HOMES_TASK}' AND lock = '{doc}';",
                        role=keptturns.SUPERUSER)
        run_id = str(uuid.uuid4())
        remove = self._document_remove(doc, [file], run_id)
        if remove_first:
            answer, other = self._race_record_calls(
                remove, partitiondrops.RETENTION_ROLE, action, role, locktype="transactionid",
            )
        else:
            other, answer = self._race_record_calls(
                action, role, remove, partitiondrops.RETENTION_ROLE, locktype="transactionid",
            )
        audit = self._session_audit(run_id)
        self.assertEqual([row["kind"] for row in audit], [documentends.REMOVED_KIND] if remove_first else [])
        return answer, other

    def test_document_removal_and_same_bytes_upload_in_both_commit_orders(self) -> None:
        for remove_first in (True, False):
            with self.subTest(remove_first=remove_first):
                file, doc = self._session_upload(f"Invented duplicate upload {uuid.uuid4()}".encode())
                self.addCleanup(self._remove_archive_document, doc)
                original = self._upload_row(doc)
                new_file = str(uuid.uuid4())
                upload = f"SELECT doc_id, state FROM upload_open_file('{original['sha256']}', 600, '{new_file}');"
                outcomes = self._race_document_remove(doc, file, upload, UPLOAD_ROLE, remove_first=remove_first)
                row = self._upload_row(doc)
                if remove_first:
                    self.assertEqual(outcomes, ("removed", f"{doc}|opened"))
                    self.assertEqual(row["status"], "processing")
                    self.assertIsNone(row["sha256"])
                    self.assertIsNone(row["canonical_text_sha256"])
                    self.assertIsNotNone(row["deadline_at"])
                    self.assertNotEqual(row["job_id"], original["job_id"])
                    # The drop also waits under this lock, so inspect the replacement upload by its own job id.
                    fresh, = self._matter_rows(
                        "SELECT task.lock, task.args, task.status, task.queueing_lock, "
                        "(task.queue_name, task.task_name, task.priority) IS NOT DISTINCT FROM "
                        "(source.queue_name, source.task_name, source.priority) AS same_route "
                        f"FROM procrastinate_jobs AS task JOIN procrastinate_jobs AS source ON source.id = {original['job_id']} "
                        f"WHERE task.id = {row['job_id']}"
                    )
                    self.assertEqual(fresh, {
                        "lock": doc, "queueing_lock": None, "args": {"doc_id": doc, "sha256": original["sha256"]},
                        "status": "todo", "same_route": True,
                    })
                    expected = [new_file]
                else:
                    self.assertEqual(outcomes, ("held", f"{doc}|ready"))
                    self.assertEqual(row, original)
                    expected = sorted([file, new_file])
                self.assertEqual(self._upload_sql(
                    f"SELECT file_id FROM owui_files WHERE doc_id = '{doc}' ORDER BY file_id;"
                ).splitlines(), expected)

    def test_document_removal_and_session_bind_in_both_commit_orders(self) -> None:
        for remove_first in (True, False):
            with self.subTest(remove_first=remove_first):
                file, doc = self._session_upload(f"Invented racing turn {uuid.uuid4()}".encode())
                self.addCleanup(self._remove_archive_document, doc)
                chat = self._document_chat()
                # The bind reads the old file before waiting, so the next statement checks its transaction survived.
                bind = f"""
                    BEGIN;
                    SELECT doc_id, state FROM session_bind('{chat}', '{file}', 'person');
                    SELECT count(*) FROM session_binding_states('{chat}', ARRAY['{doc}']);
                    COMMIT;
                """ if remove_first else f"SELECT doc_id, state FROM session_bind('{chat}', '{file}', 'person');"
                outcomes = self._race_document_remove(doc, file, bind, UPLOAD_ROLE, remove_first=remove_first)
                self._assert_session_files(chat, file, bindings=int(not remove_first))
                if remove_first:
                    self.assertEqual(outcomes, ("removed", "|unrecorded\n0"))
                    self.assertFalse(any(self._document_rows(doc).values()))
                else:
                    self.assertEqual(outcomes, ("bound", f"{doc}|pending"))
                    self.assertEqual(self._upload_row(doc)["status"], "ready")
                    self.assertEqual(self._upload_sql(
                        f"SELECT state FROM kb_documents WHERE kb_id = 'session:{chat}' AND doc_id = '{doc}';"
                    ), "pending")

    def test_document_removal_and_member_put_in_both_commit_orders(self) -> None:
        for remove_first in (True, False):
            with self.subTest(remove_first=remove_first):
                file, doc = self._session_upload(f"Invented racing member {uuid.uuid4()}".encode())
                self.addCleanup(self._remove_archive_document, doc)
                original = self._upload_row(doc)
                _, container, job = self._archive_upload()
                put = f"SELECT doc_id, state FROM member_put('{container}', {job}, 0, '{original['sha256']}', NULL, 2);"
                outcomes = self._race_document_remove(doc, file, put, worker.WORKER_ROLE, remove_first=remove_first)
                self.assertEqual(self._upload_sql(
                    f"SELECT member FROM document_members WHERE container = '{container}' AND position = 0;"
                ), doc)
                row = self._upload_row(doc)
                if remove_first:
                    self.assertEqual(outcomes, ("removed", f"{doc}|opened"))
                    self.assertEqual(row["status"], "processing")
                    self.assertEqual(row["deadline_at"], self._upload_row(container)["deadline_at"])
                    self.assertNotEqual(row["job_id"], original["job_id"])
                    # The first upload's job still waits under the same lock, so read the fresh row's own.
                    fresh = json.loads(self._upload_sql(
                        "SELECT row_to_json(j) FROM (SELECT task.lock, task.args, task.status, "
                        "(task.queue_name, task.task_name, task.priority) IS NOT DISTINCT FROM "
                        "(source.queue_name, source.task_name, source.priority) AS same_route "
                        f"FROM procrastinate_jobs AS task JOIN procrastinate_jobs AS source ON source.id = {job} "
                        f"WHERE task.id = {row['job_id']}) AS j;",
                    ))
                    self.assertEqual(fresh, {
                        "lock": doc, "args": {"doc_id": doc, "sha256": original["sha256"], "depth": 2},
                        "status": "todo", "same_route": True,
                    })
                    self.assertEqual(self._document_rows(doc)["owui_files"], [])
                else:
                    self.assertEqual(outcomes, ("member", f"{doc}|ready"))
                    self.assertEqual(row, original)
                    self.assertEqual(self._document_rows(doc)["owui_files"][0]["file_id"], file)

    def test_asserted_citations_belong_only_to_the_matter_and_leave_with_it(self) -> None:
        _, matter, _ = self._archive_upload()
        opinion = hashlib.sha256(f"Invented opinion {uuid.uuid4()}".encode()).hexdigest()
        section = hashlib.sha256(f"Invented section {matter}".encode()).hexdigest()
        citation = hashlib.sha256(f"Invented citation {matter}".encode()).hexdigest()
        # A fictitious pipeline keeps the fixture independent of the installed corpus.
        pipeline = "99.88.77"
        insert = (
            "INSERT INTO document_citations (doc_id, pipeline, ordinal, char_start, char_end, "
            "cite_type, cite_form, reporter_cite, pattern_id) VALUES "
        )
        first = f"'{pipeline}', 0, 0, 11, 'case_cite', 'full', '1 Example 2', 'invented-case'"
        self._upload_sql(
            f"{insert}('{matter}', {first}), "
            f"('{matter}', '{pipeline}', 1, 13, 16, 'case_cite', 'id', '1 Example 2', 'invented-id');"
        )
        count = f"SELECT count(*) FROM document_citations WHERE doc_id = '{matter}';"
        self.assertEqual(self._upload_sql(count, role=keptturns.SUPERUSER), "2")

        # ON_ERROR_STOP closes each failed transaction with its fixtures still uncommitted.
        outside_matter = self._capture_psql(f"""
            BEGIN;
            INSERT INTO source_snapshots (source, snapshot_date, base_url, sidecar_sha256, fetched_at, verified_at)
            VALUES ('{opinion}', current_date, 'https://invented.invalid/', '{opinion}', now(), now());
            INSERT INTO documents (doc_id, profile, source, source_snapshot, status, attempts, begun_at)
            VALUES ('{opinion}', 'caselaw', '{opinion}', current_date, 'processing', 0, now());
            {insert}('{opinion}', {first});
            ROLLBACK;
        """, role="gideon_worker")
        self.assertNotEqual(outside_matter.returncode, 0)
        self.assertIn("PGC03", outside_matter.stderr)

        in_graph = self._capture_psql(f"""
            BEGIN;
            INSERT INTO sections (section_id, doc_id, pipeline, ordinal, section_type, typed_by, char_start, char_end)
            VALUES ('{section}', '{matter}', '{pipeline}', 0, 'unknown', 'none', 0, 16);
            INSERT INTO citations (citation_id, doc_id, pipeline, ordinal, char_start, char_end,
                                   section_id, section_type, cite_type, cite_form, raw_cite, pattern_id)
            VALUES ('{citation}', '{matter}', '{pipeline}', 0, 0, 11, '{section}', 'unknown',
                    'case_cite', 'full', '1 Example 2', 'invented-case');
            ROLLBACK;
        """, role="gideon_worker")
        self.assertNotEqual(in_graph.returncode, 0)
        self.assertIn("PGC01", in_graph.stderr)

        for role in ("gideon_ro_turn", "gideon_ro_metrics", "gideon_ro_session", "gideon_ro_sibling"):
            with self.subTest(role=role):
                denied = self._capture_psql(
                    f"SELECT * FROM document_citations WHERE doc_id = '{matter}';", role=role,
                )
                self.assertNotEqual(denied.returncode, 0)
                self.assertIn("42501", denied.stderr)

        self._upload_sql(f"DELETE FROM documents WHERE doc_id = '{matter}';", role=keptturns.SUPERUSER)
        self.assertEqual(self._upload_sql(count, role=keptturns.SUPERUSER), "0")

    def test_upload_open_file_records_each_id_once_and_cascades_on_delete(self) -> None:
        sha256 = hashlib.sha256(b"FICTITIOUS_SHARED_UPLOAD").hexdigest()
        first, second = str(uuid.uuid4()), str(uuid.uuid4())
        opened = self._upload_open_file(sha256, first)
        self.assertEqual(opened["state"], "opened")
        doc_id = opened["doc_id"]
        self.assertEqual(doc_id, hashlib.sha256(b"matter\n" + sha256.encode("ascii")).hexdigest())
        rows = (
            "SELECT row_to_json(f) FROM (SELECT file_id, doc_id, seen_at FROM owui_files "
            f"WHERE doc_id = '{doc_id}') AS f ORDER BY file_id;"
        )
        original = json.loads(self._upload_sql(rows))
        self.assertEqual((original["file_id"], original["doc_id"]), (first, doc_id))
        self.assertIsNotNone(original["seen_at"])
        joined = self._upload_open(sha256)
        self.assertEqual(self._upload_open_file(sha256, second), joined)
        standing = self._upload_sql(rows)
        bindings = [json.loads(row) for row in standing.splitlines()]
        self.assertEqual([row["file_id"] for row in bindings], sorted((first, second)))
        self.assertIn(original, bindings)
        self.assertEqual(self._upload_open_file(sha256, first), joined)
        self.assertEqual(self._upload_sql(rows), standing)
        self.assertEqual(self._upload_sql(f"SELECT count(*) FROM procrastinate_jobs WHERE lock = '{doc_id}';"), "1")

        other = hashlib.sha256(b"FICTITIOUS_OTHER_UPLOAD").hexdigest()
        other_id = hashlib.sha256(b"matter\n" + other.encode("ascii")).hexdigest()
        for file_id in (first, "FICTITIOUS_INVALID_ID"):
            with self.subTest(file_id=file_id):
                refused = self._capture_psql(
                    f"SELECT * FROM upload_open_file('{other}', 600, '{file_id}');", role="gideon_upload",
                )
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn("P0001", refused.stderr)
                self.assertEqual(self._upload_sql(rows), standing)
                self.assertEqual(self._upload_sql(f"SELECT count(*) FROM documents WHERE doc_id = '{other_id}';"), "0")
        self._upload_sql(f"DELETE FROM documents WHERE doc_id = '{doc_id}';", role=keptturns.SUPERUSER)
        self.assertEqual(self._upload_sql(rows), "")

    def test_upload_open_file_room_refusal_leaves_no_file_or_document(self) -> None:
        sha256 = hashlib.sha256(b"FICTITIOUS_NO_ROOM").hexdigest()
        file_id = str(uuid.uuid4())
        self._upload_sql("SELECT room_read(0, 0, 0, 0, 600);")
        try:
            refused = self._upload_open_file(sha256, file_id)
            self.assertEqual((refused["state"], refused["failure_reason"]), ("failed", "room"))
            self.assertEqual(self._upload_sql(f"SELECT count(*) FROM owui_files WHERE file_id = '{file_id}';"), "0")
            self.assertEqual(self._upload_sql(f"SELECT count(*) FROM documents WHERE doc_id = '{refused['doc_id']}';"), "0")
        finally:
            self._upload_sql("SELECT room_read(1000000, 0, 0, 0, 600);")

    def test_upload_open_file_concurrent_conflict_rolls_back_the_document_and_job(self) -> None:
        file_id = str(uuid.uuid4())
        winner = hashlib.sha256(b"FICTITIOUS_WINNING_UPLOAD").hexdigest()
        loser = hashlib.sha256(b"FICTITIOUS_LOSING_UPLOAD").hexdigest()
        winner_id = hashlib.sha256(b"matter\n" + winner.encode("ascii")).hexdigest()
        loser_id = hashlib.sha256(b"matter\n" + loser.encode("ascii")).hexdigest()
        # The second session must pass the initial lookup and block on the
        # uncommitted file id after opening its own document and job.
        winner_sql = (
            "SET application_name = 'fictitious-file-winner';\n"
            "BEGIN;\n"
            f"SELECT state FROM upload_open_file('{winner}', 600, '{file_id}');\n"
            "DO $wait$ BEGIN "
            "FOR probe IN 1..300 LOOP "
            "IF EXISTS (SELECT 1 FROM pg_locks WHERE NOT granted "
            "AND pg_backend_pid() = ANY(pg_blocking_pids(pid))) THEN RETURN; END IF; "
            "PERFORM pg_sleep(0.1); END LOOP; "
            "RAISE EXCEPTION 'file id insert never waited'; END; $wait$;\n"
            "COMMIT;"
        )
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self._capture_psql, winner_sql, role="gideon_upload")
            bound = time.monotonic() + 20
            while True:
                active = self._upload_sql(
                    "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                    "WHERE application_name = 'fictitious-file-winner' AND state = 'active' "
                    "AND query LIKE 'DO $wait$%');", role=keptturns.SUPERUSER,
                )
                if active == "t":
                    break
                if pending.done():
                    early = pending.result()
                    self.fail(f"Winner exited before the competing insert ({early.returncode}): {early.stderr}")
                self.assertLess(time.monotonic(), bound, "The winning transaction never held the file id.")
                time.sleep(0.1)
            refused = self._capture_psql(
                "SET statement_timeout = '35s';\n"
                f"SELECT * FROM upload_open_file('{loser}', 600, '{file_id}');", role="gideon_upload",
            )
            committed = pending.result()
        self.assertEqual(committed.returncode, 0, committed.stderr)
        self.assertEqual(committed.stdout.strip(), "opened")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("P0001", refused.stderr)
        self.assertEqual(self._upload_sql(f"SELECT doc_id FROM owui_files WHERE file_id = '{file_id}';"), winner_id)
        row = self._upload_row(winner_id)
        self.assertEqual(row["status"], "processing")
        self.assertEqual(self._upload_sql(f"SELECT id FROM procrastinate_jobs WHERE lock = '{winner_id}';"), str(row["job_id"]))
        self.assertEqual(self._upload_sql(f"SELECT count(*) FROM documents WHERE doc_id = '{loser_id}';"), "0")
        self.assertEqual(self._upload_sql(f"SELECT count(*) FROM procrastinate_jobs WHERE lock = '{loser_id}';"), "0")

    def _deadline_hits(self, job_id: int) -> list[dict[str, Any]]:
        return json.loads(self._upload_sql(
            "SELECT coalesce(json_agg(h), '[]') FROM upload_deadline_hits AS h "
            f"WHERE job_id = {job_id};", role="gideon_ro_metrics",
        ))

    def _assert_deadline_hit(self, job_id: int, closed_by: str, attempts: int, at: str) -> dict[str, Any]:
        hits = self._deadline_hits(job_id)
        self.assertEqual(len(hits), 1)
        hit = hits[0]
        self.assertEqual(
            (hit["job_id"], hit["closed_by"], hit["attempts"], hit["at"]), (job_id, closed_by, attempts, at),
        )
        return hit

    def _expire_behind_lock(self, first_statement: str, doc_id: str, *, role: str, lock_type: str) -> dict[str, Any]:
        # Hold the first transaction until Postgres sees expire waiting on its lock.
        first_sql = (
            "SET application_name = 'fictional-upload-close';\n"
            "BEGIN;\n"
            f"{first_statement}\n"
            "DO $wait$ BEGIN "
            "FOR probe IN 1..300 LOOP "
            f"IF EXISTS (SELECT 1 FROM pg_locks WHERE locktype = '{lock_type}' AND NOT granted "
            "AND pg_backend_pid() = ANY(pg_blocking_pids(pid))) THEN RETURN; END IF; "
            "PERFORM pg_sleep(0.1); END LOOP; "
            "RAISE EXCEPTION 'upload expire never waited for the first close'; END; $wait$;\n"
            "COMMIT;"
        )
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self._capture_psql, first_sql, role=role)
            bound = time.monotonic() + 20
            while True:
                active = self._upload_sql(
                    "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                    "WHERE application_name = 'fictional-upload-close' AND state = 'active' "
                    "AND query LIKE 'DO $wait$%');", role=keptturns.SUPERUSER,
                )
                if active == "t":
                    break
                if pending.done():
                    early = pending.result()
                    self.fail(f"First close exited before the second ({early.returncode}): {early.stderr}")
                self.assertLess(time.monotonic(), bound, "The first close never held its lock.")
                time.sleep(0.1)
            expired = json.loads(self._upload_sql(
                "SET statement_timeout = '35s';\n"
                f"SELECT row_to_json(r) FROM upload_expire('{doc_id}') AS r;", role="gideon_upload",
            ))
            committed = pending.result()
            self.assertEqual(committed.returncode, 0, committed.stderr)
        return expired

    def test_upload_deadline_first_two_closes_share_a_new_month(self) -> None:
        _, first, first_job = self._new_upload(b"A fictitious first lunar almanac.")
        _, second, second_job = self._new_upload(b"A fictitious second lunar almanac.")
        for doc_id in (first, second):
            self._pass_upload_deadline(doc_id)

        # Earlier cases can already have created this month's partition in the throwaway stack.
        self._upload_sql(
            "DO $reset$ BEGIN EXECUTE format('DROP TABLE IF EXISTS public.%I', "
            "'upload_deadline_hits_' || to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYYMM')); END; $reset$;",
            role=keptturns.SUPERUSER,
        )
        expired = self._expire_behind_lock(
            f"SELECT failure_reason FROM upload_expire('{first}');", second,
            role="gideon_upload", lock_type="advisory",
        )
        self.assertEqual(expired["failure_reason"], "deadline")
        for doc_id, job_id in ((first, first_job), (second, second_job)):
            row = self._upload_row(doc_id)
            self.assertEqual(row["failure_reason"], "deadline")
            self._assert_deadline_hit(job_id, "expire", 0, row["ingested_at"])

    def test_upload_finish_before_expiry_records_only_an_explicit_deadline(self) -> None:
        for reason in ("deadline", "interrupted", "undecodable"):
            with self.subTest(reason=reason):
                sha256, doc_id, job_id = self._new_upload(f"Fictitious lunar parser result: {reason}".encode())
                self.assertEqual(self._upload_sql(f"SELECT upload_start('{doc_id}', {job_id});"), "run")
                self.assertEqual(self._upload_sql(
                    f"SELECT upload_finish_failed('{doc_id}', {job_id}, '{reason}', '{sha256}');",
                ), "t")
                row = self._upload_row(doc_id)
                self.assertEqual(row["failure_reason"], reason)
                self.assertLess(datetime.fromisoformat(row["ingested_at"]), datetime.fromisoformat(row["deadline_at"]))
                if reason == "deadline":
                    self._assert_deadline_hit(job_id, "finish", 1, row["ingested_at"])
                else:
                    self.assertEqual(self._deadline_hits(job_id), [])

    def test_upload_expire_and_reopen_guard_each_attempt(self) -> None:
        sha256, doc_id, old_job = self._new_upload(b"A fictitious lunar archive catalogue.")
        standing = self._upload_row(doc_id)
        self.assertEqual(self._upload_state(doc_id, expire=True)["status"], "processing")
        self.assertEqual(self._upload_row(doc_id), standing)
        self._pass_upload_deadline(doc_id)
        expired = self._upload_state(doc_id, expire=True)
        self.assertEqual((expired["status"], expired["failure_reason"]), ("failed", "deadline"))
        closed = self._upload_row(doc_id)
        self.assertEqual(self._upload_state(doc_id, expire=True)["failure_reason"], "deadline")
        self.assertEqual(self._upload_row(doc_id), closed)

        original_hit = self._assert_deadline_hit(old_job, "expire", 0, closed["ingested_at"])
        reopened = self._upload_open(sha256)
        self.assertEqual(reopened["state"], "opened")
        self.assertEqual(self._deadline_hits(old_job), [original_hit])
        row = self._upload_row(doc_id)
        job_id = row["job_id"]
        self.assertNotEqual(job_id, old_job)
        self.assertGreater(datetime.fromisoformat(reopened["deadline_at"]),
                           datetime.fromisoformat(standing["deadline_at"]))
        self.assertEqual(row["deadline_at"], reopened["deadline_at"])
        self.assertEqual((row["attempts"], row["failure_reason"], row["ingested_at"]), (0, None, None))
        self.assertEqual(self._upload_sql(f"SELECT upload_start('{doc_id}', {old_job});"), "skip")
        stale = self._capture_psql(
            f"SELECT upload_finish_ready('{doc_id}', {old_job}, '{sha256}', '{sha256}', clock_timestamp());",
            role="gideon_worker",
        )
        self.assertNotEqual(stale.returncode, 0)
        self.assertIn("P0001", stale.stderr)
        self.assertEqual(self._upload_sql(
            f"SELECT upload_finish_failed('{doc_id}', {old_job}, 'interrupted', '{sha256}');",
        ), "f")
        self.assertEqual(self._upload_state(doc_id, expire=True)["status"], "processing")
        self.assertEqual(self._upload_row(doc_id), row)
        self.assertEqual(self._upload_sql(f"SELECT count(*) FROM procrastinate_jobs WHERE lock = '{doc_id}';"), "2")

        for expected in ("run", "run", "closed"):
            self.assertEqual(self._upload_sql(f"SELECT upload_start('{doc_id}', {job_id});"), expected)
        interrupted = self._upload_row(doc_id)
        self.assertEqual((interrupted["status"], interrupted["failure_reason"], interrupted["attempts"]),
                         ("failed", "interrupted", 2))
        self.assertEqual(self._deadline_hits(job_id), [])
        self.assertEqual(self._upload_open(sha256)["state"], "opened")
        last_job = self._upload_row(doc_id)["job_id"]
        self.assertNotIn(last_job, (old_job, job_id))
        self.assertEqual(self._upload_sql(f"SELECT upload_start('{doc_id}', {last_job});"), "run")
        self.assertEqual(self._upload_sql(
            f"SELECT upload_finish_failed('{doc_id}', {last_job}, 'undecodable', '{sha256}');",
        ), "t")
        failed = self._upload_row(doc_id)
        self.assertEqual(self._upload_open(sha256), {
            "doc_id": doc_id, "state": "failed", "failure_reason": "undecodable",
            "canonical_text_sha256": None, "deadline_at": None,
        })
        self.assertEqual(self._upload_sql(f"SELECT count(*) FROM procrastinate_jobs WHERE lock = '{doc_id}';"), "3")
        self.assertEqual(self._upload_row(doc_id), failed)

    def test_upload_late_finish_rolls_back_children_and_closes_only_its_row(self) -> None:
        sha256, doc_id, job_id = self._new_upload(b"A fictitious late manuscript.")
        self.assertEqual(self._upload_sql(f"SELECT upload_start('{doc_id}', {job_id});"), "run")
        self._reserve_upload(doc_id, job_id)
        self._pass_upload_deadline(doc_id)
        section_id = hashlib.sha256(b"fictional late section").hexdigest()
        late = self._capture_psql(
            "BEGIN;\n"
            "INSERT INTO sections (section_id, doc_id, pipeline, ordinal, section_type, typed_by, char_start, char_end) "
            f"VALUES ('{section_id}', '{doc_id}', '1.1.0', 0, 'unknown', 'none', 0, 1);\n"
            f"SELECT upload_finish_ready('{doc_id}', {job_id}, '{sha256}', '{sha256}', clock_timestamp());\n"
            "COMMIT;", role="gideon_worker",
        )
        self.assertNotEqual(late.returncode, 0)
        self.assertIn("P0001", late.stderr)
        self.assertEqual(self._upload_sql(f"SELECT count(*) FROM sections WHERE doc_id = '{doc_id}';"), "0")
        self.assertEqual(self._upload_state(doc_id)["status"], "processing")
        self.assertEqual(self._upload_sql(
            f"SELECT upload_finish_failed('{doc_id}', {job_id}, 'undecodable', '{sha256}');",
        ), "t")
        closed = self._upload_row(doc_id)
        self.assertEqual((closed["status"], closed["failure_reason"]), ("failed", "deadline"))
        self.assertEqual(self._upload_sql(
            f"SELECT upload_finish_failed('{doc_id}', {job_id}, 'interrupted', NULL);",
        ), "f")
        self.assertEqual(self._upload_row(doc_id), closed)

        self._assert_deadline_hit(job_id, "finish", 1, closed["ingested_at"])

        _, waiting_id, waiting_job = self._new_upload(b"A fictitious unread lunar ledger.")
        self._pass_upload_deadline(waiting_id)
        self.assertEqual(self._upload_sql(f"SELECT upload_start('{waiting_id}', {waiting_job});"), "closed")
        waiting = self._upload_row(waiting_id)
        self._assert_deadline_hit(waiting_job, "start", 0, waiting["ingested_at"])
        self.assertEqual((waiting["status"], waiting["failure_reason"], waiting["attempts"]),
                         ("failed", "deadline", 0))

    def test_upload_expire_waits_for_the_finishing_transaction(self) -> None:
        sha256, doc_id, job_id = self._new_upload(b"A fictitious race at the observatory.")
        self.assertEqual(self._upload_sql(f"SELECT upload_start('{doc_id}', {job_id});"), "run")
        self._reserve_upload(doc_id, job_id)
        # Keep the finish transaction open until Postgres itself sees a waiter
        # blocked by its row lock. A bounded wait also makes a missing lock fail.
        finish_sql = (
            "SET application_name = 'fictional-upload-finish';\n"
            "BEGIN;\n"
            f"SELECT upload_finish_ready('{doc_id}', {job_id}, '{sha256}', '{sha256}', clock_timestamp());\n"
            "DO $wait$ BEGIN "
            "FOR probe IN 1..300 LOOP "
            "IF EXISTS (SELECT 1 FROM pg_locks WHERE NOT granted "
            "AND pg_backend_pid() = ANY(pg_blocking_pids(pid))) THEN RETURN; END IF; "
            "PERFORM pg_sleep(0.1); END LOOP; "
            "RAISE EXCEPTION 'upload expire never waited for finish'; END; $wait$;\n"
            "COMMIT;"
        )
        with ThreadPoolExecutor(max_workers=1) as pool:
            finish = pool.submit(self._capture_psql, finish_sql, role="gideon_worker")
            bound = time.monotonic() + 20
            while True:
                active = self._upload_sql(
                    "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                    "WHERE application_name = 'fictional-upload-finish' AND state = 'active' "
                    "AND query LIKE 'DO $wait$%');", role=keptturns.SUPERUSER,
                )
                if active == "t":
                    break
                self.assertFalse(finish.done(), "The finish transaction stopped before holding its lock.")
                self.assertLess(time.monotonic(), bound, "The finish transaction never held its lock.")
                time.sleep(0.1)
            expired = json.loads(self._upload_sql(
                "SET statement_timeout = '35s';\n"
                f"SELECT row_to_json(r) FROM upload_expire('{doc_id}') AS r;",
                role="gideon_upload",
            ))
            result = finish.result()
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((expired["status"], expired["failure_reason"], expired["canonical_text_sha256"]),
                         ("ready", None, sha256))
        self.assertEqual(self._upload_row(doc_id)["status"], "ready")

    def test_binding_repair_functions_have_only_owner_and_worker_execute(self) -> None:
        for name in ("binding_reopen", "binding_ask"):
            signature = f"public.{name}(text,text)"
            with self.subTest(name=name):
                self.assertEqual(self._upload_sql(f"""
                    SELECT pg_get_userbyid(p.proowner), p.prosecdef,
                           has_function_privilege('{worker.WORKER_ROLE}', p.oid, 'EXECUTE'),
                           count(*) FILTER (WHERE a.grantee NOT IN (p.proowner, '{worker.WORKER_ROLE}'::regrole))
                    FROM pg_proc p CROSS JOIN LATERAL aclexplode(p.proacl) a
                    WHERE p.oid = '{signature}'::regprocedure
                    GROUP BY p.oid;
                """), "gideon|t|t|0")
                for role in ("gideon_upload", "gideon_ro_turn"):
                    denied = self._capture_psql(f"SELECT {name}('invented', repeat('a', 64));", role=role)
                    self.assertNotEqual(denied.returncode, 0)
                    self.assertIn("42501", denied.stderr)
                for args in ("NULL, repeat('a', 64)", "'bad tenant', repeat('a', 64)", "'invented', NULL", "'invented', 'bad'"):
                    invalid = self._capture_psql(f"SELECT {name}({args});", role=worker.WORKER_ROLE)
                    self.assertNotEqual(invalid.returncode, 0)
                    self.assertIn("P0001", invalid.stderr)

    def test_member_binding_grants_exclude_other_roles_and_keep_the_internal_step_private(self) -> None:
        for signature, allowed in (
            ("binding_members(text,text)", True),
            ("binding_close(text,text,text)", True),
            ("binding_open_members(text,text,text,boolean)", False),
        ):
            with self.subTest(signature=signature):
                # Include roles without LOGIN or CONNECT and privileges inherited through other roles.
                rows = self._upload_sql(f"""
                    SELECT pg_get_userbyid(p.proowner), p.prosecdef, r.rolname
                    FROM pg_proc AS p CROSS JOIN pg_roles AS r
                    WHERE p.oid = 'public.{signature}'::regprocedure
                      AND NOT r.rolsuper AND r.oid <> p.proowner
                      AND has_function_privilege(r.oid, p.oid, 'EXECUTE');
                """).splitlines()
                self.assertEqual(rows, [f"gideon|t|{worker.WORKER_ROLE}"] if allowed else [])
        pair = "'invented-private', repeat('a', 64)"
        for role, call in (
            (worker.WORKER_ROLE, f"binding_open_members({pair}, NULL, false)"),
            ("gideon_upload", f"binding_members({pair})"),
            ("gideon_upload", f"binding_close({pair}, 'learned')"),
        ):
            with self.subTest(role=role, call=call):
                denied = self._capture_psql(f"SELECT * FROM public.{call};", role=role)
                self.assertNotEqual(denied.returncode, 0)
                self.assertIn("42501", denied.stderr)

    def _binding_archive(self) -> tuple[str, str, str, str, str]:
        """A ready zip with two files, a nested zip holding a file, and a failed upload."""
        root = self._archive_upload()
        small = self._archive_upload()
        large = self._archive_upload()
        inner = self._archive_upload()
        leaf = self._archive_upload()
        failure = self._archive_upload()
        digest, failed, job = failure
        self.assertEqual(self._upload_sql(f"SELECT upload_finish_failed('{failed}', {job}, 'empty', '{digest}');"), "t")
        for position, (sha, doc, _) in enumerate((small, large, inner, failure)):
            self.assertEqual(self._put_member(root[1], root[2], position, digest=sha)["doc_id"], doc)
        self.assertEqual(self._put_member(inner[1], inner[2], 0, digest=leaf[0])["doc_id"], leaf[1])
        for (sha, doc, attempt), chunks in ((leaf, 1), (inner, 2), (small, 1), (large, 2), (root, 1)):
            self._reserve_upload(doc, attempt, chunks)
            self._upload_sql(f"SELECT upload_finish_ready('{doc}', {attempt}, '{sha}', '{sha}', clock_timestamp());")
        return root[1], small[1], large[1], inner[1], leaf[1]

    def _check_archive_open(
        self, tenant: str, root: str, members: set[str], *, learned: bool = False, prior: tuple[str, ...] = (),
        retry: set[str] | None = None,
    ) -> None:
        pending = worker.BINDING_STATES[0]
        mark = ", true" if learned else ""
        # A first binding inherits the upload reservation. Only another tenant's copy costs room.
        previous = "\n".join(f"SELECT binding_open('invented-prior', '{doc}', 'invented');" for doc in prior)
        reading = f"""
            SELECT doc_id, state, own, learned, added_by FROM kb_documents WHERE kb_id = '{tenant}' ORDER BY doc_id;
            SELECT lock, status, queue_name, task_name,
                   args = jsonb_build_object('kb_id', '{tenant}', 'doc_id', lock)
            FROM procrastinate_jobs WHERE args->>'kb_id' = '{tenant}' ORDER BY lock;
        """

        def expected(standing: set[str]) -> list[str]:
            docs = sorted(standing | {root})
            bindings = [
                f"{doc}|{pending}|{'t' if doc == root else 'f'}|{'t' if doc == root and learned else 'f'}|invented"
                for doc in docs
            ]
            jobs = [f"{doc}|todo|{worker.BINDING_QUEUE}|{worker.BIND_TASK}|t" for doc in docs]
            return [*bindings, *jobs]

        answers = [*([pending] * len(prior)), pending, *expected(members)]
        recovery = ""
        if retry:
            ask = f"SELECT opened, refused FROM binding_members('{tenant}', '{root}');"
            # A refused parent counts once. Once room returns, the whole skipped subtree opens.
            recovery = rf"""
                {ask}
                SELECT room_read(1000000, 0, 0, 0, 600) AS restored \gset
                {ask}
                {ask}
                {reading}
            """
            answers.extend(["0|1", f"{len(retry)}|0", "0|0", *expected(members | retry)])
        rows = self._upload_sql(f"""
            BEGIN;
            {previous}
            SELECT binding_open('{tenant}', '{root}', 'invented'{mark});
            {reading}
            {recovery}
            ROLLBACK;
        """).splitlines()
        self.assertEqual(rows, answers)

    def test_binding_open_binds_ready_members_at_both_levels_for_each_caller(self) -> None:
        root, small, large, inner, leaf = self._binding_archive()
        for tenant, learned in (("invented-frontend", True), ("invented-import", False), ("session:invented", False)):
            with self.subTest(tenant=tenant):
                self._check_archive_open(tenant, root, {small, large, inner, leaf}, learned=learned)

    def test_binding_open_skips_a_refused_member_and_descends_only_through_accepted_zips(self) -> None:
        root, small, large, inner, leaf = self._binding_archive()
        self.addCleanup(self._upload_sql, "SELECT room_read(1000000, 0, 0, 0, 600);")
        reserved = self._room_snapshot()["reserved_chunks"]
        self._room_read({}, self._release_count(), ceiling=reserved + 1, margin=0)
        self.assertEqual(self._room_snapshot()["room_left"], 1)
        # The two-chunk file is refused. The small file fits and the inner zip opens with its file.
        self._check_archive_open("invented-siblings", root, {small, inner, leaf}, prior=(large, small), retry={large})
        # The prior zip holds its file too. The file would fit again, but its parent cannot.
        self._check_archive_open("invented-subtree", root, {small, large}, prior=(inner,), retry={inner, leaf})

    def test_binding_members_waits_for_a_processing_zip_then_opens_its_ready_file_once(self) -> None:
        digest, root, attempt = self._archive_upload()
        sha, member, job = self._archive_upload()
        self._reserve_upload(member, job)
        self._upload_sql(f"SELECT upload_finish_ready('{member}', {job}, '{sha}', '{sha}', clock_timestamp());")
        self.assertEqual(self._put_member(root, attempt, 0, digest=sha)["doc_id"], member)
        tenant = self._binding_tenant()
        pair = f"'{tenant}', '{root}'"
        pending = worker.BINDING_STATES[0]
        self.assertEqual(self._upload_row(root)["status"], "processing")
        self.assertEqual(self._upload_sql(f"""
            SELECT binding_open({pair}, 'invented', true);
            SELECT * FROM binding_members({pair});
            SELECT doc_id, state FROM kb_documents WHERE kb_id = '{tenant}';
        """).splitlines(), [pending, "0|0", f"{root}|{pending}"])

        self._reserve_upload(root, attempt)
        self._upload_sql(f"SELECT upload_finish_ready('{root}', {attempt}, '{digest}', '{digest}', clock_timestamp());")
        self.assertEqual(self._upload_sql(f"""
            SELECT * FROM binding_members({pair});
            SELECT * FROM binding_members({pair});
            SELECT doc_id, state, own, learned FROM kb_documents WHERE kb_id = '{tenant}' ORDER BY own;
            SELECT lock FROM procrastinate_jobs WHERE args->>'kb_id' = '{tenant}'
                AND task_name = '{worker.BIND_TASK}' AND status = 'todo' ORDER BY lock;
        """).splitlines(), [
            "1|0", "0|0", f"{member}|{pending}|f|f", f"{root}|{pending}|t|t", *sorted((root, member)),
        ])

    def test_binding_members_neither_creates_an_absent_root_nor_revives_a_removing_one(self) -> None:
        root, small, large, inner, leaf = self._binding_archive()
        pending, _, removing = worker.BINDING_STATES
        tenant = "invented-absent"
        pair = f"'{tenant}', '{root}'"
        rows = self._upload_sql(f"""
            BEGIN;
            SELECT binding_open('{tenant}', '{small}', 'invented');
            SELECT * FROM binding_members({pair});
            SELECT doc_id FROM kb_documents WHERE kb_id = '{tenant}';
            SELECT binding_open({pair}, 'invented');
            SELECT binding_close({pair});
            SELECT * FROM binding_members({pair});
            SELECT doc_id, state FROM kb_documents WHERE kb_id = '{tenant}' ORDER BY doc_id;
            ROLLBACK;
        """).splitlines()
        self.assertEqual(rows, [
            pending, "0|0", small, pending, removing, "0|0",
            *(f"{doc}|{pending if doc == small else removing}" for doc in sorted((root, small, large, inner, leaf))),
        ])

    def _check_binding_release(
        self, tenant: str, steps: list[tuple[str, str]], released: set[str], standing: set[str],
        *, seed: str = "",
    ) -> None:
        # Only the owner seeds extra links. All the calls run under the worker's grants.
        calls = "\n".join(statement for statement, _ in steps)
        rows = self._upload_sql(f"""
            BEGIN;
            {seed}
            SET LOCAL ROLE {worker.WORKER_ROLE};
            {calls}
            SELECT doc_id, state FROM kb_documents WHERE kb_id = '{tenant}' ORDER BY doc_id;
            SELECT lock, status, queue_name, args = jsonb_build_object('kb_id', '{tenant}', 'doc_id', lock)
            FROM procrastinate_jobs WHERE args->>'kb_id' = '{tenant}' AND task_name = '{worker.UNBIND_TASK}'
            ORDER BY lock;
            ROLLBACK;
        """, role=keptturns.SUPERUSER).splitlines()
        pending, _, removing = worker.BINDING_STATES
        bindings = [f"{doc}|{removing if doc in released else pending}" for doc in sorted(released | standing)]
        jobs = [f"{doc}|todo|{worker.BINDING_QUEUE}|t" for doc in sorted(released)]
        self.assertEqual(rows, [*(answer for _, answer in steps), *bindings, *jobs])

    def test_close_preserves_a_direct_binding_and_a_file_shared_with_a_second_zip(self) -> None:
        root, small, large, inner, leaf = self._binding_archive()
        digest, second, job = self._archive_upload()
        self.assertEqual(self._put_member(second, job, 0, digest=self._upload_row(large)["sha256"])["doc_id"], large)
        self._reserve_upload(second, job)
        self._upload_sql(f"SELECT upload_finish_ready('{second}', {job}, '{digest}', '{digest}', clock_timestamp());")
        tenant = "invented-holders"
        pending, _, removing = worker.BINDING_STATES
        steps = [
            (f"SELECT binding_open('{tenant}', '{root}', 'invented');", pending),
            (f"SELECT binding_open('{tenant}', '{small}', 'invented', true);", pending),
            (f"SELECT binding_open('{tenant}', '{second}', 'invented');", pending),
            (f"SELECT binding_close('{tenant}', '{root}');", removing),
        ]
        self._check_binding_release(tenant, steps, {root, inner, leaf}, {small, large, second})
        steps.extend([
            (f"SELECT binding_close('{tenant}', '{second}');", removing),
            (f"SELECT binding_close('{tenant}', '{small}', 'learned');", removing),
        ])
        self._check_binding_release(tenant, steps, {root, small, large, inner, leaf, second}, set())

    def test_binding_close_drops_the_mark_and_own_hold_but_keeps_the_indexed_member(self) -> None:
        root, small, large, inner, leaf = self._binding_archive()
        pending, indexed, removing = worker.BINDING_STATES
        tenant = "invented-held"
        pair = f"'{tenant}', '{small}'"
        where = f"kb_id = '{tenant}' AND doc_id = '{small}'"
        rows = self._upload_sql(f"""
            BEGIN;
            SELECT binding_open('{tenant}', '{root}', 'invented');
            SELECT binding_open({pair}, 'invented', true);
            UPDATE kb_documents SET state = '{indexed}', indexed_at = now() WHERE {where};
            SELECT state, own, learned FROM kb_documents WHERE {where};
            SELECT binding_close({pair}, 'learned');
            SELECT state, own, learned, indexed_at = now() FROM kb_documents WHERE {where};
            SELECT task_name FROM procrastinate_jobs WHERE args->>'kb_id' = '{tenant}' AND lock = '{small}';
            SELECT binding_close('{tenant}', '{root}');
            SELECT doc_id, state FROM kb_documents WHERE kb_id = '{tenant}' ORDER BY doc_id;
            ROLLBACK;
        """).splitlines()
        self.assertEqual(rows, [
            pending, pending, f"{indexed}|t|t", "held", f"{indexed}|f|f|t", worker.BIND_TASK, removing,
            *(f"{doc}|{removing}" for doc in sorted((root, small, large, inner, leaf))),
        ])

    def _binding_tenant(self) -> str:
        # Committed bindings must leave before the archive cleanups delete their documents.
        tenant = f"invented-{uuid.uuid4().hex}"
        self.addCleanup(
            self._upload_sql,
            f"DELETE FROM kb_documents WHERE kb_id = '{tenant}'; DELETE FROM kb_registry WHERE kb_id = '{tenant}';",
            role=keptturns.SUPERUSER,
        )
        return tenant

    def test_binding_registry_hold_across_more_ready_descendants_than_one_archive_can_contain(self) -> None:
        # The root names two inner archives. Split the files across them so each
        # individual archive fits the reader's limit and the whole tree exceeds it.
        descendants = limits.MEMBER_COUNT + 1
        prefix = uuid.uuid4().hex
        root = prefix + "0" * len(prefix)
        owner = next(spec.owner for spec in stores.DATABASE_SPECS if spec.name == keptturns.KEEPER_DATABASE)
        self.addCleanup(
            self._upload_sql,
            f"DELETE FROM document_members WHERE starts_with(container, '{prefix}'); "
            f"DELETE FROM documents WHERE starts_with(doc_id, '{prefix}');",
            role=owner,
        )
        tenant = self._binding_tenant()
        self.addCleanup(
            self._upload_sql, f"DELETE FROM procrastinate_jobs WHERE args->>'kb_id' = '{tenant}';",
            role=keptturns.SUPERUSER,
        )
        self._upload_sql(f"""
            BEGIN;
            CREATE TEMP TABLE archive ON COMMIT DROP AS
                SELECT n, '{prefix}' || lpad(to_hex(n), {len(prefix)}, '0') AS doc_id
                FROM generate_series(0, {descendants}) AS series(n);
            INSERT INTO documents (
                doc_id, profile, status, attempts, begun_at, ingested_at, anchored_at, sha256, canonical_text_sha256, room_chunks
            )
            SELECT doc_id, 'matter', 'ready', 1, now(), now(), now(), doc_id, doc_id, 1 FROM archive;
            INSERT INTO document_members (container, position, member)
            SELECT parent.doc_id, CASE WHEN child.n <= 2 THEN child.n - 1 ELSE (child.n - 3) / 2 END, child.doc_id
            FROM archive AS child JOIN archive AS parent
                ON parent.n = CASE WHEN child.n <= 2 THEN 0 ELSE 1 + child.n % 2 END
            WHERE child.n > 0;
            UPDATE search_room SET reserved_chunks = reserved_chunks + (SELECT count(*) FROM archive) WHERE id = 1;
            COMMIT;
        """, role=owner)

        pending, _, removing = worker.BINDING_STATES
        pair = f"'{tenant}', '{root}'"
        for function, arguments, state in (
            ("binding_open", f"{pair}, 'invented'", pending),
            ("binding_close", pair, removing),
        ):
            # Keep connection setup, the state count and cleanup outside the reading.
            answer, seconds, count = self._upload_sql(rf"""
                BEGIN;
                SELECT statement_timestamp() AS started, {function}({arguments}) AS answer \gset
                COMMIT;
                SELECT extract(epoch FROM clock_timestamp() - :'started'::timestamptz) AS elapsed \gset
                SELECT :'answer', :'elapsed', count(DISTINCT b.doc_id)
                FROM kb_documents AS b JOIN document_members AS m ON m.member = b.doc_id
                WHERE b.kb_id = '{tenant}' AND b.state = '{state}' AND starts_with(m.container, '{prefix}');
            """).split("|")
            self.assertEqual(answer, state)
            self.assertEqual(int(count), descendants)
            print(f"{function} descendants={descendants} seconds={float(seconds):.6f}", flush=True)

    def test_one_open_and_close_reach_beyond_the_nesting_depth_of_one_upload(self) -> None:
        uploads = [self._archive_upload() for _ in range(limits.NESTING_DEPTH + 2)]
        prior = self._binding_tenant()
        pending, _, removing = worker.BINDING_STATES
        for level, (digest, doc, job) in enumerate(uploads):
            if level:
                sha, child, _ = uploads[level - 1]
                self.assertEqual(self._put_member(doc, job, 0, digest=sha)["doc_id"], child)
            self._reserve_upload(doc, job)
            self._upload_sql(f"SELECT upload_finish_ready('{doc}', {job}, '{digest}', '{digest}', clock_timestamp());")
            if level < len(uploads) - 1:
                self.assertEqual(self._upload_sql(f"SELECT binding_open('{prior}', '{doc}', 'invented');"), pending)
        root = uploads[-1][1]
        members = {doc for _, doc, _ in uploads[:-1]}
        tenant = "invented-deep"
        self._check_archive_open(tenant, root, members)
        self._check_binding_release(tenant, [
            (f"SELECT binding_open('{tenant}', '{root}', 'invented');", pending),
            (f"SELECT binding_close('{tenant}', '{root}');", removing),
        ], members | {root}, set())

    def test_outer_close_releases_a_direct_and_nested_file_in_both_document_orders(self) -> None:
        root, small, large, inner, leaf = self._binding_archive()
        pending, _, removing = worker.BINDING_STATES
        tenant = "invented-shared"
        # Both are direct links. Give each the role of the second zip in turn
        # so the file sorts before its other holder once and after it once.
        for container, member in ((small, large), (large, small)):
            with self.subTest(file_first=member < container):
                self._check_binding_release(tenant, [
                    (f"SELECT binding_open('{tenant}', '{root}', 'invented');", pending),
                    (f"SELECT binding_close('{tenant}', '{root}');", removing),
                ], {root, small, large, inner, leaf}, set(), seed=(
                    "INSERT INTO document_members (container, position, member) "
                    f"VALUES ('{container}', 0, '{member}');"
                ))

    def test_binding_close_checks_each_guard_against_the_current_binding(self) -> None:
        _, doc, _ = self._archive_upload()
        pending, _, removing = worker.BINDING_STATES
        pair = f"'invented-guards', '{doc}'"
        where = f"kb_id = 'invented-guards' AND doc_id = '{doc}'"
        rows = self._upload_sql(f"""
            BEGIN;
            SELECT binding_open({pair}, 'invented', true);
            SELECT binding_close({pair}, '{removing}');
            SELECT state, own, learned FROM kb_documents WHERE {where};
            SELECT binding_close({pair}, 'learned');
            SELECT state, own, learned FROM kb_documents WHERE {where};
            UPDATE procrastinate_jobs SET status = 'succeeded' WHERE lock = '{doc}';
            SELECT binding_close({pair}, '{removing}');
            SELECT count(*) FROM procrastinate_jobs
            WHERE lock = '{doc}' AND task_name = '{worker.UNBIND_TASK}' AND status = 'todo';
            SELECT binding_open({pair}, 'invented', false);
            SELECT binding_close({pair}, 'learned');
            SELECT state, own, learned FROM kb_documents WHERE {where};
            ROLLBACK;
        """).splitlines()
        self.assertEqual(rows, [
            pending, "changed", f"{pending}|t|t", removing, f"{removing}|f|f", removing, "1",
            pending, "changed", f"{pending}|t|f",
        ])

    def test_deleted_tenant_releases_all_bindings_in_member_first_and_zip_first_order(self) -> None:
        root, small, large, inner, leaf = self._binding_archive()
        pending, _, removing = worker.BINDING_STATES
        tenant = "invented-deleted"
        docs = [root, small, large, inner, leaf]
        for order in (docs, docs[::-1]):
            with self.subTest(root_first=order[0] == root):
                steps = [(f"SELECT binding_open('{tenant}', '{root}', 'invented');", pending)]
                for doc in order:
                    answer = "held" if doc != root and order[0] != root else removing
                    steps.append((f"SELECT binding_close('{tenant}', '{doc}');", answer))
                self._check_binding_release(tenant, steps, set(docs), set())

    def _binding_interleaving(self, lock: str, first: str, second: str) -> tuple[str, str]:
        # The first call takes the next lock only once the second session is
        # waiting on its first row. Reversing the order would now deadlock.
        name = f"invented-lock-{uuid.uuid4().hex}"
        script = f"""SET application_name = '{name}';
            SET statement_timeout = '35s';
            BEGIN;
            {lock}
            DO $wait$ BEGIN
                FOR probe IN 1..300 LOOP
                    IF EXISTS (SELECT 1 FROM pg_locks WHERE NOT granted
                               AND pg_backend_pid() = ANY(pg_blocking_pids(pid))) THEN RETURN; END IF;
                    PERFORM pg_sleep(0.1);
                END LOOP;
                RAISE EXCEPTION 'second binding session never blocked';
            END; $wait$;
            SET LOCAL ROLE {worker.WORKER_ROLE};
            {first}
            COMMIT;
        """
        with ThreadPoolExecutor(max_workers=1) as pool:
            holding = pool.submit(self._capture_psql, script)
            bound = time.monotonic() + 20
            while self._upload_sql(
                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                f"WHERE application_name = '{name}' AND state = 'active' AND query LIKE '%DO $wait$%');",
                role=keptturns.SUPERUSER,
            ) != "t":
                if holding.done():
                    early = holding.result()
                    self.fail(f"First transaction exited before the second ({early.returncode}): {early.stderr}")
                self.assertLess(time.monotonic(), bound, "The first transaction never held its lock.")
                time.sleep(0.1)
            waiting = self._capture_psql(
                f"SET statement_timeout = '35s';\nBEGIN;\n{second}\nCOMMIT;", role=worker.WORKER_ROLE,
            )
            committed = holding.result()
            self.assertEqual(committed.returncode, 0, committed.stderr)
            self.assertEqual(waiting.returncode, 0, waiting.stderr)
            return committed.stdout.strip(), waiting.stdout.strip()

    def test_guarded_close_waits_for_the_open_before_locking_the_binding(self) -> None:
        _, doc, _ = self._archive_upload()
        tenant = self._binding_tenant()
        pair = f"'{tenant}', '{doc}'"
        pending, _, removing = worker.BINDING_STATES
        self.assertEqual(self._upload_sql(f"""
            SELECT binding_open({pair}, 'invented', true);
            SELECT binding_close({pair});
        """).splitlines(), [pending, removing])
        opened, closed = self._binding_interleaving(
            f"SELECT kb_id FROM kb_registry WHERE kb_id = '{tenant}' FOR UPDATE;",
            f"SELECT binding_open({pair}, 'invented', true);",
            f"SELECT binding_close({pair}, '{removing}');",
        )
        self.assertEqual((opened.splitlines(), closed), ([tenant, pending], "changed"))
        self.assertEqual(self._upload_sql(
            f"SELECT state, own, learned FROM kb_documents WHERE kb_id = '{tenant}' AND doc_id = '{doc}';",
        ), f"{pending}|t|t")

    def test_a_new_root_waits_for_the_members_reservation_before_taking_room(self) -> None:
        root, small, large, inner, leaf = self._binding_archive()
        tenant = self._binding_tenant()
        row = self._upload_row(small)
        reserved = self._room_snapshot()["reserved_chunks"]
        # The open sees the committed ready file while the upload owns its
        # document row. Publish the new reservation and ready state together.
        answer, opened = self._binding_interleaving(
            "UPDATE documents SET status = 'processing', sha256 = NULL, canonical_text_sha256 = NULL, "
            f"ingested_at = NULL, anchored_at = NULL WHERE doc_id = '{small}';",
            f"SELECT upload_reserve('{small}', {row['job_id']}, {row['room_chunks'] + 1});\n"
            f"SELECT upload_finish_ready('{small}', {row['job_id']}, '{row['sha256']}', "
            f"'{row['canonical_text_sha256']}', clock_timestamp());",
            f"SELECT binding_open('{tenant}', '{root}', 'invented');",
        )
        pending = worker.BINDING_STATES[0]
        self.assertEqual((answer, opened), ("reserved", pending))
        self.assertEqual(self._room_snapshot()["reserved_chunks"], reserved + 1)
        self.assertEqual(self._upload_sql(
            f"SELECT doc_id, state FROM kb_documents WHERE kb_id = '{tenant}' ORDER BY doc_id;",
        ).splitlines(), [f"{doc}|{pending}" for doc in sorted((root, small, large, inner, leaf))])

    def test_binding_reopen_preserves_the_mark_and_room_and_defers_nothing(self) -> None:
        doc = hashlib.sha256(b"Fictitious binding to reopen").hexdigest()
        pair = f"'invented-reopen', '{doc}'"
        where = f"kb_id = 'invented-reopen' AND doc_id = '{doc}'"
        rows = self._upload_sql(rf"""
            BEGIN;
            INSERT INTO documents (doc_id, profile, status, attempts, begun_at)
            VALUES ('{doc}', 'matter', 'processing', 0, now());
            SELECT binding_reopen({pair});
            SELECT binding_open({pair}, 'invented', true);
            SELECT reserved_chunks AS before_reopen FROM search_room \gset
            UPDATE procrastinate_jobs SET status = 'doing' WHERE lock = '{doc}';
            SELECT binding_reopen({pair});
            UPDATE kb_documents SET state = 'indexed', indexed_at = now() WHERE {where};
            SELECT binding_reopen({pair});
            SELECT state, indexed_at IS NULL, learned FROM kb_documents WHERE {where};
            SELECT reserved_chunks = :before_reopen FROM search_room;
            SELECT count(*) FROM procrastinate_jobs WHERE lock = '{doc}' AND status = 'todo';
            SELECT binding_close({pair});
            UPDATE procrastinate_jobs SET status = 'succeeded' WHERE lock = '{doc}';
            SELECT binding_reopen({pair});
            SELECT state, learned FROM kb_documents WHERE {where};
            SELECT count(*) FROM procrastinate_jobs WHERE lock = '{doc}' AND status = 'todo';
            ROLLBACK;
        """).splitlines()
        pending, _, removing = worker.BINDING_STATES
        self.assertEqual(rows, [
            "absent", pending, pending, "reopened", f"{pending}|t|t", "t", "0",
            # The close drops the mark with the own hold; a reopen of the removing row writes neither.
            removing, removing, f"{removing}|f", "0",
        ])

    def test_binding_ask_uses_current_state_and_only_a_waiting_job_covers_it(self) -> None:
        space = "fictitious-room"
        name = matters.generation_name(space)
        pending, indexed, removing = worker.BINDING_STATES
        for state, task in ((pending, worker.BIND_TASK), (removing, worker.UNBIND_TASK)):
            with self.subTest(state=state):
                doc = hashlib.sha256(f"Fictitious ask {state}".encode()).hexdigest()
                pair = f"'invented-ask', '{doc}'"
                where = f"kb_id = 'invented-ask' AND doc_id = '{doc}'"
                request = f"SELECT binding_ask({pair});"
                change = f"SELECT binding_close({pair});" if state == removing else ""
                rows = self._upload_sql(f"""
                    BEGIN;
                    UPDATE index_generations SET state = 'building', promoted_at = NULL
                    WHERE collection = 'matters' AND state = 'live';
                    INSERT INTO index_generations (gen_id, collection, lockfiles, embedding_space, inputs_hash, state)
                    VALUES ('{name}', 'matters', ARRAY[]::text[], '{space}', '{matters.inputs_hash(space)}', 'building');
                    INSERT INTO documents (doc_id, profile, status, attempts, begun_at)
                    VALUES ('{doc}', 'matter', 'processing', 0, now());
                    {request}
                    SELECT binding_open({pair}, 'invented');
                    {change}
                    UPDATE procrastinate_jobs SET status = 'succeeded' WHERE lock = '{doc}';
                    {request}
                    SELECT count(*) FROM procrastinate_jobs WHERE lock = '{doc}' AND status = 'todo';
                    UPDATE index_generations SET state = 'live', promoted_at = now() WHERE gen_id = '{name}';
                    {request}
                    {request}
                    UPDATE procrastinate_jobs SET status = 'doing' WHERE lock = '{doc}' AND status = 'todo';
                    {request}
                    SELECT status, queue_name, task_name, priority, lock, queueing_lock IS NULL,
                           args = jsonb_build_object('kb_id', 'invented-ask', 'doc_id', '{doc}')
                    FROM procrastinate_jobs WHERE lock = '{doc}' AND status IN ('doing', 'todo') ORDER BY id;
                    SELECT state FROM kb_documents WHERE {where};
                    UPDATE procrastinate_jobs SET status = 'succeeded' WHERE lock = '{doc}';
                    SELECT binding_close({pair});
                    SELECT binding_open({pair}, 'invented', true);
                    UPDATE procrastinate_jobs SET status = 'succeeded' WHERE lock = '{doc}';
                    {request}
                    SELECT task_name FROM procrastinate_jobs WHERE lock = '{doc}' AND status = 'todo';
                    UPDATE procrastinate_jobs SET status = 'succeeded' WHERE lock = '{doc}';
                    UPDATE kb_documents SET state = 'indexed', indexed_at = now() WHERE {where};
                    {request}
                    SELECT state, learned FROM kb_documents WHERE {where};
                    SELECT count(*) FROM procrastinate_jobs WHERE lock = '{doc}' AND status = 'todo';
                    ROLLBACK;
                """).splitlines()
                job = f"{worker.BINDING_QUEUE}|{task}|{worker.BINDING_PRIORITY}|{doc}|t|t"
                self.assertEqual(rows, [
                    "absent", pending, *([removing] if state == removing else []), "not-live", "0",
                    "asked", "waiting", "asked", f"doing|{job}", f"todo|{job}", state,
                    removing, pending, "asked", worker.BIND_TASK, indexed, f"{indexed}|t", "0",
                ])

    def test_claims_follow_complete_reads_and_cascade_with_the_recorded_file(self) -> None:
        _, doc, _ = self._archive_upload()
        kb = "invented-redwood"
        file = str(uuid.uuid4())
        present = f"ARRAY['{kb}'], ARRAY['{file}']"
        absent = "ARRAY[]::text[], ARRAY[]::text[]"
        repeated = f"ARRAY['{kb}', '{kb}', '{kb}'], ARRAY['{file}', '{file}', '{uuid.uuid4()}']"

        def read(pairs: str, complete: bool = True) -> str:
            return f"""
                SET LOCAL ROLE {worker.WORKER_ROLE};
                SELECT * FROM public.matter_claims_record({pairs}, {complete});
                RESET ROLE;
                SELECT count(*), count(*) FILTER (WHERE missed) FROM kb_claims WHERE kb_id = '{kb}';
            """

        rows = self._upload_sql(f"""
            BEGIN;
            INSERT INTO owui_files (file_id, doc_id) VALUES ('{file}', '{doc}');
            {read(repeated)}
            {read(present)}
            {read(absent)}
            {read(absent)}
            {read(present)}
            {read(absent, False)}
            {read(absent)}
            {read(present)}
            {read(absent)}
            {read(absent, False)}
            {read(present, False)}
            DELETE FROM owui_files WHERE file_id = '{file}';
            SELECT count(*) FROM kb_claims WHERE kb_id = '{kb}';
            ROLLBACK;
        """, role=keptturns.SUPERUSER).splitlines()
        # Each snapshot returns kept, unrecorded, removed, then the stored and marked counts.
        self.assertEqual(rows[:-1], [
            "1|1|0", "1|0",  # One recorded pair twice and one unknown file.
            "1|0|0", "1|0",
            "0|0|0", "1|1",
            "0|0|1", "0|0",
            "1|0|0", "1|0",
            "0|0|0", "1|0",  # A partial absence leaves the mark clear.
            "0|0|0", "1|1",
            "1|0|0", "1|0",
            "0|0|0", "1|1",
            "0|0|0", "1|1",  # A partial absence also preserves an existing mark.
            "1|0|0", "1|0",
        ])
        self.assertEqual(rows[-1], "0")

    def test_claim_record_grants_and_snapshot_refusals(self) -> None:
        self._assert_matter_function_grant("matter_claims_record(text[],text[],boolean)", worker.WORKER_ROLE)
        for role in (worker.WORKER_ROLE, TURN_READER_ROLE):
            self._assert_matter_denied(role, "SELECT * FROM public.kb_claims;")
        kb = "ARRAY['invented-willow']"
        file = f"ARRAY['{uuid.uuid4()}']"
        for args in (
            f"NULL, {file}, true", f"{kb}, NULL, true", f"{kb}, {file}, NULL",
            f"{kb}, ARRAY[]::text[], true", f"ARRAY[]::text[], {file}, true",
            f"ARRAY[NULL], {file}, true", f"{kb}, ARRAY[NULL], true",
            f"ARRAY['invented willow'], {file}, true", f"ARRAY['session:invented'], {file}, true",
            f"{kb}, ARRAY['invented'], true", f"{kb}, ARRAY['ABCDEF01-2345-4678-9012-abcdef012345'], false",
            f"{kb}, ARRAY['abcdef01-2345-1678-9012-abcdef012345'], true",
            f"{kb}, ARRAY['abcdef01-2345-4678-7012-abcdef012345'], true",
        ):
            with self.subTest(args=args):
                refused = self._capture_psql(
                    f"BEGIN; SELECT * FROM matter_claims_record({args}); ROLLBACK;", role=worker.WORKER_ROLE,
                )
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn("P0001", refused.stderr)

    def _ready_count_rows(self, setup: str, query: str) -> list[dict[str, Any]]:
        """Stage the bindings as owner and read them as the turn reader before rolling them back."""
        output = self._upload_sql(f"""
            BEGIN;
            {setup}
            SET LOCAL ROLE {TURN_READER_ROLE};
            SELECT row_to_json(r) FROM ({query}) AS r;
            ROLLBACK;
        """, role=keptturns.SUPERUSER)
        return [json.loads(line) for line in output.splitlines()]

    def test_claims_count_once_and_only_an_indexed_binding_makes_a_document_whole(self) -> None:
        reading, waiting, shared, empty, damaged, withdrawn = (
            hashlib.sha256(f"Invented claim {uuid.uuid4()}".encode()).hexdigest() for _ in range(6)
        )
        a, b = "invented-ash", "invented-holly"
        setup = f"""
            INSERT INTO documents (
                doc_id, profile, status, failure_reason, attempts, begun_at, ingested_at, sha256, canonical_text_sha256
            )
            SELECT id, 'matter', status, reason, 1, now(), CASE WHEN status <> 'processing' THEN now() END,
                   CASE WHEN status = 'ready' THEN id END, CASE WHEN status = 'ready' THEN id END
            FROM (VALUES
                ('{reading}', 'processing', NULL), ('{waiting}', 'ready', NULL), ('{shared}', 'ready', NULL),
                ('{empty}', 'failed', 'empty'), ('{damaged}', 'failed', 'damaged'), ('{withdrawn}', 'withdrawn', NULL)
            ) AS fixtures(id, status, reason);
            INSERT INTO owui_files (file_id, doc_id, name) VALUES
                ('{uuid.uuid4()}', '{reading}', 'Invented Pine.txt'), ('{uuid.uuid4()}', '{waiting}', 'Invented Elm.zip'),
                ('{uuid.uuid4()}', '{shared}', 'Invented Oak.txt'), ('{uuid.uuid4()}', '{empty}', 'Invented Ash.txt'),
                ('{uuid.uuid4()}', '{damaged}', 'Invented Fir.txt'), ('{uuid.uuid4()}', '{withdrawn}', 'Invented Bay.txt');
            INSERT INTO kb_claims (kb_id, file_id) SELECT '{a}', file_id FROM owui_files
            WHERE doc_id IN ('{reading}', '{waiting}', '{shared}', '{empty}', '{damaged}', '{withdrawn}');
            INSERT INTO owui_files (file_id, doc_id, name) VALUES ('{uuid.uuid4()}', '{damaged}', 'Invented Yew.txt');
            INSERT INTO kb_registry (kb_id, profile, retention_class, created_by) VALUES
                ('{a}', 'matter', 'matter', 'invented'), ('{b}', 'matter', 'matter', 'invented');
            INSERT INTO kb_documents (kb_id, doc_id, added_by, state, indexed_at) VALUES
                ('{a}', '{shared}', 'invented', 'indexed', now()), ('{b}', '{waiting}', 'invented', 'indexed', now()),
                ('{b}', '{empty}', 'invented', 'pending', NULL);
        """
        ids = f"ARRAY['{a}', '{b}']"
        self.assertCountEqual(self._ready_count_rows(setup, f"SELECT * FROM matter_document_counts({ids})"), [
            {"kb_id": a, "ready": 1, "processing": 2, "failed": 3},
            {"kb_id": b, "ready": 1, "processing": 0, "failed": 1},
            {"kb_id": None, "ready": 2, "processing": 1, "failed": 3},
        ])
        self.assertCountEqual(self._ready_count_rows(setup, f"SELECT * FROM matter_failed_documents({ids}, 5)"), [
            {"kb_id": key, "doc_id": doc, "name": name, "container": False, "reasons": {reason: 1}}
            for key in (a, None) for doc, name, reason in (
                (empty, "Invented Ash.txt", "empty"), (damaged, None, "damaged"),
                (withdrawn, "Invented Bay.txt", "withdrawn"),
            )
        ] + [{"kb_id": b, "doc_id": empty, "name": None, "container": False, "reasons": {"empty": 1}}])
        self.assertCountEqual(self._ready_count_rows(setup, f"""
            SELECT * FROM matter_whole_documents(ARRAY['{a}', '{a}', '{b}'], ARRAY['{waiting}', '{shared}', '{waiting}'])
        """), [{"kb_id": a, "doc_id": shared}, {"kb_id": b, "doc_id": waiting}])

    def test_matter_counts_require_a_ready_document_and_an_indexed_binding_of_the_requested_pair(self) -> None:
        ready, pending, uploading, failed, withdrawn, removing, shared = (
            hashlib.sha256(f"Fictitious binding {name} {uuid.uuid4()}".encode()).hexdigest()
            for name in ("ready", "pending", "uploading", "failed", "withdrawn", "removing", "shared")
        )
        a, b = "invented-spruce", "invented-larch"
        chat = f"session:{uuid.uuid4().hex}"
        setup = f"""
            INSERT INTO documents (
                doc_id, profile, status, failure_reason, attempts, begun_at, ingested_at, sha256, canonical_text_sha256
            )
            SELECT id, 'matter', status, reason, 1, now(), CASE WHEN status <> 'processing' THEN now() END,
                   CASE WHEN status = 'ready' THEN id END, CASE WHEN status = 'ready' THEN id END
            FROM (VALUES
                ('{ready}', 'ready', NULL), ('{pending}', 'ready', NULL), ('{uploading}', 'processing', NULL),
                ('{failed}', 'failed', 'nesting'), ('{withdrawn}', 'withdrawn', NULL),
                ('{removing}', 'ready', NULL), ('{shared}', 'ready', NULL)
            ) AS fixtures(id, status, reason);
            INSERT INTO kb_registry (kb_id, profile, retention_class, created_by) VALUES
                ('{a}', 'matter', 'matter', 'invented'), ('{b}', 'matter', 'matter', 'invented'),
                ('{chat}', 'matter', 'session', 'invented');
            INSERT INTO kb_documents (kb_id, doc_id, added_by, state, indexed_at)
            SELECT kb, doc, 'invented', state, CASE WHEN state = 'indexed' THEN now() END
            FROM (VALUES
                ('{a}', '{ready}', 'indexed'), ('{a}', '{pending}', 'pending'), ('{a}', '{uploading}', 'pending'),
                ('{a}', '{failed}', 'pending'), ('{a}', '{withdrawn}', 'pending'), ('{a}', '{removing}', 'removing'),
                ('{a}', '{shared}', 'indexed'), ('{b}', '{shared}', 'indexed'), ('{b}', '{ready}', 'pending'),
                ('{chat}', '{removing}', 'indexed'), ('{chat}', '{failed}', 'pending')
            ) AS bindings(kb, doc, state);
        """
        ids = f"ARRAY['{b}', '{a}', '{chat}', '{a}', 'invented-vacant']"
        counts = self._ready_count_rows(setup, f"SELECT * FROM matter_document_counts({ids})")
        self.assertCountEqual(counts, [
            {"kb_id": a, "ready": 2, "processing": 2, "failed": 2},
            {"kb_id": b, "ready": 1, "processing": 1, "failed": 0},
            {"kb_id": "invented-vacant", "ready": 0, "processing": 0, "failed": 0},
            {"kb_id": None, "ready": 2, "processing": 2, "failed": 2},
        ])
        self.assertCountEqual(self._ready_count_rows(setup, f"SELECT * FROM matter_failed_documents({ids}, 2)"), [
            {"kb_id": key, "doc_id": doc, "name": None, "container": False, "reasons": {reason: 1}}
            for key in (a, None) for doc, reason in ((failed, "nesting"), (withdrawn, "withdrawn"))
        ])
        pairs = self._ready_count_rows(setup, f"""
            SELECT * FROM matter_whole_documents(
                ARRAY['{a}', '{a}', '{a}', '{b}', '{a}', '{a}', '{a}', '{a}', '{a}', '{chat}'],
                ARRAY['{ready}', '{shared}', '{ready}', '{ready}', '{pending}', '{uploading}',
                      '{failed}', '{withdrawn}', '{removing}', '{removing}']
            )
        """)
        self.assertCountEqual(pairs, [{"kb_id": a, "doc_id": doc} for doc in (ready, shared)])
        self.assertEqual(self._ready_count_rows(setup, f"""
            SELECT * FROM matter_whole_documents(ARRAY['{b}'], ARRAY['{shared}'])
        """), [{"kb_id": b, "doc_id": shared}])

    def test_a_failed_link_reopened_by_upload_stays_in_the_archive_count(self) -> None:
        digest, member, attempt = self._archive_upload()
        sha, archive, job = self._archive_upload()
        self.assertEqual(self._upload_sql(
            f"SELECT upload_finish_failed('{member}', {attempt}, 'interrupted', '{digest}');",
        ), "t")
        self._reserve_upload(archive, job)
        self._upload_sql(f"SELECT upload_finish_ready('{archive}', {job}, '{sha}', '{sha}', clock_timestamp());")
        setup = f"""
            INSERT INTO kb_registry (kb_id, profile, retention_class, created_by)
            VALUES ('invented-retry', 'matter', 'matter', 'invented');
            INSERT INTO kb_documents (kb_id, doc_id, added_by, state, indexed_at)
            VALUES ('invented-retry', '{archive}', 'invented', 'indexed', now());
            INSERT INTO document_members (container, position, member) VALUES ('{archive}', 0, '{member}');
        """
        query = "SELECT * FROM matter_document_counts(ARRAY['invented-retry'])"
        failures = "SELECT * FROM matter_failed_documents(ARRAY['invented-retry'], 1)"
        self.assertCountEqual(self._ready_count_rows(setup, query), [
            {"kb_id": key, "ready": 1, "processing": 0, "failed": 1} for key in ("invented-retry", None)
        ])
        self.assertCountEqual(self._ready_count_rows(setup, failures), [
            {"kb_id": key, "doc_id": archive, "name": None, "container": True, "reasons": {"interrupted": 1}}
            for key in ("invented-retry", None)
        ])
        self.assertEqual(self._upload_open(digest)["state"], "opened")
        self.assertCountEqual(self._ready_count_rows(setup, query), [
            {"kb_id": key, "ready": 1, "processing": 1, "failed": 0} for key in ("invented-retry", None)
        ])
        self.assertEqual(self._ready_count_rows(setup, failures), [])

    def test_matter_archives_group_links_once_and_apply_the_entry_limit_in_each_matter(self) -> None:
        first, second = "invented-birch", "invented-elm"
        file, child, low, high, last, extra = sorted(
            hashlib.sha256(f"Invented grove {uuid.uuid4()}".encode()).hexdigest() for _ in range(6)
        )
        setup = f"""
            INSERT INTO documents (
                doc_id, profile, status, failure_reason, attempts, begun_at, ingested_at, sha256, canonical_text_sha256
            )
            SELECT doc, 'matter', CASE WHEN failure IS NULL THEN 'ready' ELSE 'failed' END, failure,
                   1, now(), now(), CASE WHEN failure IS NULL THEN doc END, CASE WHEN failure IS NULL THEN doc END
            FROM (VALUES ('{file}', NULL), ('{child}', 'empty'), ('{low}', NULL), ('{high}', NULL),
                         ('{last}', NULL), ('{extra}', 'damaged')) AS uploads(doc, failure);
            INSERT INTO kb_registry (kb_id, profile, retention_class, created_by)
            VALUES ('{first}', 'matter', 'matter', 'invented'), ('{second}', 'matter', 'matter', 'invented');
            INSERT INTO kb_documents (kb_id, doc_id, added_by, state, indexed_at, learned, own)
            SELECT kb, doc, 'invented', state, CASE WHEN state = 'indexed' THEN now() END, true, true
            FROM (VALUES ('{first}', '{file}', 'indexed'), ('{first}', '{extra}', 'pending'),
                         ('{second}', '{low}', 'indexed'), ('{second}', '{high}', 'indexed'),
                         ('{second}', '{last}', 'indexed')) AS bindings(kb, doc, state);
            INSERT INTO owui_files (file_id, doc_id, name) VALUES
                ('{uuid.uuid4()}', '{low}', 'Invented Birch.zip'), ('{uuid.uuid4()}', '{high}', 'Invented Birch.zip'),
                ('{uuid.uuid4()}', '{last}', 'Invented Alder.zip'), ('{uuid.uuid4()}', '{extra}', 'Invented Elm.txt');
            INSERT INTO document_members (container, position, member, reason) VALUES
                ('{low}', 0, '{file}', NULL), ('{high}', 0, '{file}', NULL),
                ('{low}', 1, '{child}', NULL), ('{high}', 1, '{child}', NULL),
                ('{low}', 2, NULL, 'nesting'), ('{high}', 2, NULL, 'path'),
                ('{last}', 0, NULL, 'encrypted'), ('{last}', 1, NULL, 'encrypted');
        """
        ids = f"ARRAY['{first}', '{second}']"
        self.assertCountEqual(self._ready_count_rows(setup, f"SELECT * FROM matter_document_counts({ids})"), [
            {"kb_id": first, "ready": 1, "processing": 0, "failed": 1},
            {"kb_id": second, "ready": 3, "processing": 1, "failed": 5},
            {"kb_id": None, "ready": 4, "processing": 0, "failed": 6},
        ])
        self.assertEqual(self._ready_count_rows(setup, f"""
            SELECT * FROM matter_whole_documents(ARRAY['{first}', '{second}'], ARRAY['{file}', '{file}'])
        """), [{"kb_id": first, "doc_id": file}])

        def entries(limit: int) -> list[dict[str, Any]]:
            return self._ready_count_rows(setup, f"SELECT * FROM matter_failed_documents({ids}, {limit})")

        direct = {"doc_id": extra, "name": "Invented Elm.txt", "container": False, "reasons": {"damaged": 1}}
        leading = {"doc_id": last, "name": "Invented Alder.zip", "container": True, "reasons": {"encrypted": 2}}
        tied = {"doc_id": low, "name": "Invented Birch.zip", "container": True, "reasons": {"empty": 1, "archive-nesting": 1}}
        later = {"doc_id": high, "name": "Invented Birch.zip", "container": True, "reasons": {"path": 1}}
        full = entries(4)
        self.assertEqual([row for row in full if row["kb_id"] == first], [{"kb_id": first, **direct}])
        self.assertEqual([row for row in full if row["kb_id"] == second], [
            {"kb_id": second, **item} for item in (leading, tied, later)
        ])
        self.assertEqual([row for row in full if row["kb_id"] is None], [
            {"kb_id": None, **item} for item in (leading, tied, later, direct)
        ])
        tail = {"doc_id": None, "name": None, "container": None}
        capped = entries(1)
        self.assertEqual([row for row in capped if row["kb_id"] == first], [{"kb_id": first, **direct}])
        for key in (second, None):
            left = {"empty": 1, "archive-nesting": 1, "path": 1}
            if key is None:
                left["damaged"] = 1
            self.assertEqual([row for row in capped if row["kb_id"] == key], [
                {"kb_id": key, **leading}, {"kb_id": key, **tail, "reasons": left},
            ])

    def _assert_matter_function_grant(self, signature: str, role: str) -> None:
        grants = self._upload_sql(f"""
            SELECT pg_get_userbyid(p.proowner), p.prosecdef, r.rolname
            FROM pg_proc AS p CROSS JOIN pg_roles AS r
            WHERE p.oid = 'public.{signature}'::regprocedure
              AND NOT r.rolsuper AND r.oid <> p.proowner
              AND has_function_privilege(r.oid, p.oid, 'EXECUTE');
        """)
        self.assertEqual(grants, f"gideon|t|{role}")

    def test_matter_document_functions_refuse_invalid_shapes_and_grant_only_the_turn_reader(self) -> None:
        for signature in ("matter_document_counts(text[])", "matter_failed_documents(text[],integer)",
                          "matter_whole_documents(text[],text[])"):
            with self.subTest(signature=signature):
                self._assert_matter_function_grant(signature, TURN_READER_ROLE)
        for call in (
            "matter_document_counts(NULL)",
            "matter_failed_documents(ARRAY['invented-oak'], 0)",
            "matter_failed_documents(ARRAY['invented-oak'], -1)",
            "matter_whole_documents(ARRAY['invented-oak'], ARRAY[]::text[])",
            "matter_whole_documents(ARRAY[]::text[], ARRAY[repeat('a', 64)])",
        ):
            with self.subTest(call=call):
                refused = self._capture_psql(f"SELECT * FROM {call};", role=TURN_READER_ROLE)
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn("P0001", refused.stderr)

    def test_only_a_learned_matter_reads_the_agreed_name_of_a_shared_document(self) -> None:
        """A manual binding to the same bytes confers no file name, and an unbound base reads no row."""
        digest = hashlib.sha256(b"Fictitious two-matter upload").hexdigest()
        file_id = str(uuid.uuid4())
        doc_id = self._upload_sql(
            f"SELECT doc_id FROM upload_open_file('{digest}', 600, '{file_id}', 'Invented exhibit.txt');",
            role="gideon_upload",
        )
        self.assertEqual(doc_id, hashlib.sha256(b"matter\n" + digest.encode("ascii")).hexdigest())
        self.assertEqual(self._upload_sql(
            f"SELECT binding_open('fixture-manual', '{doc_id}', 'invented');"
            f"SELECT binding_open('fixture-upload', '{doc_id}', 'invented', true);",
        ).splitlines(), [worker.BINDING_STATES[0]] * 2)
        manual = f"SELECT * FROM matter_document_names(ARRAY['fixture-manual'], ARRAY['{doc_id}']);"
        learned = f"SELECT * FROM matter_document_names(ARRAY['fixture-upload'], ARRAY['{doc_id}']);"
        unbound = f"SELECT * FROM matter_document_names(ARRAY['fixture-unbound'], ARRAY['{doc_id}']);"
        self.assertEqual(self._upload_sql(manual, role="gideon_ro_turn"), f"{doc_id}|")
        self.assertEqual(self._upload_sql(unbound, role="gideon_ro_turn"), "")
        self.assertEqual(self._upload_sql(learned, role="gideon_ro_turn"), f"{doc_id}|Invented exhibit.txt")
        # A retry cannot rename the file, and disagreement with a second file hides the name.
        for other_id in (file_id, str(uuid.uuid4())):
            self.assertEqual(self._upload_sql(
                f"SELECT doc_id FROM upload_open_file('{digest}', 600, '{other_id}', 'Another exhibit.txt');",
                role="gideon_upload",
            ), doc_id)
            expected = f"{doc_id}|Invented exhibit.txt" if other_id == file_id else f"{doc_id}|"
            self.assertEqual(self._upload_sql(learned, role="gideon_ro_turn"), expected)

    def test_file_properties_follow_the_ready_job_and_each_live_matter_binding(self) -> None:
        digest, doc, job = self._new_upload(b"Fictitious shared properties exhibit.")
        write = f"SELECT upload_file_properties('{doc}', {job}, '2024-02-29', 'Aster Quill');"
        opinion = hashlib.sha256(f"Fictitious opinion {uuid.uuid4()}".encode()).hexdigest()
        case = f"""
            BEGIN;
            INSERT INTO source_snapshots (source, snapshot_date, base_url, sidecar_sha256, fetched_at, verified_at)
            VALUES ('{opinion}', current_date, 'https://invented.invalid/', '{opinion}', now(), now());
            INSERT INTO documents (doc_id, profile, source, source_snapshot, status, attempts, begun_at,
                                   ingested_at, anchored_at, sha256, canonical_text_sha256)
            VALUES ('{opinion}', 'caselaw', '{opinion}', current_date, 'ready', 1, now(),
                    now(), now(), '{opinion}', '{opinion}');
            SELECT upload_file_properties('{opinion}', {job}, NULL, 'Invented');
            ROLLBACK;
        """
        for statement in (write, case):
            refused = self._capture_psql(statement, role=worker.WORKER_ROLE)
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("P0001", refused.stderr)

        self.assertEqual(self._upload_sql(f"SELECT upload_start('{doc}', {job});"), "run")
        self._reserve_upload(doc, job)
        self._upload_sql(
            f"BEGIN; SELECT upload_finish_ready('{doc}', {job}, '{digest}', '{digest}', clock_timestamp()); "
            f"SELECT upload_file_properties('{doc}', {job}, NULL, 'Initial Quill'); COMMIT;"
        )
        self._upload_sql(write)
        wrong_job = self._capture_psql(
            f"SELECT upload_file_properties('{doc}', {job + 1}, NULL, 'Other Quill');", role=worker.WORKER_ROLE,
        )
        self.assertNotEqual(wrong_job.returncode, 0)
        self.assertIn("P0001", wrong_job.stderr)
        manual, learned = "fixture-properties-manual", "fixture-properties-learned"
        self.assertEqual(self._upload_sql(
            f"SELECT binding_open('{manual}', '{doc}', 'invented');"
            f"SELECT binding_open('{learned}', '{doc}', 'invented', true);"
        ).splitlines(), [worker.BINDING_STATES[0]] * 2)

        def read(*bases: str) -> str:
            return self._upload_sql(
                f"SELECT * FROM matter_document_properties(ARRAY{list(bases)}, ARRAY['{doc}']);",
                role="gideon_ro_turn",
            )

        expected = f"{doc}|2024-02-29|Aster Quill"
        self.assertEqual(read(manual), expected)
        self.assertEqual(read(manual, learned), expected)
        self.assertEqual(read("fixture-properties-unbound"), "")
        self.assertEqual(self._upload_sql(f"SELECT binding_close('{manual}', '{doc}');"), worker.BINDING_STATES[2])
        self.assertEqual(read(manual), "")
        self.assertEqual(read(learned), expected)

        for role in ("gideon_ro_turn", "gideon_ro_metrics", "gideon_ro_session", worker.WORKER_ROLE):
            with self.subTest(role=role):
                denied = self._capture_psql("SELECT * FROM public.document_properties;", role=role)
                self.assertNotEqual(denied.returncode, 0)
                self.assertIn("42501", denied.stderr)
        for signature, caller in (
            ("upload_file_properties(text,bigint,date,text)", worker.WORKER_ROLE),
            ("matter_document_properties(text[],text[])", "gideon_ro_turn"),
        ):
            with self.subTest(signature=signature):
                rows = self._upload_sql(f"""
                    SELECT pg_get_userbyid(p.proowner), p.prosecdef, r.rolname
                    FROM pg_proc AS p CROSS JOIN pg_roles AS r
                    WHERE p.oid = 'public.{signature}'::regprocedure
                      AND NOT r.rolsuper AND r.oid <> p.proowner
                      AND has_function_privilege(r.oid, p.oid, 'EXECUTE');
                """).splitlines()
                self.assertEqual(rows, [f"gideon|t|{caller}"])

    def test_asserted_case_citations_follow_the_granted_matter_and_overlap_both_passages(self) -> None:
        read, unread, listing = (self._archive_upload() for _ in range(3))
        matter, other = self._binding_tenant(), self._binding_tenant()
        pending, _, removing = worker.BINDING_STATES
        pipeline = "99.88.77"
        documents = ", ".join(f"'{doc}'" for _, doc, _ in (read, unread, listing))
        self.addCleanup(
            self._upload_sql,
            f"DELETE FROM chunks WHERE doc_id IN ({documents}); DELETE FROM sections WHERE doc_id IN ({documents});",
            role=keptturns.SUPERUSER,
        )
        chunks: list[str] = []
        for (digest, doc_id, job), bounds in (
            (read, (0, 16, 24, 44)), (unread, (0, 44)), (listing, (0, 44)),
        ):
            self._reserve_upload(doc_id, job, len(bounds) - 1)
            section = hashlib.sha256(f"Invented section {doc_id}".encode()).hexdigest()
            self._upload_sql(f"""
                BEGIN;
                SELECT upload_finish_ready('{doc_id}', {job}, '{digest}', '{digest}', clock_timestamp());
                INSERT INTO sections (section_id, doc_id, pipeline, ordinal, section_type, typed_by, char_start, char_end)
                VALUES ('{section}', '{doc_id}', '{pipeline}', 0, 'unknown', 'none', 0, {bounds[-1]});
                COMMIT;
            """)
            for ordinal, (start, end) in enumerate(zip(bounds[:-1], bounds[1:], strict=True)):
                chunk = hashlib.sha256(f"Invented chunk {doc_id} {ordinal}".encode()).hexdigest()
                chunks.append(chunk)
                self._upload_sql(f"""
                    INSERT INTO chunks (chunk_id, doc_id, pipeline, ordinal, section_id, section_type,
                                        char_start, char_end, content_hash, token_count)
                    VALUES ('{chunk}', '{doc_id}', '{pipeline}', {ordinal}, '{section}', 'unknown',
                            {start}, {end}, '{digest}', 1);
                """)
            self.assertEqual(self._upload_sql(
                f"SELECT binding_open('{matter}', '{doc_id}', 'invented');",
            ), pending)

        doc = read[1]
        self._upload_sql(f"""
            UPDATE documents SET citations_parsed_at = now() WHERE doc_id = '{doc}';
            UPDATE documents SET manifest_sha256 = '{listing[0]}' WHERE doc_id = '{listing[1]}';
            INSERT INTO document_citations (doc_id, pipeline, ordinal, char_start, char_end,
                                            cite_type, cite_form, reporter_cite, pattern_id) VALUES
                ('{doc}', '{pipeline}', 0, 0, 3, 'unknown', 'id', NULL, 'invented-id'),
                ('{doc}', '{pipeline}', 1, 8, 22, 'case_cite', 'full', '1 Example 2', 'invented-case'),
                ('{doc}', '{pipeline}', 2, 24, 35, 'statute', 'full', NULL, 'invented-statute'),
                ('{doc}', '{pipeline}', 3, 37, 40, 'statute', 'id', NULL, 'invented-id');
        """, role=keptturns.SUPERUSER)
        first, second, statutes, old, container = chunks

        def passages(base: str, *asked: str) -> list[str]:
            ids = ", ".join(f"'{chunk}'" for chunk in asked)
            return self._upload_sql(
                f"SELECT * FROM matter_asserted_citations(ARRAY['{base}'], ARRAY[{ids}]) ORDER BY chunk_id, ordinal;",
                role="gideon_ro_turn",
            ).splitlines()

        expected = sorted([
            f"{first}|read|0|0|3|id|", f"{first}|read|1|8|22|full|1 Example 2",
            f"{second}|read|1|8|22|full|1 Example 2", f"{statutes}|read|||||",
            f"{old}|unread|||||", f"{container}|listing|||||",
        ])
        self.assertEqual(passages(matter, *chunks), expected)
        # The second base grants the older document alone, even when asked for both.
        self.assertEqual(self._upload_sql(
            f"SELECT binding_open('{other}', '{unread[1]}', 'invented');",
        ), pending)
        self.assertEqual(passages(other, first, old), [f"{old}|unread|||||"])
        self.assertEqual(self._upload_sql(
            f"SELECT binding_open('{other}', '{doc}', 'invented'); "
            f"SELECT binding_close('{matter}', '{doc}');",
        ).splitlines(), [pending, removing])
        # The other matter still binds the same document after the first starts removal.
        self.assertEqual(passages(matter, first), [])
        self.assertEqual(passages(other, first), [row for row in expected if row.startswith(first)])
        denied = self._capture_psql(f"SELECT * FROM document_citations WHERE doc_id = '{doc}';", role="gideon_ro_turn")
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("42501", denied.stderr)

    def test_corpus_counts_matter_documents_and_pages_read_without_layout(self) -> None:
        """The metrics reader counts affected pages and counts each affected file once."""

        board = json.loads((ROOT / "compose/grafana/dashboards/corpus.json").read_text(encoding="utf-8"))
        [panel] = [
            panel for panel in board["panels"] if panel["title"] == "Matter documents, and pages read without layout"
        ]
        [target] = panel["targets"]
        sql = target["rawSql"]
        before = self._upload_sql(sql, role="gideon_ro_metrics")

        # The stack is shared across cases. Give each upload fresh invented contents.
        manuscript = f"Fictional lighthouse register {uuid.uuid4()}"
        for number, layouts in enumerate((
            ("read", "empty", "model", "timeout", "mismatch", "file", None),
            ("read", "empty"),
            ("file", "file"),
            (),
        )):
            digest, doc_id, job_id = self._new_upload(f"{manuscript} volume {number}".encode())
            self.assertEqual(self._upload_sql(f"SELECT upload_start('{doc_id}', {job_id});"), "run")
            self._reserve_upload(doc_id, job_id)
            finish = [
                "BEGIN;",
                f"SELECT upload_finish_ready('{doc_id}', {job_id}, '{digest}', '{digest}', clock_timestamp());",
            ]
            for page, layout in enumerate(layouts, start=1):
                attrs = {"scheme": "file", "class": "blank" if layout == "empty" else "typed"}
                if layout is not None:
                    attrs["layout"] = layout
                anchor_id = hashlib.sha256(f"{doc_id} page {page}".encode()).hexdigest()
                finish.append(
                    "INSERT INTO anchors (anchor_id, doc_id, pipeline, kind, label, char_start, char_end, attrs) "
                    f"VALUES ('{anchor_id}', '{doc_id}', '1.1.0', 'pdf_page', '{page}', "
                    f"{page - 1}, {page}, '{json.dumps(attrs)}');"
                )
            finish.append("COMMIT;")
            self._upload_sql("\n".join(finish))

        self._new_upload(f"{manuscript} in progress".encode())
        digest, doc_id, job_id = self._new_upload(f"{manuscript} damaged".encode())
        self.assertEqual(self._upload_sql(f"SELECT upload_start('{doc_id}', {job_id});"), "run")
        self.assertEqual(self._upload_sql(
            f"SELECT upload_finish_failed('{doc_id}', {job_id}, 'damaged', '{digest}');",
        ), "t")

        after = self._upload_sql(sql, role="gideon_ro_metrics")
        differences = tuple(
            int(end) - int(start) for start, end in zip(before.split("|"), after.split("|"), strict=True)
        )
        # Ready, processing, failed, model, timeout, mismatch, file, files with one.
        self.assertEqual(differences, (4, 1, 1, 1, 1, 1, 3, 2))
        print(*differences)

    def test_upload_roles_cannot_cross_their_grants_or_defer_another_task(self) -> None:
        sha256, doc_id, job_id = self._new_upload(b"A fictitious permissions manuscript.")
        hook_only = (
            f"SELECT * FROM upload_open('{sha256}', 600);",
            f"SELECT * FROM upload_open_file('{sha256}', 600, '{uuid.uuid4()}');",
            f"SELECT * FROM upload_open_file('{sha256}', 600, '{uuid.uuid4()}', NULL);",
            f"SELECT * FROM upload_state('{doc_id}');",
        )
        worker_only = (
            f"SELECT upload_start('{doc_id}', {job_id});",
            f"SELECT upload_finish_ready('{doc_id}', {job_id}, '{sha256}', '{sha256}', clock_timestamp());",
            f"SELECT upload_finish_failed('{doc_id}', {job_id}, 'interrupted', NULL);",
        )
        shared = (f"SELECT * FROM upload_expire('{doc_id}');",)
        hit_refusals = (
            "SELECT * FROM upload_deadline_hits;",
            f"SELECT upload_deadline_hit({job_id}::bigint, 'expire', 0, clock_timestamp());",
        )
        upload_refusals = (
            "SELECT count(*) FROM documents;",
            "SELECT count(*) FROM owui_files;",
            "SELECT procrastinate_defer_jobs_v1(ARRAY["
            "ROW('fictional-queue', 'fictional.task', 0, NULL, NULL, '{}'::jsonb, NULL)"
            "]::procrastinate_job_to_defer_v1[]);",
        )
        names = f"SELECT * FROM matter_document_names(ARRAY['fixture-matter'], ARRAY['{doc_id}']);"
        read_name = "SELECT name FROM owui_files WHERE false;"
        for role, statements in (
            ("gideon_upload", (*worker_only, *upload_refusals, *hit_refusals, names, read_name)),
            ("gideon_worker", (*hook_only, *hit_refusals, names, read_name, "DELETE FROM owui_files WHERE false;")),
            ("gideon_audit", (*hook_only, *worker_only, *shared, names, read_name)),
            ("gideon_eval", (*hook_only, names, read_name)),
            ("gideon_keeper", (*hook_only, names, read_name)),
            ("gideon_retention", (*hook_only, names, read_name)),
            ("gideon_ro_turn", (*hook_only, read_name)),
            ("gideon_ro_metrics", (*hook_only, names, read_name)),
            ("gideon_ro_session", (*hook_only, names, read_name)),
            ("gideon_ro_sibling", (*hook_only, names, read_name)),
        ):
            for statement in statements:
                with self.subTest(role=role, statement=statement):
                    refused = self._capture_psql(statement, role=role)
                    self.assertNotEqual(refused.returncode, 0)
                    self.assertIn("42501", refused.stderr)
        self.assertEqual(self._upload_sql(
            "SELECT file_id, doc_id, seen_at FROM owui_files WHERE false;", role="gideon_worker",
        ), "")
        # Expire is part of both callers' reach.
        self.assertEqual(self._upload_sql(
            f"SELECT status FROM upload_expire('{doc_id}');", role="gideon_worker",
        ), "processing")
        self.assertEqual(self._upload_row(doc_id)["attempts"], 0)

    def _import_sql(self, statement: str, payload: object, *, refused: str | None = None) -> str:
        result = self._capture_psql(keptturns.bind_script(statement, payload), role=matterimport.IMPORT_ROLE)
        if refused is not None:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(refused, result.stderr)
        else:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def _begin_import(self, name: str, *, matter: str = "fixture-matter") -> str:
        import_id = str(uuid.uuid4())
        self.assertEqual(
            self._import_sql(matterimport._BEGIN, [import_id, matter, name]),
            f"begun|{import_id}\n",
        )
        return import_id

    def _import_file(self, relative: bytes, digest: str) -> dict[str, object]:
        return {
            "path_key": hashlib.sha256(relative).hexdigest(), "path": "Invented clerk's exhibit.txt",
            "size": 17, "mtime_ns": 123456789, "sha256": digest, "reason": None,
        }

    def test_import_begin_and_find_keep_one_name_with_its_first_matter(self) -> None:
        name = "2099-01-12-01"
        matter = "fixture-matter"
        other = "other-fixture-matter"
        self.assertEqual(self._import_sql(matterimport._FIND, [matter, name]), "unknown|\n")
        import_id = self._begin_import(name)
        for kb_id, answer in ((matter, f"standing|{import_id}\n"), (other, f"other-matter|{matter}\n")):
            with self.subTest(kb_id=kb_id):
                self.assertEqual(self._import_sql(matterimport._FIND, [kb_id, name]), answer)
                self.assertEqual(self._import_sql(matterimport._BEGIN, [str(uuid.uuid4()), kb_id, name]), answer)

        # An existing name must never turn invalid arguments into a lookup.
        for invalid in ([None, name], ["session:fixture", name], [matter, None], [matter, "invented-folder"]):
            with self.subTest(arguments=invalid):
                self._import_sql(matterimport._FIND, invalid, refused="P0001")
                self._import_sql(matterimport._BEGIN, [str(uuid.uuid4()), *invalid], refused="P0001")
        self._import_sql(matterimport._BEGIN, [None, matter, name], refused="P0001")
        self._import_sql(matterimport._BEGIN, ["invalid-uuid", matter, name], refused="22P02")
        self.assertEqual(self._import_sql(matterimport._FIND, [matter, name]), f"standing|{import_id}\n")

    def test_import_put_rejects_the_whole_batch_then_keeps_two_keys_for_one_displayed_path(self) -> None:
        import_id = self._begin_import("2099-01-12-02")
        data = f"Invented import exhibit {uuid.uuid4()}".encode()
        digest = hashlib.sha256(data).hexdigest()
        first = self._import_file(b"invented-one", digest)
        second = {**self._import_file(b"invented-two", digest), "size": 0, "mtime_ns": -1, "sha256": None, "reason": "empty"}
        self._import_sql(matterimport._PUT, [import_id, [first, {**second, "sha256": digest}]], refused="P0001")
        self.assertEqual(self._import_sql(matterimport._KNOWN, [import_id]), "")

        self.assertEqual(self._import_sql(matterimport._PUT, [import_id, [first, second]]), "2|0\n")
        self.assertCountEqual(self._import_sql(matterimport._KNOWN, [import_id]).splitlines(), [
            f"{row['path_key']}|{row['size']}|{row['mtime_ns']}" for row in (first, second)
        ])
        rows = self._upload_sql(keptturns.bind_script(
            "SELECT position, path, doc_id, reason FROM public.matter_import_files "
            "WHERE import_id = ($1::jsonb->>0)::uuid ORDER BY position", [import_id],
        ), role=keptturns.SUPERUSER)
        # Compare with upload_open only after the import has computed its id without a document row.
        _, doc_id, _ = self._new_upload(data)
        self.addCleanup(self._remove_archive_document, doc_id)
        self.assertEqual(rows.splitlines(), [f"1|{first['path']}|{doc_id}|", f"2|{first['path']}||empty"])

    def test_import_seal_stands_through_a_replay_and_clears_on_an_extension(self) -> None:
        import_id = self._begin_import("2099-01-12-03")

        def seal() -> str:
            return self._upload_sql(keptturns.bind_script(
                "SELECT walked_at FROM public.matter_imports WHERE import_id = ($1::jsonb->>0)::uuid", [import_id],
            ), role=keptturns.SUPERUSER)

        digest = hashlib.sha256(b"Invented exhibit.").hexdigest()
        first = self._import_file(b"invented-first", digest)
        second = self._import_file(b"invented-second", digest)
        self.assertEqual(seal(), "")
        self.assertEqual(self._import_sql(matterimport._PUT, [import_id, [first]]), "1|0\n")
        self.assertEqual(self._import_sql(matterimport._SEAL, [import_id]), "\n")
        sealed = seal()
        self.assertTrue(sealed)
        self.assertEqual(self._import_sql(matterimport._PUT, [import_id, [first]]), "0|1\n")
        self.assertEqual(seal(), sealed)
        self.assertEqual(self._import_sql(matterimport._PUT, [import_id, [first, second]]), "1|1\n")
        self.assertEqual(seal(), "")

    def test_import_list_and_counts_derive_each_outcome_for_the_imports_matter(self) -> None:
        name = "2099-01-12-04"
        matter = f"invented-{uuid.uuid4().hex}"
        import_id = self._begin_import(name, matter=matter)
        self.addCleanup(self._upload_sql, f"""
            DELETE FROM kb_documents WHERE kb_id = '{matter}';
            DELETE FROM kb_registry WHERE kb_id = '{matter}';
            DELETE FROM documents USING matter_import_files AS f
            WHERE f.import_id = '{import_id}' AND documents.doc_id = f.doc_id;
        """, role=keptturns.SUPERUSER)
        paths = ("empty", "failed", "withdrawn", "absent", "processing", "unbound", "pending", "removing", "indexed")
        batch = []
        for path in reversed(paths):
            digest = hashlib.sha256(f"Invented {path} exhibit {uuid.uuid4()}".encode()).hexdigest()
            row = self._import_file(path.encode(), digest)
            row["path"] = path
            if path == "empty":
                row.update(size=0, sha256=None, reason="empty")
            batch.append(row)
        self.assertEqual(self._import_sql(matterimport._PUT, [import_id, batch]), f"{len(batch)}|0\n")
        self.assertEqual(self._import_sql(matterimport._SEAL, [import_id]), "\n")

        # Change the documents after the seal so both reads have to derive the current state.
        self._upload_sql(f"""
            BEGIN;
            INSERT INTO documents (
                doc_id, profile, status, failure_reason, attempts, begun_at, ingested_at, sha256, canonical_text_sha256
            )
            SELECT doc_id, 'matter', status, failure, 1, now(),
                   CASE WHEN status <> 'processing' THEN now() END,
                   CASE WHEN status = 'ready' THEN sha256 END,
                   CASE WHEN status = 'ready' THEN sha256 END
            FROM matter_import_files JOIN (VALUES
                ('failed', 'failed', 'deadline'), ('withdrawn', 'withdrawn', NULL),
                ('processing', 'processing', NULL), ('unbound', 'ready', NULL),
                ('pending', 'ready', NULL), ('removing', 'ready', NULL), ('indexed', 'ready', NULL)
            ) AS planted(path, status, failure) USING (path)
            WHERE import_id = '{import_id}';
            INSERT INTO kb_registry (kb_id, profile, retention_class, created_by)
            VALUES ('{matter}', 'matter', 'matter', 'fictional-adder');
            INSERT INTO kb_documents (kb_id, doc_id, added_by, state, indexed_at)
            SELECT '{matter}', doc_id, 'fictional-adder', path, CASE WHEN path = 'indexed' THEN now() END
            FROM matter_import_files
            WHERE import_id = '{import_id}' AND path IN ('pending', 'removing', 'indexed');
            COMMIT;
        """, role=keptturns.SUPERUSER)

        expected: list[list[str | None]] = [
            ["absent", name, "waiting", None],
            ["empty", name, "not read", "empty"],
            ["failed", name, "not read", "deadline"],
            ["indexed", name, "searchable", None],
            ["pending", name, "read", None],
            ["processing", name, "reading", None],
            ["removing", name, "read", None],
            ["unbound", name, "read", None],
            ["withdrawn", name, "not read", "withdrawn"],
        ]
        for every in (False, True):
            with self.subTest(every=every):
                reply = self._import_sql(matterimport._LIST, [import_id, every])
                self.assertEqual(
                    [json.loads(line) for line in reply.splitlines()],
                    [row for row in expected if every or row[2] == "not read"],
                )
        counts = self._import_sql(matterimport._COUNTS, [import_id])
        self.assertCountEqual([json.loads(line) for line in counts.splitlines()], [
            [1, "not read", "empty"], [1, "not read", "deadline"], [1, "not read", "withdrawn"],
            [1, "waiting", None], [1, "reading", None], [3, "read", None], [1, "searchable", None],
        ])

    def test_import_tables_refuse_other_roles_and_public(self) -> None:
        for table in ("matter_imports", "matter_import_files"):
            statement = f"SELECT * FROM public.{table} LIMIT 0;"
            for role in stores.ROLE_SPECS:
                if role.name in ("gideon", matterimport.IMPORT_ROLE):
                    continue
                with self.subTest(table=table, role=role.name):
                    self._assert_matter_denied(keptturns.SUPERUSER, f"SET ROLE {role.name};\n{statement}")
            # The failed statement rolls back the login along with the transaction.
            login = f"invented_{uuid.uuid4().hex}"
            with self.subTest(table=table, role="PUBLIC"):
                self._assert_matter_denied(
                    keptturns.SUPERUSER, f"BEGIN;\nCREATE ROLE {login} LOGIN;\nSET LOCAL ROLE {login};\n{statement}",
                )

    def test_failed_import_put_keeps_the_path_out_of_the_server_log(self) -> None:
        import_id = self._begin_import("2099-01-12-05")
        marker = f"invented-import-{uuid.uuid4().hex}"
        row = self._import_file(marker.encode(), hashlib.sha256(b"invented file").hexdigest())
        row.update(path=f"{marker}/invented.txt", reason="empty")
        self._import_sql(matterimport._PUT, [import_id, [row]], refused="P0001")
        logs = self.stack.compose("logs", "--no-color", keptturns.POSTGRES_SERVICE)
        self.assertEqual(logs.returncode, 0, "Could not read the throwaway Postgres log.")
        output = logs.stdout + logs.stderr
        self.assertFalse(marker in output, "The throwaway Postgres log contains the fixture path.")
        _, denied, statement = output.rpartition("invalid import file")
        self.assertTrue(denied and "STATEMENT:" in statement and matterimport._PUT in statement,
                        "The failed put's log should show the statement with its bound placeholder.")

    def test_import_role_cannot_read_documents_or_matter_bindings_directly(self) -> None:
        for table in ("documents", "kb_documents"):
            with self.subTest(table=table):
                self._assert_matter_denied(matterimport.IMPORT_ROLE, f"SELECT * FROM public.{table} LIMIT 0;")

    def _delete_knowledge(self, admin: owui.Client, kb_id: str) -> None:
        deleted = admin.request("DELETE", f"/api/v1/knowledge/{quote(kb_id, safe='')}/delete")
        self.assertEqual(deleted.status, 200, "Knowledge deletion was refused.")

    def test_browser_matters_checks_the_direct_read_as_one_users_group_member(self) -> None:
        directory = self._bootstrap_admin()
        admin = self.admin_session()
        site = load_site(self.stack.site_path).config
        assert site is not None
        groups = {group.name: group for group in directory.groups()}
        users = groups[group_name(site.auth.ldap.users_group)]
        password = token_secrets.token_urlsafe(24)
        user = admin.add_user("Fictitious Reader", f"{TEST_ACCOUNT}@example.invalid", password, "user")
        def delete_user() -> None:
            deleted = admin.request("DELETE", f"/api/v1/users/{quote(user.id, safe='')}")
            self.assertEqual(deleted.status, 200, "The fixture user could not be removed.")

        self.addCleanup(delete_user)
        admin.add_group_users(users.id, [user.id])
        self.assertIn(user.id, admin.group_members(users.id))
        token = owuiturn.signin(client_factory, user.email, password)
        reader = client_factory(token=token)
        self.assertEqual(reader.session_user(), user)
        self.assertFalse(directory.knowledge_all(), "the stack must start with no knowledge bases")

        def create(owner: owui.Client, shape: str, principal: str = "", who: str = "") -> str:
            response = owner.request("POST", "/api/v1/knowledge/create", {
                "name": f"Fictitious observatory {shape} {uuid.uuid4().hex}",
                "description": "Invented records for the direct-read oracle.",
                "access_grants": [
                    {"principal_type": principal, "principal_id": who, "permission": "read"}
                ] if principal else [],
            })
            self.assertEqual(response.status, 200, f"{shape} creation was refused")
            assert isinstance(response.body, dict)
            kb_id = response.body["id"]
            assert isinstance(kb_id, str) and kb_id
            self.addCleanup(self._delete_knowledge, admin, kb_id)
            self.assertEqual(response.body["user_id"] == user.id, shape == "owned")
            return kb_id

        # The manifest disables workspace creation. Lend it only for the owner's
        # POST, then take it away before exercising the five read decisions.
        creators = admin.create_group(f"fixture-{uuid.uuid4().hex}", {"workspace": {"knowledge": True}})
        self.addCleanup(admin.delete_group, creators.id)
        admin.add_group_users(creators.id, [user.id])
        try:
            owned = create(reader, "owned")
        finally:
            admin.remove_group_users(creators.id, [user.id])
        self.assertNotIn(user.id, admin.group_members(creators.id))
        bases = {
            "owned": owned,
            "by name": create(admin, "by name", "user", user.id),
            "by group": create(admin, "by group", "group", users.id),
            "public": create(admin, "public", "user", "*"),
            "private": create(admin, "private"),
        }
        self.assertCountEqual([item.id for item in directory.knowledge_all()], bases.values())
        for shape, kb_id in bases.items():
            with self.subTest(shape=shape):
                self.assertEqual(reader.knowledge_read(kb_id), shape != "private")

        # Stand in for the page's form, which returns no token, and for the
        # LDAP route, which this stack has no directory to answer: the
        # driver's account and password reach the fixture's own email
        # sign-in, so its client holds a real session. The driver keeps the
        # contract host's separate administrator key.
        setup = run.BrowserSetup(
            page=Mock(spec=browser.Page), close=lambda: None, detail="", hostname="localhost",
            account=TEST_ACCOUNT, request_log=chromium.RequestLog(), page_timeout=1.0,
        )
        driver = run.BrowserTurnDriver(
            setup, client_factory, password, guardrail=None, out=self.stack.directory,
        )

        def email_signin(_client: owui.Client, account: str, secret: str) -> str:
            self.assertEqual(account, TEST_ACCOUNT)
            return owuiturn.signin(client_factory, user.email, secret)

        with (
            patch.object(browser, "signin", return_value=None),
            patch.object(owui.Client, "signin_ldap", autospec=True, side_effect=email_signin) as ldap,
        ):
            driver.signin()
        ldap.assert_called_once_with(ANY, TEST_ACCOUNT, password)
        self.assertEqual(driver.client.session_user(), user)
        verdict = driver.matters(ContractHost())
        self.assertFalse(verdict.ok)
        self.assertEqual(verdict.detail, "5 listed; 4 permitted; 1 denied; 4 unexpected")
        allowed = frozenset(value for shape, value in bases.items() if shape != "private")
        # Isolate the negative controls from the release's empty allowlist.
        with patch.object(run, "ALLOWED_MATTERS", allowed):
            self.assertTrue(driver.matters(ContractHost()).ok)
            with self.subTest(shape="missing id"):
                missing = str(uuid.uuid4())
                with self.assertRaises(owui.OwuiError):
                    reader.knowledge_read(missing)
                # Model a deletion between the administrator listing and the direct read.
                stale = replace(directory.knowledge_all()[0], id=missing)
                with patch.object(owui.Client, "knowledge_all", return_value=(stale,)):
                    self.assertFalse(driver.matters(ContractHost()).ok)
            with self.subTest(shape="invalid session"):
                invalid = client_factory(token="fictitious-non-session")
                with self.assertRaises(owui.OwuiError):
                    invalid.knowledge_read(bases["private"])
                with self.assertRaises(owui.OwuiError):
                    invalid.session_user()
                with patch.object(run.BrowserTurnDriver, "client", invalid):
                    self.assertFalse(driver.matters(ContractHost()).ok)

    def test_knowledge_all_reads_past_one_page_and_matches_the_last_total(self) -> None:
        reader = self._bootstrap_admin()
        admin = self.admin_session()
        # PAGE_ITEM_COUNT in the pinned frontend's routers/knowledge.py.
        page_size = 30
        created = set()
        for index in range(page_size + 1):
            response = admin.request("POST", "/api/v1/knowledge/create", {
                "name": f"Fictional lunar archive {index} {uuid.uuid4().hex}",
                "description": "Invented observatory records for the listing contract.",
                "access_grants": [],
            })
            self.assertEqual(response.status, 200, "Knowledge creation was refused.")
            assert isinstance(response.body, dict)
            kb_id = response.body["id"]
            assert isinstance(kb_id, str) and kb_id
            self.addCleanup(self._delete_knowledge, admin, kb_id)
            created.add(kb_id)
        self.assertEqual(len(created), page_size + 1)

        first = reader.request("GET", "/api/v1/knowledge/?page=1")
        self.assertEqual(first.status, 200)
        assert isinstance(first.body, dict)
        self.assertEqual(len(first.body["items"]), page_size)
        listed = reader.knowledge_all()
        ids = {base.id for base in listed}
        self.assertLessEqual(created, ids)
        self.assertEqual(len(listed), len(ids))
        # The walk includes the empty page after the last item.
        last_page = (len(ids) + page_size - 1) // page_size + 1
        last = reader.request("GET", f"/api/v1/knowledge/?page={last_page}")
        self.assertEqual(last.status, 200)
        assert isinstance(last.body, dict)
        self.assertEqual(last.body["items"], [])
        self.assertIs(type(last.body["total"]), int)
        self.assertEqual(len(ids), last.body["total"])

    def test_users_all_distinct_ids_match_the_frontend_total(self) -> None:
        admin = self._bootstrap_admin()
        listing = admin.request("GET", "/api/v1/users/all")
        self.assertEqual(listing.status, 200)
        assert isinstance(listing.body, dict)
        ids = {user.id for user in admin.users_all()}
        self.assertTrue(ids)
        self.assertEqual(ids, {row["id"] for row in listing.body["users"]})
        self.assertIs(type(listing.body["total"]), int)
        self.assertEqual(len(ids), listing.body["total"])

    def _bound_matter(self, kb_id: str | None = None) -> str:
        if kb_id is None:
            kb_id = uuid.uuid4().hex
        _, doc_id, _ = self._new_upload(f"Invented archive document for {kb_id}".encode())
        self.assertEqual(self._upload_sql(
            f"SELECT public.binding_open('{kb_id}', '{doc_id}', 'fictional-adder');"
        ), "pending")
        return kb_id

    def _matter_rows(self, query: str, *, role: str = keptturns.SUPERUSER) -> list[dict[str, Any]]:
        result = self._capture_psql(f"SELECT row_to_json(r) FROM ({query}) AS r;\n", role=role)
        self.assertEqual(result.returncode, 0, result.stderr)
        return [json.loads(line) for line in result.stdout.splitlines()]

    def _matter_state(self, kb_id: str) -> dict[str, Any]:
        row, = self._matter_rows(
            f"SELECT owner_user_id, unowned_since, expires_at FROM public.kb_registry WHERE kb_id = '{kb_id}'"
        )
        return row

    @staticmethod
    def _owner_query(run_id: str, kb_id: str, owner: str, unowned: bool) -> str:
        reading = json.dumps([{"kb_id": kb_id, "owner_user_id": owner, "unowned": unowned}])
        return (
            f"SELECT * FROM public.matter_owners_record('{run_id}', '{gideon.__version__}', "
            f"'{reading}'::jsonb, {matterowners.UNOWNED_MATTER_DAYS})"
        )

    def _matter_audit(self, run_id: str) -> list[dict[str, Any]]:
        return self._matter_rows(
            "SELECT kind, user_id, kb_ids, release, detail FROM public.audit_log "
            f"WHERE run_id = '{run_id}' ORDER BY id"
        )

    def _record_owner(
        self, kb_id: str, owner: str, unowned: bool, *expected: str,
        prior_mark: dict[str, Any] | None = None, cause: str | None = None,
    ) -> None:
        """Hold every returned event to its run's audit row, including runs with no event."""

        run_id = str(uuid.uuid4())
        events = self._matter_rows(
            self._owner_query(run_id, kb_id, owner, unowned), role=matterowners.OWNERS_ROLE,
        )
        self.assertEqual([row["event"] for row in events], list(expected))
        audit = self._matter_audit(run_id)
        self.assertEqual(len(audit), len(events))
        for event, row in zip(events, audit, strict=True):
            self.assertEqual(event["kb_id"], kb_id)
            mark = self._matter_state(kb_id) if event["event"] == "matter_unowned" else prior_mark
            assert mark is not None
            dates = {"unowned_since": mark["unowned_since"], "expires_at": mark["expires_at"]}
            self.assertEqual(event["unowned_since"], dates["unowned_since"])
            self.assertEqual(event["expires_at"], dates["expires_at"])
            if event["event"] == "matter_owner_changed":
                detail = {"previous_owner_user_id": mark["owner_user_id"], "owner_user_id": owner}
            else:
                detail = dates
                if event["event"] == "matter_unowned_ended":
                    self.assertIsNotNone(cause)
                    detail["cause"] = cause
            self.assertEqual(row, {
                "kind": event["event"], "user_id": owner, "kb_ids": [kb_id],
                "release": gideon.__version__, "detail": detail,
            })

    def _mark_matter(self, kb_id: str) -> dict[str, Any]:
        self._record_owner(kb_id, "departed", True, "matter_unowned")
        mark = self._matter_state(kb_id)
        self.assertEqual(mark["owner_user_id"], "departed")
        since = datetime.fromisoformat(mark["unowned_since"])
        expiry = datetime.fromisoformat(mark["expires_at"])
        self.assertEqual(expiry - since, timedelta(days=matterowners.UNOWNED_MATTER_DAYS))
        return mark

    def test_matter_first_departed_owner_starts_the_mark(self) -> None:
        self._mark_matter(self._bound_matter())

    def test_matter_restored_owner_ends_the_mark(self) -> None:
        kb_id = self._bound_matter()
        mark = self._mark_matter(kb_id)
        self._record_owner(kb_id, "departed", False, "matter_unowned_ended", prior_mark=mark, cause="restored")
        self.assertEqual(self._matter_state(kb_id), {
            "owner_user_id": "departed", "unowned_since": None, "expires_at": None,
        })

    def test_matter_reassignment_changes_the_owner_and_ends_the_mark(self) -> None:
        kb_id = self._bound_matter()
        mark = self._mark_matter(kb_id)
        self._record_owner(
            kb_id, "successor", False, "matter_owner_changed", "matter_unowned_ended",
            prior_mark=mark, cause="reassigned",
        )
        self.assertEqual(self._matter_state(kb_id), {
            "owner_user_id": "successor", "unowned_since": None, "expires_at": None,
        })

    def test_matter_another_departed_owner_keeps_the_original_mark(self) -> None:
        kb_id = self._bound_matter()
        mark = self._mark_matter(kb_id)
        self._record_owner(kb_id, "also-gone", True, "matter_owner_changed", prior_mark=mark)
        self.assertEqual(self._matter_state(kb_id), {**mark, "owner_user_id": "also-gone"})

    def test_matter_repeated_reading_returns_nothing_and_writes_no_audit_row(self) -> None:
        kb_id = self._bound_matter()
        mark = self._mark_matter(kb_id)
        self._record_owner(kb_id, "departed", True)
        self.assertEqual(self._matter_state(kb_id), mark)

    def test_matter_omitted_from_the_reading_keeps_its_mark(self) -> None:
        omitted = self._bound_matter()
        mark = self._mark_matter(omitted)
        named = self._bound_matter()
        self._record_owner(named, "present", False)
        self.assertEqual(self._matter_state(named)["owner_user_id"], "present")
        self.assertEqual(self._matter_state(omitted), mark)

    def test_matter_reading_leaves_the_session_tenant_alone(self) -> None:
        matter = self._bound_matter()
        session = self._bound_matter(f"session:{matter}")
        before = self._matter_state(session)
        self._mark_matter(matter)
        self.assertEqual(self._matter_state(session), before)
        # A literal session tenant is outside the frontend id grammar.
        run_id = str(uuid.uuid4())
        refused = self._capture_psql(
            self._owner_query(run_id, session, "departed", True) + ";", role=matterowners.OWNERS_ROLE,
        )
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("P0001", refused.stderr)
        self.assertEqual(self._matter_state(session), before)
        self.assertEqual(self._matter_rows(f"SELECT kind FROM public.audit_log WHERE run_id = '{run_id}'"), [])

    def test_unowned_matters_lists_only_marked_matters_with_bindings(self) -> None:
        bound = self._bound_matter()
        empty = self._bound_matter()
        mark = self._mark_matter(bound)
        self._mark_matter(empty)
        self.assertEqual(self._upload_sql(
            f"DELETE FROM public.kb_documents WHERE kb_id = '{empty}' RETURNING kb_id;", role=keptturns.SUPERUSER,
        ), empty)
        self.assertIsNotNone(self._matter_state(empty)["unowned_since"])
        self.assertEqual(self._matter_rows(
            f"SELECT * FROM public.unowned_matters WHERE kb_id IN ('{bound}', '{empty}')"
        ), [{"kb_id": bound, **mark, "binding_count": 1, "held_since": None}])

    @staticmethod
    def _hold_query(run_id: str, kb_id: str, act: str, asked_by: str | None = None) -> str:
        asker = "NULL" if asked_by is None else f"'{asked_by}'"
        return (
            f"SELECT * FROM public.matter_hold_record('{run_id}', '{gideon.__version__}', "
            f"'{kb_id}', '{act}', {asker})"
        )

    def _held_since(self, kb_id: str) -> str | None:
        row, = self._matter_rows(f"SELECT held_since FROM public.kb_registry WHERE kb_id = '{kb_id}'")
        since = row["held_since"]
        assert since is None or isinstance(since, str)
        return since

    def _record_hold(
        self, kb_id: str, act: str, expected: str, *, asked_by: str | None = None,
    ) -> str | None:
        """Check the decision, the standing hold and all audit rows for one run."""

        run_id = str(uuid.uuid4())
        rows = self._matter_rows(self._hold_query(run_id, kb_id, act, asked_by), role=matterhold.HOLDS_ROLE)
        row, = rows
        self.assertEqual(row["outcome"], expected)
        since = row["held_since"]
        if expected in ("set", "already_held", "lifted"):
            self.assertIsInstance(since, str)
        else:
            self.assertIsNone(since)
        if expected == "no_matter":
            self.assertEqual(self._matter_rows(f"SELECT * FROM public.kb_registry WHERE kb_id = '{kb_id}'"), [])
        else:
            self.assertEqual(self._held_since(kb_id), None if expected == "lifted" else since)
        audit = self._matter_audit(run_id)
        if expected in ("set", "lifted"):
            detail = {"held_since": since}
            if asked_by is not None:
                detail["asked_by"] = asked_by
            self.assertEqual(audit, [{
                "kind": f"matter_hold_{expected}", "user_id": None, "kb_ids": [kb_id],
                "release": gideon.__version__, "detail": detail,
            }])
        else:
            self.assertEqual(audit, [])
        return since

    def test_matter_hold_set_and_lift_write_once_and_share_the_start(self) -> None:
        for setter, lifter in (("support-37", None), (None, "support-38")):
            with self.subTest(setter=setter, lifter=lifter):
                kb_id = self._bound_matter()
                since = self._record_hold(kb_id, "set", "set", asked_by=setter)
                self.assertEqual(self._record_hold(kb_id, "set", "already_held"), since)
                self.assertEqual(self._record_hold(kb_id, "lift", "lifted", asked_by=lifter), since)
                self.assertIsNone(self._record_hold(kb_id, "lift", "not_held"))

    def test_matter_hold_survives_owner_change_mark_and_both_ends_of_the_mark(self) -> None:
        for cause in ("restored", "reassigned"):
            with self.subTest(cause=cause):
                kb_id = self._bound_matter()
                self._record_owner(kb_id, "original", False)
                prior = self._matter_state(kb_id)
                since = self._record_hold(kb_id, "set", "set")
                self._record_owner(kb_id, "departed", False, "matter_owner_changed", prior_mark=prior)
                self.assertEqual(self._held_since(kb_id), since)
                mark = self._mark_matter(kb_id)
                self.assertEqual(self._held_since(kb_id), since)
                if cause == "restored":
                    self._record_owner(kb_id, "departed", False, "matter_unowned_ended", prior_mark=mark, cause=cause)
                else:
                    self._record_owner(
                        kb_id, "successor", False, "matter_owner_changed", "matter_unowned_ended",
                        prior_mark=mark, cause=cause,
                    )
                self.assertIsNone(self._matter_state(kb_id)["unowned_since"])
                self.assertEqual(self._held_since(kb_id), since)

    def test_matter_hold_unknown_id_has_no_record_or_audit_row(self) -> None:
        self._record_hold(uuid.uuid4().hex, "set", "no_matter")

    def test_matter_hold_rejects_session_tenants_and_invalid_askers_without_writing(self) -> None:
        kb_id = self._bound_matter()
        session = self._bound_matter(f"session:{kb_id}")
        for target, asker in ((session, None), (kb_id, "invented free text"), (kb_id, "unknown-1")):
            with self.subTest(target=target, asker=asker):
                query = f"SELECT * FROM public.kb_registry WHERE kb_id = '{target}'"
                before = self._matter_rows(query)
                self.assertEqual(len(before), 1)
                run_id = str(uuid.uuid4())
                refused = self._capture_psql(
                    self._hold_query(run_id, target, "set", asker) + ";", role=matterhold.HOLDS_ROLE,
                )
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn("P0001", refused.stderr)
                self.assertEqual(self._matter_rows(query), before)
                self.assertEqual(self._matter_audit(run_id), [])

    def test_held_matters_keeps_a_hold_after_the_last_binding_is_removed(self) -> None:
        kb_id = self._bound_matter()
        since = self._record_hold(kb_id, "set", "set")
        self.assertEqual(self._upload_sql(
            f"DELETE FROM public.kb_documents WHERE kb_id = '{kb_id}' RETURNING kb_id;", role=keptturns.SUPERUSER,
        ), kb_id)
        self.assertEqual(self._matter_rows(
            f"SELECT * FROM public.held_matters WHERE kb_id = '{kb_id}'"
        ), [{"kb_id": kb_id, "held_since": since}])

    def _assert_matter_denied(self, role: str, statement: str) -> None:
        refused = self._capture_psql(statement, role=role)
        self.assertNotEqual(refused.returncode, 0, f"{role} unexpectedly ran {statement}")
        self.assertIn("42501", refused.stderr)

    def _assert_matter_reader(self, role: str) -> None:
        kb_id = self._bound_matter()
        mark = self._mark_matter(kb_id)
        self.assertEqual(self._matter_rows(
            f"SELECT * FROM public.unowned_matters WHERE kb_id = '{kb_id}'", role=role,
        ), [{"kb_id": kb_id, **mark, "binding_count": 1, "held_since": None}])
        since = self._record_hold(kb_id, "set", "set")
        self.assertEqual(self._matter_rows(
            f"SELECT * FROM public.unowned_matters WHERE kb_id = '{kb_id}'", role=role,
        ), [{"kb_id": kb_id, **mark, "binding_count": 1, "held_since": since}])
        owned = self._bound_matter()
        self._record_owner(owned, "present", False)
        owned_since = self._record_hold(owned, "set", "set")
        held = f"SELECT * FROM public.held_matters WHERE kb_id IN ('{kb_id}', '{owned}')"
        self.assertCountEqual(self._matter_rows(held, role=role), [
            {"kb_id": kb_id, "held_since": since}, {"kb_id": owned, "held_since": owned_since},
        ])
        self._record_hold(owned, "lift", "lifted")
        self.assertEqual(self._matter_rows(held, role=role), [{"kb_id": kb_id, "held_since": since}])
        for table in ("kb_registry", "kb_documents"):
            with self.subTest(table=table):
                self._assert_matter_denied(role, f"SELECT * FROM public.{table} LIMIT 0;")
        self._assert_matter_denied(role, self._owner_query(str(uuid.uuid4()), kb_id, "present", False) + ";")
        self._assert_matter_denied(role, self._hold_query(str(uuid.uuid4()), kb_id, "lift") + ";")

    def test_metrics_reader_sees_unowned_matters_and_is_refused_the_tables_and_writer(self) -> None:
        self._assert_matter_reader(METRICS_ROLE)

    def test_session_reader_sees_unowned_matters_and_is_refused_the_tables_and_writer(self) -> None:
        self._assert_matter_reader("gideon_ro_session")

    def test_matter_writer_is_refused_every_application_table(self) -> None:
        for role in (matterowners.OWNERS_ROLE, matterhold.HOLDS_ROLE):
            # Include partitions, views and column grants. A failed SELECT * alone
            # would miss an insert-only role or one granted a single column.
            tables = self._matter_rows(
                "SELECT quote_ident(relname) AS name, "
                "has_table_privilege(oid, 'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER') "
                "OR has_any_column_privilege(oid, 'SELECT, INSERT, UPDATE, REFERENCES') AS granted "
                "FROM pg_catalog.pg_class WHERE relnamespace = 'public'::regnamespace "
                "AND relkind IN ('r', 'p', 'v', 'm', 'f') ORDER BY relname",
                role=role,
            )
            self.assertLessEqual(
                {"kb_registry", "kb_documents", "audit_log", "unowned_matters", "held_matters"},
                {row["name"] for row in tables},
            )
            for table in tables:
                with self.subTest(role=role, table=table["name"]):
                    self._assert_matter_denied(role, f"SELECT * FROM public.{table['name']} LIMIT 0;")
                    self.assertIs(table["granted"], False)

    def test_matter_writer_is_refused_the_operational_partition_drop(self) -> None:
        for role in (matterowners.OWNERS_ROLE, matterhold.HOLDS_ROLE):
            with self.subTest(role=role):
                self._assert_matter_denied(
                    role,
                    "SELECT public.operational_partition_drop('audit_log', 'invented_partition', "
                    f"'{uuid.uuid4()}', '{gideon.__version__}');",
                )

    def test_hold_writer_cannot_record_owners_and_owners_and_retention_cannot_write_holds(self) -> None:
        kb_id = self._bound_matter()
        self._assert_matter_denied(
            matterhold.HOLDS_ROLE, self._owner_query(str(uuid.uuid4()), kb_id, "present", False) + ";",
        )
        for role in (matterowners.OWNERS_ROLE, partitiondrops.RETENTION_ROLE):
            with self.subTest(role=role):
                self._assert_matter_denied(role, self._hold_query(str(uuid.uuid4()), kb_id, "set") + ";")

    def _kept_turns(self) -> list[dict[str, object]]:
        rows = self._capture_psql(
            "SELECT coalesce(json_agg(turn ORDER BY rating_id), '[]'::json) FROM ("
            "SELECT rating_id, chat_id, message_id, model_id, thumb, reason, question, answer, created_at, updated_at "
            f"FROM public.{keptturns.KEPT_TURNS_TABLE}) AS turn;\n",
        )
        self.assertEqual(rows.returncode, 0, rows.stderr)
        return json.loads(rows.stdout)

    def _delete_poisoned_rating(self, feedback_id: str) -> None:
        deleted = self._capture_psql(
            f"{set_variable('fixture_id', feedback_id)}\n"
            "DELETE FROM public.feedback WHERE id = :'fixture_id';\n",
            database=keptturns.FRONTEND_DATABASE,
        )
        self.assertEqual(deleted.returncode, 0, deleted.stderr)

    def _insert_poisoned_ratings(self, source_id: str) -> None:
        self.assertFalse(any(char in source_id for char in "\r\n\x00"))
        source = set_variable("source_id", source_id)
        # The json column can store these escapes even though field extraction fails.
        for feedback_id, reason in (("fictional-rating-nul", "\x00"), ("fictional-rating-surrogate", "\ud800")):
            data = json.dumps({"rating": -1, "model_id": LEGAL_PIPE_ID, "reason": reason}, ensure_ascii=True)
            inserted = self._capture_psql(
                f"{source}\n{set_variable('fixture_id', feedback_id)}\n{set_variable('fixture_data', data)}\n"
                "INSERT INTO public.feedback (id, user_id, version, type, data, meta, snapshot, created_at, updated_at)\n"
                "SELECT :'fixture_id', user_id, version, type, :'fixture_data'::json, meta, snapshot, created_at, updated_at\n"
                "FROM public.feedback WHERE id = :'source_id' RETURNING id;\n",
                database=keptturns.FRONTEND_DATABASE,
            )
            self.assertEqual(inserted.returncode, 0, inserted.stderr)
            self.addCleanup(self._delete_poisoned_rating, feedback_id)
            self.assertEqual(inserted.stdout.strip(), feedback_id)

    def _capture_fixture(self, host: ContractHost, *, boundary: int = 0) -> keptturns.CaptureResult:
        return keptturns.capture(
            host, self.stack.directory, boundary=boundary,
            read_swept_chats=lambda _: frozenset(),
        )

    def _assert_capture_write_failure_keeps_question_out_of_logs(self, host: ContractHost, sentinel: str) -> None:
        table = f"public.{keptturns.KEPT_TURNS_TABLE}"
        revoked = self._capture_psql(f"REVOKE UPDATE ON TABLE {table} FROM {keptturns.KEEPER_ROLE};\n")
        self.assertEqual(revoked.returncode, 0, revoked.stderr)
        try:
            failed = self._capture_fixture(host)
            self.assertIsNotNone(failed.problem)
            assert failed.problem is not None
            self.assertIn("kept turn write failed with exit code", failed.problem.problem)
        finally:
            restored = self._capture_psql(f"GRANT UPDATE ON TABLE {table} TO {keptturns.KEEPER_ROLE};\n")
            self.assertEqual(restored.returncode, 0, restored.stderr)

        logs = self.stack.compose("logs", "--no-color", keptturns.POSTGRES_SERVICE)
        self.assertEqual(logs.returncode, 0, "Could not read the throwaway Postgres log.")
        output = logs.stdout + logs.stderr
        self.assertFalse(sentinel in output, "The throwaway Postgres log contains the fixture question.")
        _, denied, statement = output.rpartition(f"permission denied for table {keptturns.KEPT_TURNS_TABLE}")
        self.assertTrue(denied and "STATEMENT:" in statement and "jsonb_to_recordset($1::jsonb)" in statement,
                        "The failed write's log should show the statement with its bound placeholder.")

    def _rating_chat(
        self, owner: owui.Client, message_id: str, question: str, answer: str,
    ) -> tuple[str, dict[str, object]]:
        parent_id = "fictional-kept-parent"
        messages = {
            parent_id: {"id": parent_id, "role": "user", "content": question, "childrenIds": [message_id]},
            message_id: {"id": message_id, "role": "assistant", "content": answer, "parentId": parent_id},
        }
        chat = {
            "title": "Fictitious kept-turn contract", "models": [LEGAL_PIPE_ID],
            "history": {"currentId": message_id, "messages": messages}, "messages": list(messages.values()),
        }
        created = owner.request("POST", "/api/v1/chats/new", {"chat": chat})
        self.assertEqual(created.status, 200)
        assert isinstance(created.body, dict)
        chat_id = created.body.get("id")
        assert isinstance(chat_id, str) and owuifeedbackshapes.ID_SHAPE.fullmatch(chat_id)
        return chat_id, {"chat": created.body}

    def _clear_switches(self) -> None:
        cleared = self._capture_psql("DELETE FROM public.keeping_switches;")
        self.assertEqual(cleared.returncode, 0, cleared.stderr)

    def test_two_keepers_record_one_switch(self) -> None:
        self.addCleanup(self._clear_switches)
        # Hold the first insert until both keeper connections are waiting. This
        # forces overlap even when one Compose exec starts well before the other.
        blocker = f"""BEGIN;
LOCK TABLE public.keeping_switches IN SHARE MODE;
DO $wait$ BEGIN
    FOR probe IN 1..300 LOOP
        IF (SELECT count(DISTINCT pid) FROM pg_locks
            WHERE NOT granted AND pid IN (
                SELECT pid FROM pg_stat_activity WHERE usename = '{keptturns.KEEPER_ROLE}'
            )) = 2 THEN RETURN; END IF;
        PERFORM pg_stat_clear_snapshot();
        PERFORM pg_sleep(0.1);
    END LOOP;
    RAISE EXCEPTION 'the two keepers never waited together';
END; $wait$;
COMMIT;
"""
        with ThreadPoolExecutor(max_workers=3) as pool:
            pending = pool.submit(self._capture_psql, blocker)
            deadline = time.monotonic() + 20
            while True:
                held = self._capture_psql(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE relation = 'public.keeping_switches'::regclass "
                    "AND mode = 'ShareLock' AND granted);"
                )
                self.assertEqual(held.returncode, 0, held.stderr)
                if held.stdout.strip() == "t":
                    break
                if pending.done():
                    early = pending.result()
                    self.fail(f"Switch lock exited before both writers ({early.returncode}): {early.stderr}")
                self.assertLess(time.monotonic(), deadline, "The switch table was never locked.")
                time.sleep(0.1)
            writers = [
                pool.submit(keepingrecord.record, ContractHost(), self.stack.directory, "on", timeout=40)
                for _ in range(2)
            ]
            released = pending.result()
            self.assertEqual(released.returncode, 0, released.stderr)
            recordings = [writer.result() for writer in writers]

        since = keepingrecord.read(ContractHost(), self.stack.directory)
        assert isinstance(since, int), since
        outcomes: list[str] = []
        for result in recordings:
            assert isinstance(result, keepingrecord.Recording), result
            outcomes.append(result.outcome)
            self.assertEqual(result.since, since)
        self.assertCountEqual(outcomes, ["written", "unchanged"])
        rows = self._capture_psql("SELECT state FROM public.keeping_switches;")
        self.assertEqual(rows.returncode, 0, rows.stderr)
        self.assertEqual(rows.stdout.splitlines(), ["on"])

    def test_rating_capture_begins_at_the_recorded_switch(self) -> None:
        self._bootstrap_admin()
        self.addCleanup(self._clear_switches)
        host = ContractHost()
        owner = self._eval_session()

        def rate(label: str) -> tuple[str, int]:
            message = f"fictional-{label}-message"
            chat_id, snapshot = self._rating_chat(
                owner, message, f"Which paper comet visits the {label} shelf?", "The invented violet comet.",
            )

            def cleanup_chat() -> None:
                self.assertIsNone(owuiturn.delete_chat(owner, chat_id), "Fictitious chat cleanup failed.")

            self.addCleanup(cleanup_chat)
            rating_id, posted = self._post_rating(
                chat_id, message, model_id=LEGAL_PIPE_ID, data={"rating": 1}, snapshot=snapshot, session=owner,
            )
            stamp = posted[owuifeedbackshapes.UPDATED_AT_KEY]
            self.assertIs(type(stamp), int)
            assert type(stamp) is int
            return rating_id, stamp

        earlier, first_stamp = rate("earlier")
        switch = keepingrecord.record(host, self.stack.directory, "on")
        assert isinstance(switch, keepingrecord.Recording), switch
        self.assertEqual(switch.outcome, "written")
        since = switch.since
        assert since is not None
        self.assertLess(first_stamp, since)
        self.assertEqual(keepingrecord.read(host, self.stack.directory), since)
        waited = self._capture_psql(
            "SET statement_timeout = '10s';\n"
            f"SELECT pg_sleep(greatest(0, {since} - extract(epoch FROM clock_timestamp())));\n"
        )
        self.assertEqual(waited.returncode, 0, waited.stderr)
        later, second_stamp = rate("later")
        self.assertGreaterEqual(second_stamp, since)

        def cleanup_copy() -> None:
            deleted = self._capture_psql(
                f"{set_variable('earlier', earlier)}\n{set_variable('later', later)}\n"
                f"DELETE FROM public.{keptturns.KEPT_TURNS_TABLE} WHERE rating_id IN (:'earlier', :'later');\n"
            )
            self.assertEqual(deleted.returncode, 0, deleted.stderr)

        self.addCleanup(cleanup_copy)
        captured = self._capture_fixture(host, boundary=since)

        self.assertIsNone(captured.problem)
        self.assertEqual((captured.read, captured.new, captured.unreadable), (2, 1, 0))
        self.assertEqual(captured.uncopied_ids, frozenset({earlier}))
        copies = {row["rating_id"]: row["updated_at"] for row in self._kept_turns()}
        self.assertNotIn(earlier, copies)
        self.assertEqual(copies[later], second_stamp)

    def test_rating_capture_copies_legal_updates_and_protects_the_question_and_answer(self) -> None:
        self._bootstrap_admin()
        host = ContractHost()
        sentinel = "FICTIONAL_KEPT_TURN_QUESTION_SENTINEL"
        question = f"{sentinel} Could the moon library's catalogue lend paper stars?"
        answer = "The invented moon library lends paper stars.\nSee the shelf marked \"Fiction\"."
        message_id = "fictional-kept-message"
        owner = self._eval_session()
        chat_id, snapshot = self._rating_chat(owner, message_id, question, answer)
        chat_path = f"/api/v1/chats/{quote(chat_id, safe='')}"
        chat_deleted = False

        def cleanup_chat() -> None:
            if not chat_deleted:
                self.assertIsNone(owuiturn.delete_chat(owner, chat_id), "Fictitious chat cleanup failed.")

        self.addCleanup(cleanup_chat)
        feedback_id, posted = self._post_rating(
            chat_id, message_id, model_id=LEGAL_PIPE_ID, data={"rating": 1}, snapshot=snapshot,
        )
        original_stamp = posted[owuifeedbackshapes.UPDATED_AT_KEY]
        self.assertIs(type(original_stamp), int)
        assert type(original_stamp) is int
        first = self._capture_fixture(host)
        self.assertIsNone(first.problem)
        self.assertEqual((first.read, first.new, first.unreadable, first.uncopied), (1, 1, 0, 0))
        expected = {
            "rating_id": feedback_id, "chat_id": chat_id, "message_id": message_id,
            "model_id": LEGAL_PIPE_ID, "thumb": "up", "reason": None,
            "question": question, "answer": answer,
            "created_at": posted[owuifeedbackshapes.CREATED_AT_KEY], "updated_at": original_stamp,
        }
        self.assertEqual(self._kept_turns(), [expected])

        self._post_rating("fictional-general-chat", message_id, snapshot=snapshot)
        unrated_id, _ = self._post_rating(
            chat_id, "fictional-unrated-message", model_id=LEGAL_PIPE_ID, data={"rating": 0}, snapshot=snapshot,
        )
        self._insert_poisoned_ratings(feedback_id)
        path = owuifeedbackshapes.delete_path(feedback_id)
        reason = DOWN_REASONS[-1]
        changed = owner.request("POST", path, {
            "type": "rating",
            "data": {"rating": -1, "reason": reason, "model_id": LEGAL_PIPE_ID},
            "meta": posted[owuifeedbackshapes.META_KEY],
            "snapshot": snapshot,
        })
        self.assertEqual(changed.status, 200, changed.body)
        assert isinstance(changed.body, dict)
        self.assertEqual(changed.body[owuifeedbackshapes.ID_KEY], feedback_id)
        admin = self.admin_session()
        read_by_id = admin.request("GET", path)
        self.assertEqual(read_by_id.status, 200, read_by_id.body)
        assert isinstance(read_by_id.body, dict)
        self.assertEqual(read_by_id.body[owuifeedbackshapes.ID_KEY], feedback_id)
        updated_at = read_by_id.body[owuifeedbackshapes.UPDATED_AT_KEY]
        self.assertIs(type(updated_at), int)
        self.assertGreaterEqual(updated_at, original_stamp)

        second = self._capture_fixture(host)
        self.assertIsNone(second.problem)
        self.assertEqual((second.read, second.new, second.changed, second.unreadable), (4, 0, 1, 2))
        self.assertEqual(second.unrated, frozenset({unrated_id}))
        self.assertEqual(second.uncopied_ids, frozenset({unrated_id}))
        expected.update(thumb="down", reason=reason, updated_at=updated_at)
        self.assertEqual(self._kept_turns(), [expected])
        self._assert_capture_write_failure_keeps_question_out_of_logs(host, sentinel)
        self.assertEqual(self._kept_turns(), [expected])

        # No reader role reads the question or answer. The metrics role reads exactly
        # migration 0052's columns, and the session role reads none.
        readable = {"gideon_ro_session": set(), "gideon_ro_metrics": set(keptfeedback.GRANTED_COLUMNS)}
        for role, granted in readable.items():
            for column in ("question", "answer"):
                with self.subTest(role=role, column=column):
                    denied = self._capture_psql(
                        f"SELECT {column} FROM public.{keptturns.KEPT_TURNS_TABLE};\n", role=role,
                    )
                    self.assertNotEqual(denied.returncode, 0, f"{role} could read the kept turn's {column}.")
                    self.assertIn("42501", denied.stderr)
            with self.subTest(role=role, column="every"):
                columns = self._capture_psql(
                    "SELECT attname FROM pg_catalog.pg_attribute "
                    f"WHERE attrelid = 'public.{keptturns.KEPT_TURNS_TABLE}'::regclass "
                    "AND attnum > 0 AND NOT attisdropped "
                    f"AND pg_catalog.has_column_privilege('{role}', attrelid, attnum, 'SELECT');\n",
                )
                self.assertEqual(columns.returncode, 0, columns.stderr)
                self.assertEqual(set(columns.stdout.split()), granted, f"{role} reads other kept-turn columns.")

        self.assertEqual(admin.request("GET", chat_path).status, 200)
        self.assertIsNone(owuiturn.delete_chat(owner, chat_id), "The owner could not delete the fictitious chat.")
        chat_deleted = True
        self.assertIn(admin.request("GET", chat_path).status, owuiturn.NOT_FOUND_STATUSES)
        self.assertTrue(admin.users_all())
        third = self._capture_fixture(host)
        self.assertIsNone(third.problem)
        self.assertTrue(third.complete)
        self.assertEqual((third.read, third.new, third.changed, third.unreadable, third.uncopied), (4, 0, 0, 2, 2))
        self.assertEqual(third.uncopied_ids, frozenset({feedback_id, unrated_id}))
        self.assertEqual(third.unrated, frozenset({unrated_id}))
        self.assertEqual(self._kept_turns(), [expected])

        deleted = admin.request("DELETE", path)
        self.assertEqual(deleted.status, 200, deleted.body)
        self.assertIs(deleted.body, owuifeedbackshapes.FEEDBACK_DELETE_CONFIRMATION)
        self.assertEqual(admin.request("GET", path).status, 404)

    def test_rating_round_trip_reads_the_reason_and_the_export_is_refused(self) -> None:
        """Read the six rating fields and hold the export route closed."""

        # Sorted after the hand-added case, whose first bootstrap asserts the
        # mint; converged again here so the case also runs alone.
        admin_api = self._bootstrap_admin()
        sentinel = "FICTIONAL_FEEDBACK_BODY_SENTINEL_8K"
        chat_id = "fictional-feedback-chat"
        message_id = "fictional-feedback-message"
        reason = DOWN_REASONS[0]
        feedback_id, posted = self._post_rating(
            chat_id,
            message_id,
            data={"reason": reason, "comment": sentinel, "tags": [sentinel]},
            snapshot={"chat": {"messages": [{"role": "user", "content": sentinel}]}},
        )
        created_at = posted[owuifeedbackshapes.CREATED_AT_KEY]
        self.assertIs(type(created_at), int)
        assert type(created_at) is int
        listed = self._listed_rating(admin_api, feedback_id)
        self.assertIsNotNone(listed, feedback_id)
        assert listed is not None
        self.assertEqual((listed.chat_id, listed.message_id), (chat_id, message_id))

        reading = owuifeedback.read(
            ContractHost(), self.stack.site_path, client_factory
        )
        self.assertNotIsInstance(reading, Problem)
        self.assertIsInstance(reading, FeedbackReading)
        assert isinstance(reading, FeedbackReading)
        # Every rating case deletes its own row, so this one is the only record.
        self.assertEqual(
            reading.records,
            (FeedbackRecord("down", chat_id, message_id, GENERAL_MODEL_ID, created_at, reason),),
        )
        self.assertNotIn(sentinel, repr(reading))

        exported = admin_api.request(
            "GET", "/api/v1/evaluations/feedbacks/all/export"
        )
        self.assertEqual(exported.status, 403)

    def test_rating_sweep_lists_and_deletes_another_accounts_row(self) -> None:
        self._bootstrap_admin()
        chat_id = "fictional-sweep-chat"
        feedback_id, _ = self._post_rating(chat_id, "fictional-sweep-message")
        admin = self.admin_session()
        users = {user.email: user for user in admin.users_all()}
        listed = self._listed_rating(admin, feedback_id)
        self.assertIsNotNone(listed, feedback_id)
        assert listed is not None
        self.assertEqual(listed.id, feedback_id)
        self.assertEqual(listed.user_id, users[EVAL_IDENTITY.email].id)
        self.assertNotEqual(listed.user_id, users[BREAK_GLASS.email].id)
        self.assertIs(type(listed.updated_at), int)
        self.assertEqual(listed.chat_id, chat_id)

        path = owuifeedbackshapes.delete_path(feedback_id)
        deleted = admin.request("DELETE", path)
        self.assertEqual(deleted.status, 200)
        self.assertIs(deleted.body, owuifeedbackshapes.FEEDBACK_DELETE_CONFIRMATION)
        self.assertIsNone(self._listed_rating(admin, feedback_id))
        repeated = admin.request("DELETE", path)
        self.assertFalse(
            repeated.status == 200 and repeated.body is owuifeedbackshapes.FEEDBACK_DELETE_CONFIRMATION,
        )

    def test_rating_sweep_finds_a_deleted_accounts_rating_missing_from_the_listing(self) -> None:
        self._bootstrap_admin()
        admin = self.admin_session()
        existing_ids = {account.id for account in admin.users_all()}
        name = f"fictitious-rater-{uuid.uuid4()}"
        email = f"{name}@example.invalid"
        password = token_secrets.token_urlsafe(24)
        user = admin.add_user(name, email, password, "user")
        self.assertNotIn(user.id, existing_ids)
        self.assertEqual(user.email, email)
        user_path = f"/api/v1/users/{quote(user.id, safe='')}"

        def cleanup_account() -> None:
            if any(account.id == user.id for account in admin.users_all()):
                removed = admin.request("DELETE", user_path)
                self.assertEqual(removed.status, 200)

        self.addCleanup(cleanup_account)
        self.assertEqual(user.role, "user")
        owner = client_factory(token=owuiturn.signin(client_factory, user.email, password))
        message_id = "fictional-departed-message"
        message = {"id": message_id, "role": "assistant", "content": "Fictitious answer."}
        chat = {
            "title": "Fictitious departing rater", "models": [GENERAL_MODEL_ID],
            "history": {"currentId": message_id, "messages": {message_id: message}}, "messages": [message],
        }
        created = owner.request("POST", "/api/v1/chats/new", {"chat": chat})
        self.assertEqual(created.status, 200)
        assert isinstance(created.body, dict)
        chat_id = created.body.get("id")
        assert isinstance(chat_id, str) and owuifeedbackshapes.ID_SHAPE.fullmatch(chat_id)
        chat_path = f"/api/v1/chats/{quote(chat_id, safe='')}"
        feedback_id, _ = self._post_rating(chat_id, message_id, session=owner)
        path = owuifeedbackshapes.delete_path(feedback_id)

        def listing_total() -> int:
            page = admin.request("GET", owuifeedbackshapes.page_path(1))
            self.assertEqual(page.status, 200)
            envelope = owuifeedbackshapes.read_envelope(page.body)
            assert envelope is not None
            return envelope[1]

        def rating_in_ids() -> owuifeedbackshapes.ListedItem | None:
            response = admin.request("GET", owuifeedbackshapes.FEEDBACK_IDS_ROUTE)
            self.assertEqual(response.status, 200)
            rows = owuifeedbackshapes.read_ids(response.body)
            assert rows is not None
            for row in rows:
                item = owuifeedbackshapes.read_listed_item(row)
                if item.id == feedback_id:
                    return item
            return None

        listed = self._listed_rating(admin, feedback_id)
        assert listed is not None
        self.assertEqual(listed.user_id, user.id)
        total = listing_total()
        self.assertIsNotNone(rating_in_ids())
        self.assertEqual(admin.request("GET", chat_path).status, 200)

        removed = admin.request("DELETE", user_path)
        self.assertEqual(removed.status, 200)
        self.assertIsNone(self._listed_rating(admin, feedback_id))
        self.assertEqual(listing_total(), total - 1)
        remaining = rating_in_ids()
        assert remaining is not None
        self.assertEqual(remaining.user_id, user.id)
        self.assertIs(type(remaining.updated_at), int)
        response = admin.request("GET", path)
        self.assertEqual(response.status, 200)
        record = owuifeedbackshapes.read_listed_item(response.body)
        self.assertEqual(record.id, feedback_id)
        self.assertEqual(record.chat_id, chat_id)
        self.assertEqual(record.model_id, GENERAL_MODEL_ID)
        self.assertIn(admin.request("GET", chat_path).status, owuiturn.NOT_FOUND_STATUSES)

        deleted = admin.request("DELETE", path)
        self.assertEqual(deleted.status, 200)
        self.assertIs(deleted.body, owuifeedbackshapes.FEEDBACK_DELETE_CONFIRMATION)
        self.assertIsNone(rating_in_ids())
        self.assertEqual(admin.request("GET", path).status, 404)

    def test_session_reader_stays_off_the_network_after_setting_a_password(self) -> None:
        password_env = {"PGPASSWORD": token_secrets.token_urlsafe(24)}
        session_args = ("-U", "gideon_ro_session", "-d", "gideon", "-X", "-v", "ON_ERROR_STOP=1")
        socket = ("exec", "-T", "postgres", "psql", *session_args)
        set_password = self.stack.compose(
            "exec", "-T", "-e", "PGPASSWORD", "postgres", "psql", *session_args, "-f", "-",
            input=(
                "\\getenv session_password PGPASSWORD\n"
                "ALTER ROLE gideon_ro_session PASSWORD :'session_password';\n"
            ),
            env=password_env,
        )
        self.assertEqual(set_password.returncode, 0, "The session reader could not set its password over the socket.")

        set_validity = self.stack.compose(
            *socket, "-v", "VERBOSITY=sqlstate", "-f", "-",
            input="ALTER ROLE gideon_ro_session VALID UNTIL 'infinity';\n",
        )
        self.assertNotEqual(set_validity.returncode, 0, "The session reader changed its password validity.")
        self.assertIn("42501", set_validity.stderr)

        network = self.stack.compose(
            "exec", "-T", "-e", "PGPASSWORD", "postgres", "sh", "-c",
            'address=$(hostname -i) || exit 1\n'
            'address=${address%% *}\n'
            'case "$address" in ""|127.*|::1) exit 1;; esac\n'
            'export LC_ALL=C\n'
            'exec psql -h "$address" -w "$@"',
            "sh", *session_args, "-f", "-", input="SELECT 1;\n", env=password_env,
        )
        self.assertNotEqual(network.returncode, 0, "The session reader authenticated over the network.")
        self.assertTrue(
            "password authentication failed for user" in network.stderr,
            "The network probe did not reach Postgres password authentication.",
        )

        large_object = self.stack.compose(
            *socket, "-v", "VERBOSITY=sqlstate", "-f", "-", input="SELECT lo_from_bytea(0, 'x');\n",
        )
        self.assertNotEqual(large_object.returncode, 0, "The session reader created a large object.")
        self.assertIn("42501", large_object.stderr)

        read = self.stack.compose(*socket, "-tA", "-f", "-", input="SELECT 1;\n")
        self.assertEqual(read.returncode, 0, read.stderr)
        self.assertEqual(read.stdout.strip(), "1")

        admin_query = (
            "exec", "-T", "postgres", "psql", "-U", "postgres", "-d", "postgres",
            "-X", "-v", "ON_ERROR_STOP=1", "-tA", "-f", "-",
        )
        access = self.stack.compose(
            *admin_query,
            input=(
                "SELECT has_database_privilege('gideon_ro_session', 'openwebui', 'CONNECT'), "
                "has_database_privilege('openwebui', 'openwebui', 'CONNECT');\n"
            ),
        )
        self.assertEqual(access.returncode, 0, access.stderr)
        self.assertEqual(access.stdout.strip(), "f|t")

        again = stores.converge(ContractHost(), self.stack.directory, root=ROOT)
        self.assertEqual(again, stores.ConvergeReport())
        password_state = self.stack.compose(
            *admin_query,
            input=(
                "SELECT rolpassword IS NULL, rolvaliduntil < now() "
                "FROM pg_authid WHERE rolname = 'gideon_ro_session';\n"
            ),
        )
        self.assertEqual(password_state.returncode, 0, password_state.stderr)
        self.assertEqual(password_state.stdout.strip(), "t|t")

    def test_database_access_is_explicit_and_idempotent(self) -> None:
        psql = ("exec", "-T", "postgres", "psql", "-X", "-v", "ON_ERROR_STOP=1")
        admin_query = (*psql, "-U", "postgres", "-d", "postgres", "-tA", "-f", "-")
        # A null ACL would still confer the default PUBLIC privileges.
        public_access = self.stack.compose(
            *admin_query,
            input=(
                "SELECT datname FROM pg_database WHERE datacl IS NULL OR EXISTS ("
                "SELECT 1 FROM unnest(datacl) AS acl(entry) WHERE entry::text LIKE '=%');\n"
            ),
        )
        self.assertEqual(public_access.returncode, 0, public_access.stderr)
        self.assertEqual(public_access.stdout.strip(), "")

        for role, database in (("openwebui", "gideon"), ("gideon_ro_turn", "postgres")):
            with self.subTest(role=role, database=database):
                refused = self.stack.compose(
                    *psql, "-U", role, "-d", database, "-f", "-", input="SELECT 1;\n",
                )
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn(f'permission denied for database "{database}"', refused.stderr)

        # The reader may query GIDEON, while only the worker needs temporary
        # tables for duplicate clustering.
        temporary_table = "BEGIN;\nCREATE TEMPORARY TABLE contract_temp (id int);\nROLLBACK;\n"
        reader = self.stack.compose(
            *psql, "-U", "gideon_ro_turn", "-d", "gideon", "-v", "VERBOSITY=sqlstate", "-f", "-",
            input=temporary_table,
        )
        self.assertNotEqual(reader.returncode, 0)
        self.assertIn("42501", reader.stderr)
        worker = self.stack.compose(
            *psql, "-U", "gideon_worker", "-d", "gideon", "-f", "-", input=temporary_table,
        )
        self.assertEqual(worker.returncode, 0, worker.stderr)

        access_query = "SELECT datname, datacl FROM pg_database ORDER BY datname;\n"
        before = self.stack.compose(*admin_query, input=access_query)
        self.assertEqual(before.returncode, 0, before.stderr)
        again = stores.converge(ContractHost(), self.stack.directory, root=ROOT)
        self.assertEqual(again, stores.ConvergeReport())
        after = self.stack.compose(*admin_query, input=access_query)
        self.assertEqual(after.returncode, 0, after.stderr)
        self.assertEqual(after.stdout, before.stdout)

    def test_store_convergence_is_idempotent_and_the_audit_role_is_insert_only(self) -> None:
        again = stores.converge(ContractHost(), self.stack.directory, root=ROOT)
        self.assertEqual(again, stores.ConvergeReport())
        select = self.stack.compose("exec", "-T", "postgres", "psql", "-U", "gideon_audit", "-d", "gideon", "-tAc", "SELECT count(*) FROM audit_log")
        self.assertNotEqual(select.returncode, 0)
        self.assertIn("permission denied", select.stderr)

    def test_the_banner_list_follows_the_given_set(self) -> None:
        admin = self.admin_session()
        self._assert_banner_list(admin.request("GET", BANNERS_ROUTE), ())

        announcements = (_BANNER,)
        raised = self._bootstrap_banners(announcements)
        self.assertEqual(raised.added_banners, (_BANNER.id,))
        token = client_factory().signin(
            EVAL_IDENTITY.email,
            self.stack.passwords["gideon_eval_password"],
        )
        user = client_factory(token=token)
        self._assert_banner_list(user.request("GET", BANNERS_ROUTE), announcements)
        refused = user.request("POST", BANNERS_ROUTE, {"banners": []})
        self.assertEqual(refused.status, 401, BANNERS_ROUTE)

        hand_added = admin.request(
            "POST", BANNERS_ROUTE, {"banners": [_banner_row(_BANNER), _banner_row(_STRAY_BANNER)]}
        )
        self._assert_banner_list(hand_added, (_BANNER, _STRAY_BANNER))
        removed = self._bootstrap_banners(announcements)
        self.assertEqual(removed.removed_banners, (_STRAY_BANNER.id,))
        self._assert_banner_list(admin.request("GET", BANNERS_ROUTE), announcements)

        edited = replace(_BANNER, text="The moon observatory will close at dawn.")
        posted = admin.request("POST", BANNERS_ROUTE, {"banners": [_banner_row(edited)]})
        self._assert_banner_list(posted, (edited,))
        repaired = self._bootstrap_banners(announcements)
        self.assertEqual(repaired.replaced_banners, (_BANNER.id,))
        self.assertEqual(self._bootstrap_banners(announcements), owui.BootstrapReport())

        admin_key = (self.stack.secrets / "gideon_admin_api_key").read_text().strip()
        admin_api = client_factory(api_key=admin_key)
        self._assert_banner_list(admin_api.request("GET", BANNERS_ROUTE), announcements)
        exported = admin_api.request("GET", "/api/v1/configs/export")
        self.assertEqual(exported.status, 403)

        cleared = self._bootstrap_banners(())
        self.assertEqual(cleared.removed_banners, (_BANNER.id,))
        self._assert_banner_list(admin.request("GET", BANNERS_ROUTE), ())

    def test_user_feature_routes_follow_rendered_policy(self) -> None:
        # Bootstrap the eval identity so this test can run on its own.
        converged = owui.bootstrap(
            ContractHost(), client_factory, self.manifest(), rendered_dir=self.stack.directory
        )
        self.assertTrue(converged.ok, converged)
        token = client_factory().signin(
            EVAL_IDENTITY.email,
            self.stack.passwords["gideon_eval_password"],
        )
        user = client_factory(token=token)
        for path, expected_status in (
            ("/api/v1/notes/", 401),
            ("/api/v1/calendars/", 403),
            (
                "/api/v1/calendars/events?start=2030-01-01T00:00:00Z&end=2030-01-02T00:00:00Z",
                403,
            ),
            ("/api/v1/folders/", 200),
        ):
            with self.subTest(path=path):
                self.assertEqual(user.request("GET", path).status, expected_status)


class FirstBootstrapContract(FrontendContract):
    """Push the manifest first, alone on a stack, then restore and repeat it."""

    def test_hand_added_function_and_model_are_removed_and_restorations_are_idempotent(self) -> None:
        # A first bootstrap's creations and keys show only on a frontend no case has
        # bootstrapped, so this case alone has its class and stack, whatever other names sort first.
        site = load_site(self.stack.site_path).config
        assert site is not None
        users_group_name = group_name(site.auth.ldap.users_group)
        session = self.admin_session()
        created = session.request("POST", "/api/v1/functions/create", HAND_ADDED_FUNCTION)
        self.assertEqual(created.status, 200, created.body)
        stray = session.request("POST", "/api/v1/groups/create", {"name": "stray", "description": "", "permissions": {}})
        self.assertEqual(stray.status, 200, stray.body)

        first = owui.bootstrap(ContractHost(), client_factory, self.manifest(), rendered_dir=self.stack.directory)
        self.assertTrue(first.ok, first.problem)
        self.assertEqual(first.created_groups, (users_group_name, "GIDEON-Admins", SERVICE_GROUP))
        self.assertEqual(first.removed_groups, ("stray",))
        self.assertEqual(first.removed_functions, ("hand_added",))
        self.assertEqual(first.minted, ("gideon_admin_api_key", "gideon_eval_api_key"))
        for name in first.minted:
            self.assertEqual((self.stack.secrets / name).stat().st_mode & 0o777, 0o440)

        admin = client_factory(api_key=(self.stack.secrets / "gideon_admin_api_key").read_text().strip())
        self._assert_manifest_function_state(admin)
        groups = {group.name: group for group in admin.groups()}
        self.assertEqual(set(groups), {users_group_name, "GIDEON-Admins", SERVICE_GROUP})

        def features_of(group: owui.Group) -> Any:
            return group.permissions["features"]

        self.assertTrue(features_of(groups[SERVICE_GROUP])["api_keys"])
        self.assertFalse(features_of(groups[users_group_name])["api_keys"])
        self.assertFalse(features_of(groups["GIDEON-Admins"])["api_keys"])
        users = {user.email: user for user in admin.users_all()}
        self.assertEqual(users[EVAL_IDENTITY.email].role, "user")
        self.assertEqual(admin.group_members(groups[SERVICE_GROUP].id), (users[EVAL_IDENTITY.email].id,))
        admin_id = users[BREAK_GLASS.email].id
        self._assert_manifest_model_state(admin, admin_id, users_group_name)
        both_models = [GENERAL_MODEL_ID, LEGAL_PIPE_ID]
        self._assert_live_model_listing(admin, both_models)

        # The eval key reaches what it is for and nothing administrative.
        eval_client = client_factory(api_key=(self.stack.secrets / "gideon_eval_api_key").read_text().strip())
        self._assert_live_model_listing(eval_client, both_models)
        self.assertIn(eval_client.request("GET", "/api/v1/users/all").status, (401, 403))
        # The admin model-record route remains admin-only.
        self.assertIn(eval_client.request("GET", "/api/v1/models/base").status, (401, 403))
        # The admin key is bound to the allowlist too.
        self.assertEqual(admin.request("GET", "/api/v1/auths/").status, 403)
        users_group = groups[users_group_name]
        self._assert_office_model_access(admin, users_group, groups[SERVICE_GROUP])

        # The admin model editor uses full-column update and create routes; use
        # its session, not the API key, for the hand edits.
        edited_capabilities = dict(GENERAL_CAPABILITIES)
        edited_capabilities["builtin_tools"] = True
        # The update replaces General's params, description, capabilities,
        # grants, and attachment list; the next push must restore each field.
        edited_general = session.request(
            "POST",
            "/api/v1/models/model/update",
            {
                "id": GENERAL_MODEL_ID,
                "base_model_id": None,
                "name": "General",
                "meta": {
                    "description": "hand-edited",
                    "capabilities": edited_capabilities,
                    "suggestion_prompts": [
                        {"title": ["Fictitious", "hand-edit"], "content": "hand-edited"}
                    ],
                    "filterIds": [HAND_ADDED_FUNCTION["id"]],
                },
                "params": {"system": "hand-edited"},
                "access_grants": [],
                "is_active": True,
            },
        )
        self.assertEqual(edited_general.status, 200, edited_general.body)

        legal = self._base_models(admin)[LEGAL_PIPE_ID]
        legal_meta = legal["meta"]
        edited_legal = session.request(
            "POST",
            "/api/v1/models/model/update",
            {
                "id": LEGAL_PIPE_ID,
                "base_model_id": legal["base_model_id"],
                "name": legal["name"],
                "meta": {
                    **legal_meta,
                    "capabilities": {**legal_meta["capabilities"], "file_upload": True, "file_context": True},
                },
                "params": legal["params"],
                "access_grants": [],
                "is_active": legal["is_active"],
            },
        )
        self.assertEqual(edited_legal.status, 200, edited_legal.body)
        edited_row = self._base_models(admin)[LEGAL_PIPE_ID]
        self.assertIs(edited_row["meta"]["capabilities"]["file_upload"], True)
        self.assertIs(edited_row["meta"]["capabilities"]["file_context"], True)
        self.assertEqual(edited_row["access_grants"], [])

        permissions = dict(users_group.permissions)
        chat = permissions["chat"]
        assert isinstance(chat, dict)
        permissions["chat"] = {**chat, "web_upload": True}
        edited_group = session.request(
            "POST",
            f"/api/v1/groups/id/{users_group.id}/update",
            {"name": users_group.name, "description": "", "permissions": permissions},
        )
        self.assertEqual(edited_group.status, 200, edited_group.body)

        old_served_name = engine_served_name()
        self.assertNotEqual(old_served_name, stub_model_id())
        stray = session.request(
            "POST",
            "/api/v1/models/create",
            {
                "id": old_served_name,
                "base_model_id": None,
                "name": "Stray engine row",
                "meta": {},
                "params": {},
            },
        )
        self.assertEqual(stray.status, 200, stray.body)

        second = owui.bootstrap(ContractHost(), client_factory, self.manifest(), rendered_dir=self.stack.directory)
        self.assertTrue(second.ok, second.problem)
        self.assertEqual(second.updated_groups, (users_group_name,))
        self.assertEqual(second.removed_models, (old_served_name,))
        self.assertEqual(second.removed_functions, ())
        self._assert_manifest_function_state(admin)
        self._assert_manifest_model_state(admin, admin_id, users_group_name)

        third = owui.bootstrap(ContractHost(), client_factory, self.manifest(), rendered_dir=self.stack.directory)
        self.assertTrue(third.ok, third.problem)
        self.assertEqual(third, owui.BootstrapReport())
        self._assert_manifest_function_state(admin)
        self._assert_manifest_model_state(admin, admin_id, users_group_name)


class FileStatusContract(FrontendContract):
    """Hold the file status route on a stack of its own."""

    def test_file_status_checks_the_session_and_hides_denied_and_deleted_files(self) -> None:
        key_client = self._bootstrap_admin()
        owner_token = self._users_group_token(key_client, "fictitious-file-owner")
        other = client_factory(token=self._users_group_token(key_client, "fictitious-file-reader"))
        owner, uploaded = self._upload_to_frontend(
            "fictitious.txt", "text/plain", b"Fictitious note.",
            reply={"status": 200, "text": "Fictitious note."}, token=owner_token,
        )
        self._processed_file(owner, uploaded)
        assert isinstance(uploaded.body, dict)
        path = f"/api/v1/files/{quote(uploaded.body['id'], safe='')}"
        status = f"{path}/process/status"
        for reader in (owner, self.admin_session()):
            response = reader.request("GET", status)
            self.assertEqual(response.status, 200)
            assert isinstance(response.body, dict)
            self.assertIsInstance(response.body.get("status"), str)
        self.assertEqual(other.request("GET", status).status, 404)
        self.assertEqual(key_client.request("GET", status).status, 403)
        self.assertEqual(owner.request("DELETE", path).status, 200)
        self.assertEqual(owner.request("GET", status).status, 404)


if __name__ == "__main__":
    unittest.main()
