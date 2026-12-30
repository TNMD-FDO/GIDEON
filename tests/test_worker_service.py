"""Queue worker settings, startup, health, pool, and log contracts."""

import asyncio
import io
import logging
import signal
import tempfile
import threading
import unittest
from collections.abc import Iterator, Mapping
from contextlib import redirect_stderr
from http.server import HTTPServer
from itertools import combinations
from pathlib import Path
from unittest.mock import MagicMock, Mock, call, patch

import procrastinate
from procrastinate.testing import InMemoryConnector

from gideon.worker import app as worker_app
from gideon.worker import binding, dense, health, logs, reconcile, settings, tasks
from gideon.worker.__main__ import (
    REGROUP_CATCH_UP,
    SCHEMA_CONNECT_TIMEOUT,
    SCHEMA_PROBE,
    install_stop_handlers,
    main,
    wait_for_schema,
)


class FakeCursor:
    def __init__(self, row: tuple[bool] | None = None, error: Exception | None = None) -> None:
        self.row = row
        self.error = error
        self.statements: list[str] = []

    def __enter__(self) -> "FakeCursor":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, statement: str) -> None:
        self.statements.append(statement)
        if self.error is not None:
            raise self.error

    def fetchone(self) -> tuple[bool] | None:
        return self.row


class FakeConnection:
    def __init__(self, cursor: FakeCursor) -> None:
        self._cursor = cursor

    def __enter__(self) -> "FakeConnection":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def cursor(self) -> FakeCursor:
        return self._cursor


class NoPauseEvent(threading.Event):
    def __init__(self) -> None:
        super().__init__()
        self.waits = 0

    def wait(self, timeout: float | None = None) -> bool:
        self.waits += 1
        return self.is_set()


class FakeRunApp:
    def __init__(self, events: list[str], failure: Exception | None = None) -> None:
        self.events = events
        self.failure = failure

    def open_async(self) -> "FakeRunApp":
        return self

    async def __aenter__(self) -> "FakeRunApp":
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def run_worker_async(self) -> None:
        self.events.append("run")
        if self.failure is not None:
            raise self.failure


class BrokenEnvironment(Mapping[str, str]):
    def __init__(self, error: Exception) -> None:
        self.error = error

    def __getitem__(self, key: str) -> str:
        raise self.error

    def __iter__(self) -> Iterator[str]:
        return iter(())

    def __len__(self) -> int:
        return 0


class WorkerSettings(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.password_file = Path(self.directory.name) / "password"
        self.password_file.write_text("first-password\n", encoding="utf-8")
        self.corpus_password_file = Path(self.directory.name) / "corpus-password"
        self.corpus_password_file.write_text("fictitious-corpus-password\n", encoding="utf-8")
        self.opensearch_password_file = Path(self.directory.name) / "opensearch-password"
        self.opensearch_password_file.write_text("fictitious-store-password\n", encoding="utf-8")
        self.qdrant_key_file = Path(self.directory.name) / "qdrant-key"
        self.qdrant_key_file.write_text("fictitious-vector-key\n", encoding="utf-8")
        self.embed_key_file = Path(self.directory.name) / "embed-key"
        self.embed_key_file.write_text("fictitious-embed-key\n", encoding="utf-8")
        self.environ = {
            settings.DATABASE_HOST_ENV: "postgres",
            settings.DATABASE_PORT_ENV: "5432",
            settings.DATABASE_NAME_ENV: "gideon",
            settings.DATABASE_ROLE_ENV: "gideon_worker",
            settings.PASSWORD_FILE_ENV: str(self.password_file),
            settings.CORPUS_DATABASE_HOST_ENV: "corpus.example.test",
            settings.CORPUS_DATABASE_PORT_ENV: "6543",
            settings.CORPUS_DATABASE_NAME_ENV: "example-corpus",
            settings.CORPUS_DATABASE_ROLE_ENV: "example-reader",
            settings.CORPUS_PASSWORD_FILE_ENV: str(self.corpus_password_file),
            settings.CONCURRENCY_ENV: "4",
            settings.OPENSEARCH_URL_ENV: "http://opensearch:9200",
            settings.OPENSEARCH_USER_ENV: "example-user",
            settings.OPENSEARCH_PASSWORD_FILE_ENV: str(self.opensearch_password_file),
            settings.QDRANT_URL_ENV: "http://vectors.example.test:6333",
            settings.QDRANT_KEY_FILE_ENV: str(self.qdrant_key_file),
            settings.EMBED_URL_ENV: "http://embed.example.test:8000",
            settings.EMBED_KEY_FILE_ENV: str(self.embed_key_file),
            settings.UPLOAD_STORE_ROOT_ENV: str(Path(self.directory.name) / "uploads"),
            settings.PARSE_SOCKETS_ENV: "/fictitious/second.sock,/fictitious/first.sock",
            settings.PARSE_CLIENT_DIRECTORY_ENV: "/fictitious/client",
        }
        self.embed_environment = {
            settings.EMBED_MODEL_ENV: "Fictitious-embed.v1",
            settings.EMBED_SPACE_ENV: "fictitious-embedding-space",
            settings.EMBED_DIMENSIONS_ENV: "123",
        }

        self.reader_password_file = Path(self.directory.name) / "reader-password"
        self.reader_password_file.write_text("fictional-reader-password\n", encoding="utf-8")
        self.reader_environment = {
            settings.READER_DATABASE_HOST_ENV: "frontend.example.test",
            settings.READER_DATABASE_PORT_ENV: "6544",
            settings.READER_DATABASE_NAME_ENV: "example-frontend",
            settings.READER_DATABASE_ROLE_ENV: "example-frontend-reader",
            settings.READER_PASSWORD_FILE_ENV: str(self.reader_password_file),
        }

    def test_reader_credentials_are_read_for_each_connection(self) -> None:
        loaded = settings.load_settings({**self.environ, **self.reader_environment})
        self.assertTrue(loaded.reader_configured)
        self.assertNotIn("fictional-reader-password", repr(loaded))
        for password in ("fictional-first", "fictional-rotated"):
            self.reader_password_file.write_text(password + "\n", encoding="utf-8")
            self.assertEqual(settings.reader_connection_kwargs(loaded), {
                "host": self.reader_environment[settings.READER_DATABASE_HOST_ENV],
                "port": int(self.reader_environment[settings.READER_DATABASE_PORT_ENV]),
                "dbname": self.reader_environment[settings.READER_DATABASE_NAME_ENV],
                "user": self.reader_environment[settings.READER_DATABASE_ROLE_ENV],
                "password": password,
            })
        self.reader_password_file.unlink()
        with self.assertRaisesRegex(settings.WorkerSettingsError, self.reader_password_file.name):
            settings.reader_connection_kwargs(loaded)

    def test_absent_reader_leaves_the_schedule_off(self) -> None:
        loaded = settings.load_settings(self.environ)
        self.assertFalse(loaded.reader_configured)
        self.assertEqual((
            loaded.reader_database_host, loaded.reader_database_port, loaded.reader_database_name,
            loaded.reader_database_role, loaded.reader_password_file,
        ), (None, None, None, None, None))
        with self.assertRaisesRegex(settings.WorkerSettingsError, "apply"):
            settings.reader_connection_kwargs(loaded)
        key = (reconcile.RECONCILE_TASK, "")
        self.assertNotIn(key, worker_app.build_app(loaded).periodic_registry.periodic_tasks)
        configured = settings.load_settings({**self.environ, **self.reader_environment})
        self.assertEqual(worker_app.build_app(configured).periodic_registry.periodic_tasks[key].cron,
                         reconcile.RECONCILE_CRON)

    def test_reader_refuses_each_partial_set_by_missing_name(self) -> None:
        for count in range(1, len(self.reader_environment)):
            for present in combinations(self.reader_environment, count):
                missing = next(name for name in self.reader_environment if name not in present)
                with self.subTest(present=present), self.assertRaises(settings.WorkerSettingsError) as caught:
                    supplied = {name: self.reader_environment[name] for name in present}
                    settings.load_settings({**self.environ, **supplied})
                self.assertIn(missing, str(caught.exception))
                self.assertIn("apply", str(caught.exception))

    def test_reader_validates_the_port_and_password_at_load(self) -> None:
        values = {**self.environ, **self.reader_environment}
        for port in ("invalid", "0", "65536"):
            with (
                self.subTest(port=port),
                self.assertRaisesRegex(settings.WorkerSettingsError, settings.READER_DATABASE_PORT_ENV),
            ):
                settings.load_settings({**values, settings.READER_DATABASE_PORT_ENV: port})
        self.reader_password_file.write_text("  \n", encoding="utf-8")
        with self.assertRaisesRegex(settings.WorkerSettingsError, self.reader_password_file.name):
            settings.load_settings(values)

    def test_embed_identity_is_optional_as_a_set(self) -> None:
        loaded = settings.load_settings(self.environ)
        self.assertEqual((loaded.embed_model, loaded.embed_space, loaded.embed_dimensions), (None, None, None))
        for dimensions in (1, int(self.embed_environment[settings.EMBED_DIMENSIONS_ENV]), dense.DIMENSIONS_MAX):
            with self.subTest(dimensions=dimensions):
                loaded = settings.load_settings({
                    **self.environ, **self.embed_environment, settings.EMBED_DIMENSIONS_ENV: str(dimensions),
                })
                self.assertEqual(loaded.embed_model, self.embed_environment[settings.EMBED_MODEL_ENV])
                self.assertEqual(loaded.embed_space, self.embed_environment[settings.EMBED_SPACE_ENV])
                self.assertEqual(loaded.embed_dimensions, dimensions)

    def test_serving_ceiling_is_optional_and_positive_when_present(self) -> None:
        self.assertIsNone(settings.load_settings(self.environ).serving_ceiling_chunks)
        for value in ("1", "12345"):
            with self.subTest(value=value):
                loaded = settings.load_settings({
                    **self.environ, settings.SERVING_CEILING_CHUNKS_ENV: value,
                })
                self.assertEqual(loaded.serving_ceiling_chunks, int(value))
        for value in ("", " ", "0", "-1", "1.5", "fictitious"):
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(settings.WorkerSettingsError, settings.SERVING_CEILING_CHUNKS_ENV),
            ):
                settings.load_settings({**self.environ, settings.SERVING_CEILING_CHUNKS_ENV: value})

    def test_embed_identity_refuses_every_partial_set(self) -> None:
        for count in (1, 2):
            for present in combinations(self.embed_environment, count):
                missing = next(name for name in self.embed_environment if name not in present)
                with self.subTest(present=present), self.assertRaisesRegex(settings.WorkerSettingsError, missing):
                    settings.load_settings({**self.environ, **{name: self.embed_environment[name] for name in present}})

    def test_embed_identity_refuses_invalid_values_by_name(self) -> None:
        for name, invalid in (
            (settings.EMBED_MODEL_ENV, ("", " ", "fictitious/model", " fictitious", "x" * 65)),
            (settings.EMBED_SPACE_ENV, ("", " ", "Uppercase", "fictitious--space", "fictitious_space", "space-", "space\n")),
            (settings.EMBED_DIMENSIONS_ENV, ("", " ", "bad", "0", "-1", "1.5", str(dense.DIMENSIONS_MAX + 1))),
        ):
            for value in invalid:
                with self.subTest(name=name, value=value), self.assertRaisesRegex(settings.WorkerSettingsError, name) as raised:
                    settings.load_settings({**self.environ, **self.embed_environment, name: value})
                self.assertIn("Fix:", str(raised.exception))

    def test_each_missing_or_empty_variable_names_itself(self) -> None:
        for name in self.environ:
            for value in (None, "", " "):
                with self.subTest(name=name, value=value):
                    environ = dict(self.environ)
                    if value is None:
                        environ.pop(name)
                    else:
                        environ[name] = value
                    with self.assertRaisesRegex(settings.WorkerSettingsError, name) as raised:
                        settings.load_settings(environ)
                    self.assertIn("Fix:", str(raised.exception))
                    self.assertIn("apply", str(raised.exception))

    def test_port_and_concurrency_refuse_invalid_numbers(self) -> None:
        for name, value in (
            (settings.DATABASE_PORT_ENV, "0"),
            (settings.DATABASE_PORT_ENV, "65536"),
            (settings.DATABASE_PORT_ENV, "bad"),
            (settings.CORPUS_DATABASE_PORT_ENV, "0"),
            (settings.CORPUS_DATABASE_PORT_ENV, "-1"),
            (settings.CORPUS_DATABASE_PORT_ENV, "65536"),
            (settings.CORPUS_DATABASE_PORT_ENV, "bad"),
            (settings.CONCURRENCY_ENV, "0"),
            (settings.CONCURRENCY_ENV, "bad"),
        ):
            with (
                self.subTest(name=name, value=value),
                self.assertRaisesRegex(ValueError, name),
            ):
                settings.load_settings({**self.environ, name: value})

    def test_missing_and_empty_password_files_name_the_path(self) -> None:
        self.password_file.unlink()
        with self.assertRaisesRegex(ValueError, str(self.password_file)):
            settings.load_settings(self.environ)
        self.password_file.write_text(" \n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, str(self.password_file)):
            settings.load_settings(self.environ)

    def test_upload_store_root_must_be_absolute(self) -> None:
        loaded = settings.load_settings(self.environ)
        self.assertEqual(loaded.upload_store_root, Path(self.environ[settings.UPLOAD_STORE_ROOT_ENV]))
        with self.assertRaisesRegex(settings.WorkerSettingsError, settings.UPLOAD_STORE_ROOT_ENV) as raised:
            settings.load_settings({**self.environ, settings.UPLOAD_STORE_ROOT_ENV: "relative/uploads"})
        self.assertIn("apply", str(raised.exception))

    def test_parse_settings_keep_the_rendered_socket_order(self) -> None:
        loaded = settings.load_settings(self.environ)
        self.assertEqual(loaded.parse_sockets, (
            Path("/fictitious/second.sock"), Path("/fictitious/first.sock"),
        ))
        self.assertEqual(loaded.parse_client_directory, Path("/fictitious/client"))

    def test_parse_paths_refuse_invalid_values_without_echoing_them(self) -> None:
        for name, value in (
            (settings.PARSE_SOCKETS_ENV, "fictitious-relative.sock"),
            (settings.PARSE_SOCKETS_ENV, "/fictitious/first.sock,fictitious-relative.sock"),
            (settings.PARSE_SOCKETS_ENV, "/fictitious/first.sock, ,/fictitious/second.sock"),
            (settings.PARSE_SOCKETS_ENV, ","),
            (settings.PARSE_SOCKETS_ENV, "/fictitious/first.sock,/fictitious/first.sock"),
            (settings.PARSE_SOCKETS_ENV, "/fictitious/first.sock,/fictitious/./first.sock"),
            (settings.PARSE_CLIENT_DIRECTORY_ENV, "fictitious-relative-client"),
        ):
            with (
                self.subTest(name=name, value=value),
                self.assertRaisesRegex(settings.WorkerSettingsError, name) as raised,
            ):
                settings.load_settings({**self.environ, name: value})
            message = str(raised.exception)
            self.assertIn("Fix: rerun sudo python3 -m gideon apply.", message)
            self.assertNotIn("fictitious", message)

    def test_settings_keep_only_the_password_path(self) -> None:
        loaded = settings.load_settings(self.environ)
        self.assertEqual(loaded.password_file, self.password_file)
        self.assertNotIn("first-password", repr(loaded))
        self.assertEqual(loaded.opensearch_url, self.environ[settings.OPENSEARCH_URL_ENV])
        self.assertEqual(loaded.opensearch_user, self.environ[settings.OPENSEARCH_USER_ENV])
        self.assertEqual(loaded.opensearch_password_file, self.opensearch_password_file)
        self.assertNotIn("fictitious-store-password", repr(loaded))
        self.assertEqual(loaded.qdrant_url, self.environ[settings.QDRANT_URL_ENV])
        self.assertEqual(loaded.qdrant_key_file, self.qdrant_key_file)
        self.assertEqual(loaded.embed_url, self.environ[settings.EMBED_URL_ENV])
        self.assertEqual(loaded.embed_key_file, self.embed_key_file)
        self.assertNotIn("fictitious-vector-key", repr(loaded))
        self.assertNotIn("fictitious-embed-key", repr(loaded))

    def test_corpus_connections_use_their_coordinates_and_read_rotated_credentials(self) -> None:
        """A sibling reads the corpus without its queue credential."""

        loaded = settings.load_settings(self.environ)
        self.assertEqual(loaded.corpus_password_file, self.corpus_password_file)
        expected = {
            "host": self.environ[settings.CORPUS_DATABASE_HOST_ENV],
            "port": int(self.environ[settings.CORPUS_DATABASE_PORT_ENV]),
            "dbname": self.environ[settings.CORPUS_DATABASE_NAME_ENV],
            "user": self.environ[settings.CORPUS_DATABASE_ROLE_ENV],
            "password": "fictitious-corpus-password",
        }
        self.assertEqual(settings.corpus_connection_kwargs(loaded), expected)
        self.corpus_password_file.write_text("fictitious-rotated-corpus-password\n", encoding="utf-8")
        self.assertEqual(
            settings.corpus_connection_kwargs(loaded),
            {**expected, "password": "fictitious-rotated-corpus-password"},
        )
        self.assertEqual(settings.connection_kwargs(loaded)["password"], "first-password")
        for password in (expected["password"], "fictitious-rotated-corpus-password"):
            self.assertNotIn(password, repr(loaded))

    def test_corpus_credential_failures_refuse_at_load_and_per_connection(self) -> None:
        """An unreadable corpus secret refuses with a safe fix."""

        loaded = settings.load_settings(self.environ)
        for content in (None, b"", b" \n", b"\xff"):
            with self.subTest(content=content):
                if content is None:
                    self.corpus_password_file.unlink()
                else:
                    self.corpus_password_file.write_bytes(content)
                for operation in (
                    lambda: settings.load_settings(self.environ),
                    lambda: settings.corpus_connection_kwargs(loaded),
                ):
                    with self.assertRaises(settings.WorkerSettingsError) as raised:
                        operation()
                    message = str(raised.exception)
                    self.assertIn(str(self.corpus_password_file), message)
                    self.assertIn("Fix:", message)
                    self.assertIn("apply", message)
        self.corpus_password_file.write_text("fictitious-restored-corpus-password", encoding="utf-8")
        original_read = Path.read_text

        def deny_corpus(path: Path, *, encoding: str = "utf-8") -> str:
            if path == self.corpus_password_file:
                raise PermissionError("FICTITIOUS_PRIVATE_CREDENTIAL_DETAIL")
            return original_read(path, encoding=encoding)

        with patch.object(Path, "read_text", autospec=True, side_effect=deny_corpus):
            for operation in (
                lambda: settings.load_settings(self.environ),
                lambda: settings.corpus_connection_kwargs(loaded),
            ):
                with self.assertRaises(settings.WorkerSettingsError) as raised:
                    operation()
                self.assertIn(str(self.corpus_password_file), str(raised.exception))
                self.assertIn("Fix:", str(raised.exception))
                self.assertNotIn("FICTITIOUS_PRIVATE_CREDENTIAL_DETAIL", str(raised.exception))

    def test_store_url_refuses_invalid_forms_without_echoing_values(self) -> None:
        for name in (settings.OPENSEARCH_URL_ENV, settings.QDRANT_URL_ENV, settings.EMBED_URL_ENV):
            for value in (
                "https://example.test:9200", "http://example.test", "http://:9200",
                "http://example.test:0", "http://example.test:65536", "http://example.test:bad",
                "http://[invalid:9200", "http://example.test:9200/extra",
                "http://example.test:9200?query=private-sentinel", "http://example.test:9200#private-sentinel",
                "http://private-sentinel:password@example.test:9200", "http://example .test:9200",
            ):
                with self.subTest(name=name, value=value), self.assertRaises(settings.WorkerSettingsError) as raised:
                    settings.load_settings({**self.environ, name: value})
                message = str(raised.exception)
                self.assertIn(name, message)
                self.assertIn("Fix:", message)
                self.assertIn("apply", message)
                self.assertNotIn("private-sentinel", message)

    def test_store_url_accepts_hostnames_and_ipv6_with_explicit_ports(self) -> None:
        for name, field in (
            (settings.OPENSEARCH_URL_ENV, "opensearch_url"),
            (settings.QDRANT_URL_ENV, "qdrant_url"),
            (settings.EMBED_URL_ENV, "embed_url"),
        ):
            for value in ("http://store.example.test:9200", "http://[::1]:9200", "http://store.example.test:9200/"):
                with self.subTest(name=name, value=value):
                    loaded = settings.load_settings({**self.environ, name: value})
                    self.assertEqual(getattr(loaded, field), value)

    def test_store_password_is_read_once_at_load_and_for_each_new_client(self) -> None:
        with patch.object(settings, "read_password", wraps=settings.read_password) as read:
            loaded = settings.load_settings(self.environ)
            self.assertEqual(read.call_args_list, [
                call(self.password_file), call(self.corpus_password_file),
                call(self.opensearch_password_file),
                call(self.qdrant_key_file), call(self.embed_key_file),
            ])
        self.assertEqual(settings.opensearch_auth(loaded), (loaded.opensearch_user, "fictitious-store-password"))
        self.opensearch_password_file.write_text("fictitious-rotated-store-password\n", encoding="utf-8")
        self.assertEqual(settings.opensearch_auth(loaded), (loaded.opensearch_user, "fictitious-rotated-store-password"))
        self.assertNotIn("fictitious-rotated-store-password", repr(loaded))

    def test_store_password_missing_empty_or_unreadable_refuses(self) -> None:
        for content in (b"", b" \n", b"\xff"):
            with self.subTest(content=content):
                self.opensearch_password_file.write_bytes(content)
                with self.assertRaisesRegex(settings.WorkerSettingsError, str(self.opensearch_password_file)):
                    settings.load_settings(self.environ)
        self.opensearch_password_file.unlink()
        with self.assertRaisesRegex(settings.WorkerSettingsError, str(self.opensearch_password_file)):
            settings.load_settings(self.environ)
        with patch.object(Path, "read_text", side_effect=PermissionError("private-sentinel")), self.assertRaises(settings.WorkerSettingsError) as raised:
            settings.read_password(self.opensearch_password_file)
        self.assertIn(str(self.opensearch_password_file), str(raised.exception))
        self.assertNotIn("private-sentinel", str(raised.exception))

    def test_new_client_refuses_if_rotated_store_password_is_unreadable(self) -> None:
        loaded = settings.load_settings(self.environ)
        self.opensearch_password_file.unlink()
        with self.assertRaisesRegex(settings.WorkerSettingsError, str(self.opensearch_password_file)):
            settings.opensearch_auth(loaded)

    def test_keys_are_read_for_each_new_client_without_retaining_values(self) -> None:
        loaded = settings.load_settings(self.environ)
        for path, reader in (
            (self.qdrant_key_file, settings.qdrant_key),
            (self.embed_key_file, settings.embed_key),
        ):
            with self.subTest(path=path):
                self.assertEqual(reader(loaded), path.read_text(encoding="utf-8").strip())
                path.write_text("fictitious-rotated-key\n", encoding="utf-8")
                self.assertEqual(reader(loaded), "fictitious-rotated-key")
                self.assertNotIn("fictitious-rotated-key", repr(loaded))

    def test_key_files_refuse_at_load_and_when_a_new_client_reads_them(self) -> None:
        loaded = settings.load_settings(self.environ)
        for path, reader in (
            (self.qdrant_key_file, settings.qdrant_key),
            (self.embed_key_file, settings.embed_key),
        ):
            for content in (None, b"", b" \n", b"\xff"):
                with self.subTest(path=path, content=content):
                    if content is None:
                        path.unlink()
                    else:
                        path.write_bytes(content)
                    for at_load in (True, False):
                        with self.assertRaises(settings.WorkerSettingsError) as raised:
                            if at_load:
                                settings.load_settings(self.environ)
                            else:
                                reader(loaded)
                        self.assertIn(str(path), str(raised.exception))
                        self.assertIn("apply", str(raised.exception))
            path.write_text("fictitious-restored-key\n", encoding="utf-8")
            with patch.object(Path, "read_text", side_effect=PermissionError("private-sentinel")), self.assertRaises(settings.WorkerSettingsError) as raised:
                reader(loaded)
            self.assertIn(str(path), str(raised.exception))
            self.assertIn("apply", str(raised.exception))
            self.assertNotIn("private-sentinel", str(raised.exception))

    def test_wait_retries_connection_then_probe_and_reports_ready(self) -> None:
        loaded = settings.load_settings(self.environ)
        cursor = FakeCursor()
        calls: list[dict[str, object]] = []

        def connect(**kwargs: object) -> FakeConnection:
            calls.append(kwargs)
            if len(calls) == 1:
                raise ConnectionError("connection text must stay out of logs")
            if len(calls) == 2:
                return FakeConnection(FakeCursor(error=LookupError("schema absent")))
            return FakeConnection(cursor)

        stop = NoPauseEvent()
        self.assertTrue(wait_for_schema(loaded, stop, connect))
        self.assertEqual(len(calls), 3)
        self.assertEqual(stop.waits, 2)
        self.assertEqual(cursor.statements, [SCHEMA_PROBE])
        self.assertEqual(SCHEMA_PROBE, "SELECT 'public.matter_regroup_ask(text)'::regprocedure FROM procrastinate_jobs LIMIT 0")
        self.assertTrue(all(call["password"] == "first-password" for call in calls))

    def test_sigterm_ends_the_schema_wait_cleanly(self) -> None:
        stop = threading.Event()
        previous = {
            signum: signal.getsignal(signum)
            for signum in (signal.SIGTERM, signal.SIGINT)
        }
        try:
            install_stop_handlers(stop)
            handler = signal.getsignal(signal.SIGTERM)
            self.assertTrue(callable(handler))
            assert callable(handler)
            calls = 0

            def connect(**_kwargs: object) -> FakeConnection:
                nonlocal calls
                calls += 1
                handler(signal.SIGTERM, None)
                raise ConnectionError("database unavailable")

            self.assertFalse(
                wait_for_schema(settings.load_settings(self.environ), stop, connect)
            )
            self.assertEqual(calls, 1)
        finally:
            for signum, previous_handler in previous.items():
                signal.signal(signum, previous_handler)

    def test_health_exit_codes_and_content_free_failures(self) -> None:
        for row, failure, expected in (
            ((True,), None, (0, "")),
            ((False,), None, (1, "WorkerHeartbeatStale\n")),
            (None, None, (1, "WorkerNotRegistered\n")),
            (None, ConnectionError("private connection detail"), (1, "ConnectionError\n")),
        ):
            with self.subTest(row=row, failure=failure):
                output = io.StringIO()
                cursor = FakeCursor(row=row)

                def connect(
                    *, current_failure: Exception | None = failure,
                    current_cursor: FakeCursor = cursor,
                    **_kwargs: object,
                ) -> FakeConnection:
                    if current_failure is not None:
                        raise current_failure
                    return FakeConnection(current_cursor)

                with redirect_stderr(output):
                    code = health.main(connect, self.environ)
                self.assertEqual((code, output.getvalue()), expected)
                self.assertNotIn("private", output.getvalue())
                if failure is None:
                    self.assertEqual(cursor.statements, [health.HEARTBEAT_QUERY])

    def test_application_options_pool_size_and_password_refresh(self) -> None:
        loaded = settings.load_settings(self.environ)
        app = worker_app.build_app(loaded)
        self.assertIsInstance(app, procrastinate.App)
        self.assertEqual(app.import_paths, [])
        self.assertIn("gideon.worker.tasks.retry_stalled_jobs", app.tasks)
        self.assertEqual(
            app.worker_defaults,
            {
                "queues": None,
                "concurrency": loaded.concurrency,
                "wait": True,
                "listen_notify": True,
                "delete_jobs": "never",
                "update_heartbeat_interval": 10.0,
                "stalled_worker_timeout": 30.0,
                "shutdown_graceful_timeout": None,
            },
            "Fix: state every worker option explicitly when constructing the app.",
        )
        connector = app.connector
        self.assertIsInstance(connector, procrastinate.PsycopgConnector)
        assert isinstance(connector, procrastinate.PsycopgConnector)
        self.assertEqual(connector._pool_args["min_size"], loaded.concurrency + 1)
        self.assertEqual(connector._pool_args["max_size"], loaded.concurrency + 1)
        kwargs = connector._pool_args["kwargs"]
        self.assertTrue(callable(kwargs))
        assert callable(kwargs)
        self.assertEqual(kwargs()["password"], "first-password")
        self.password_file.write_text("rotated-password\n", encoding="utf-8")
        self.assertEqual(
            kwargs()["password"], "rotated-password",
            "Fix: resolve the mounted password for every new pool connection.",
        )

    def test_startup_prints_settings_refusal_and_other_exception_class(self) -> None:
        root = logging.getLogger()
        handlers, level = root.handlers[:], root.level
        try:
            for environ, expected in (
                ({**self.environ, settings.DATABASE_PORT_ENV: "bad"},
                 settings.DATABASE_PORT_ENV),
                ({**self.environ, settings.PASSWORD_FILE_ENV: str(self.password_file)},
                 str(self.password_file)),
                (BrokenEnvironment(ValueError("private environment detail")), "ValueError"),
                (BrokenEnvironment(RuntimeError("private environment detail")), "RuntimeError"),
            ):
                with self.subTest(expected=expected):
                    if expected == str(self.password_file):
                        self.password_file.unlink()
                    output = io.StringIO()
                    with redirect_stderr(output):
                        code = main(environ)
                    self.assertEqual(code, 1)
                    self.assertIn(expected, output.getvalue())
                    if expected in ("ValueError", "RuntimeError"):
                        self.assertNotIn("private environment detail", output.getvalue())
                    else:
                        self.assertIn("Fix:", output.getvalue())
                    self.assertNotIn("first-password", output.getvalue())
        finally:
            root.handlers[:] = handlers
            root.setLevel(level)

    def _run_main_case(
        self, failure: Exception | None, environ: Mapping[str, str] | None = None,
        *, ready: bool = True, connection_error: Exception | None = None, execute_error: Exception | None = None,
    ) -> tuple[list[str], int, str]:
        events: list[str] = []
        server = Mock(spec=HTTPServer)
        server.shutdown.side_effect = lambda: events.append("stop")
        server.server_close.side_effect = lambda: events.append("close")

        def wait(*_args: object) -> bool:
            events.append("wait")
            return ready

        connection = MagicMock()
        connection.__enter__.return_value = connection
        connection.execute.return_value.rowcount = 2
        connection.execute.side_effect = execute_error

        def connect(**kwargs: object) -> MagicMock:
            events.append("ask")
            if connection_error:
                raise connection_error
            return connection

        def finish(error: object, *_args: object) -> None:
            # Psycopg commits on a clean context exit and rolls back on an exception.
            events.append("commit" if error is None else "rollback")

        connection.__exit__.side_effect = finish

        def listen(_settings: settings.Settings) -> HTTPServer:
            events.append("listen")
            return server

        def build(_settings: settings.Settings) -> FakeRunApp:
            events.append("build")
            return FakeRunApp(events, failure)

        output = io.StringIO()
        with (
            patch("gideon.worker.__main__.install_handler"),
            patch("gideon.worker.__main__.install_stop_handlers"),
            patch("gideon.worker.__main__.wait_for_schema", side_effect=wait),
            patch("gideon.worker.__main__.psycopg.connect", side_effect=connect) as opened,
            patch("gideon.worker.__main__.build_app", side_effect=build),
            redirect_stderr(output),
        ):
            code = main(self.environ if environ is None else environ, server_factory=listen)
        if ready:
            loaded = settings.load_settings(self.environ if environ is None else environ)
            opened.assert_called_once_with(**settings.connection_kwargs(loaded), connect_timeout=SCHEMA_CONNECT_TIMEOUT)
            if connection_error is None:
                connection.execute.assert_called_once_with(REGROUP_CATCH_UP)
        else:
            opened.assert_not_called()
        return events, code, output.getvalue()

    def test_startup_names_apply_only_when_the_reader_is_absent(self) -> None:
        with self.assertLogs("gideon.worker.__main__", level="INFO") as captured:
            _, code, _ = self._run_main_case(None)
        self.assertEqual(code, 0)
        self.assertEqual(len(captured.output), 2)
        self.assertIn("reconcile is not scheduled", captured.output[0])
        self.assertIn("apply", captured.output[0])
        with self.assertLogs("gideon.worker.__main__", level="INFO") as captured:
            _, code, _ = self._run_main_case(None, {**self.environ, **self.reader_environment})
        self.assertEqual(code, 0)
        self.assertEqual([record.getMessage() for record in captured.records], ["Regroup tenants=2"])

    def test_startup_asks_once_per_tenant_with_indexed_documents(self) -> None:
        self.assertEqual(REGROUP_CATCH_UP, (
            "SELECT public.matter_regroup_ask(kb_id) FROM ("
            f"SELECT DISTINCT kb_id FROM public.kb_documents WHERE state = '{binding.BINDING_STATES[1]}'"
            ") AS tenants"
        ))

    def test_failed_ask_logs_only_its_class_and_the_worker_runs(self) -> None:
        for opening, executing, expected in (
            (ConnectionError("invented-tenant"), None, ["wait", "ask"]),
            (None, LookupError("invented-tenant"), ["wait", "ask", "rollback"]),
        ):
            with self.subTest(events=expected), self.assertLogs("gideon.worker.__main__", level="INFO") as captured:
                events, code, output = self._run_main_case(
                    None, {**self.environ, **self.reader_environment}, connection_error=opening, execute_error=executing,
                )
                self.assertEqual((code, output), (0, ""))
                self.assertEqual(events, expected + ["listen", "build", "run", "stop", "close"])
                self.assertEqual([record.getMessage() for record in captured.records], [f"Regroup catch-up failed: {type(opening or executing).__name__}"])
                self.assertNotIn("invented-tenant", "".join(captured.output))

    def test_stopped_schema_wait_skips_regroup_and_exits(self) -> None:
        self.assertEqual(self._run_main_case(None, ready=False), (["wait"], 0, ""))

    def test_main_starts_listener_after_wait_and_stops_after_run(self) -> None:
        for failure in (None, RuntimeError("private run detail")):
            with self.subTest(failure=failure):
                events, code, output = self._run_main_case(failure)
                self.assertEqual(events, ["wait", "ask", "commit", "listen", "build", "run", "stop", "close"])
                self.assertEqual(code, 0 if failure is None else 1)
                if failure is None:
                    self.assertEqual(output, "")
                else:
                    self.assertIn("RuntimeError", output)
                    self.assertNotIn("private run detail", output)

    def test_listener_bind_failure_refuses_before_building_app(self) -> None:
        events: list[str] = []

        def wait(*_args: object) -> bool:
            events.append("wait")
            return True

        def listen(_settings: settings.Settings) -> HTTPServer:
            events.append("listen")
            raise OSError("private bind detail")

        output = io.StringIO()
        with (
            patch("gideon.worker.__main__.install_handler"),
            patch("gideon.worker.__main__.install_stop_handlers"),
            patch("gideon.worker.__main__.wait_for_schema", side_effect=wait),
            patch("gideon.worker.__main__.ask_for_regroup"),
            patch("gideon.worker.__main__.build_app") as build,
            redirect_stderr(output),
        ):
            code = main(self.environ, server_factory=listen)
        self.assertEqual(code, 1)
        self.assertEqual(events, ["wait", "listen"])
        build.assert_not_called()
        self.assertIn("worker failed: OSError.", output.getvalue())
        self.assertNotIn("private bind detail", output.getvalue())

    def test_log_handler_removes_values_and_retains_safe_fields(self) -> None:
        output = io.StringIO()
        root = logging.getLogger()
        handlers, level = root.handlers[:], root.level
        try:
            logs.install_handler(output)
            logger = logging.getLogger("procrastinate.worker")
            logger.error(
                "arguments=%s",
                "ARG_SENTINEL",
                extra={
                    "action": "job_error",
                    "job": {
                        "id": 17,
                        "task_name": "gideon.worker.tasks.retry_stalled_jobs",
                        "queue": "maintenance",
                        "result": "RESULT_SENTINEL",
                    },
                    "result": "RESULT_SENTINEL",
                },
                exc_info=(ValueError, ValueError("EXCEPTION_SENTINEL"), None),
            )
        finally:
            root.handlers[:] = handlers
            root.setLevel(level)
        text = output.getvalue()
        for sentinel in ("ARG_SENTINEL", "RESULT_SENTINEL", "EXCEPTION_SENTINEL"):
            self.assertNotIn(
                sentinel, text,
                "Fix: rewrite queue records on the stream handler before formatting.",
            )
        for value in ("job_id=17", "retry_stalled_jobs", "ValueError"):
            self.assertIn(value, text)

    def test_log_handler_takes_the_queues_false_exc_info(self) -> None:
        output = io.StringIO()
        root = logging.getLogger()
        handlers, level = root.handlers[:], root.level
        try:
            logs.install_handler(output)
            logging.getLogger("procrastinate.worker").log(
                logging.INFO,
                "Job succeeded",
                extra={"action": "job_success", "job": {"id": 3}},
                exc_info=False,
            )
        finally:
            root.handlers[:] = handlers
            root.setLevel(level)
        self.assertIn("action=job_success job_id=3", output.getvalue())

    def test_handler_drops_http_and_citation_loggers_at_every_level(self) -> None:
        output = io.StringIO()
        root = logging.getLogger()
        handlers, level = root.handlers[:], root.level
        try:
            handler = logs.install_handler(output)
            for name in (
                "httpx", "httpx._client", "httpcore", "httpcore.connection",
                "eyecite", "eyecite.find", "reporters_db", "reporters_db.data",
                "courts_db", "courts_db.data",
            ):
                for severity in (logging.DEBUG, logging.INFO, logging.WARNING, logging.ERROR):
                    record = logging.LogRecord(name, severity, __file__, 1,
                                               "SECRET_URL_SENTINEL", (), None)
                    self.assertFalse(handler.filter(record))
                    handler.handle(record)
            logging.getLogger("gideon.worker.fetch").info("safe fetch event")
        finally:
            root.handlers[:] = handlers
            root.setLevel(level)
        self.assertNotIn("SECRET_URL_SENTINEL", output.getvalue())
        self.assertIn("safe fetch event", output.getvalue())

    def test_a_job_finishes_through_the_installed_handler(self) -> None:
        output = io.StringIO()
        root = logging.getLogger()
        handlers, level = root.handlers[:], root.level
        connector = InMemoryConnector()
        app = procrastinate.App(connector=connector)
        tasks.register_tasks(app)

        async def exercise() -> int:
            async with app.open_async():
                job_id = await app.configure_task(tasks.VERIFY_TASK).defer_async()
                await app.run_worker_async(wait=False, listen_notify=False)
            return job_id

        try:
            logs.install_handler(output)
            job_id = asyncio.run(exercise())
        finally:
            root.handlers[:] = handlers
            root.setLevel(level)
        self.assertEqual(
            connector.jobs[job_id]["status"], "succeeded",
            "Fix: a log filter must never raise inside the queue's job path.",
        )
        self.assertIn(f"job_id={job_id}", output.getvalue())
        self.assertNotIn("Traceback", output.getvalue())


if __name__ == "__main__":
    unittest.main()
