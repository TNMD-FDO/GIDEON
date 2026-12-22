"""The corpus probe's connection coordinates, rowless read, and exit contract."""

import io
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import psycopg
from test_render_ci import inputs, mapping

from gideon.host.render.ci import ci_compose_document
from gideon.host.render.worker import WORKER_SERVICE_NAME
from gideon.worker import corpuscheck, settings


class CorpusCheck(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        document = ci_compose_document(inputs())
        block = mapping(mapping(document["services"])[WORKER_SERVICE_NAME])
        self.environ = {name: str(value) for name, value in mapping(block["environment"]).items()}
        for name, value in self.environ.items():
            if name.endswith("_FILE"):
                path = Path(directory.name) / Path(value).name
                path.write_text(f"fictitious {path.name}\n", encoding="utf-8")
                self.environ[name] = str(path)
        self.password_file = Path(self.environ[settings.CORPUS_PASSWORD_FILE_ENV])
        self.cursor = MagicMock(spec=psycopg.Cursor)
        self.cursor.__enter__.return_value = self.cursor
        self.connection = Mock(spec=psycopg.Connection)
        self.connection.cursor.return_value = self.cursor
        self.connect = Mock(return_value=self.connection)

    def run_check(self) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = corpuscheck.main(self.connect, self.environ)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_rowless_corpus_read_uses_the_password_at_connection_time(self) -> None:
        real_load = settings.load_settings
        password = "fictitious-rotated-corpus-password"

        def load(environ: dict[str, str]) -> settings.Settings:
            configuration = real_load(environ)
            self.password_file.write_text(password + "\n", encoding="utf-8")
            return configuration

        with patch.object(corpuscheck, "load_settings", side_effect=load) as loader:
            self.assertEqual(self.run_check(), (0, "", ""))
        loader.assert_called_once_with(self.environ)
        self.connect.assert_called_once_with(
            host=self.environ[settings.CORPUS_DATABASE_HOST_ENV],
            port=int(self.environ[settings.CORPUS_DATABASE_PORT_ENV]),
            dbname=self.environ[settings.CORPUS_DATABASE_NAME_ENV],
            user=self.environ[settings.CORPUS_DATABASE_ROLE_ENV],
            password=password,
            connect_timeout=corpuscheck.CONNECT_TIMEOUT,
            autocommit=True,
        )
        self.cursor.execute.assert_called_once_with("SELECT 1 FROM public.documents LIMIT 0")
        self.cursor.fetchone.assert_not_called()
        self.cursor.fetchall.assert_not_called()
        self.connection.close.assert_called_once_with()

    def test_default_connection_uses_the_image_driver(self) -> None:
        with patch.object(corpuscheck.psycopg, "connect", self.connect):
            self.assertEqual(corpuscheck.main(environ=self.environ), 0)
        self.connect.assert_called_once()

    def test_connect_refusals_have_distinct_content_free_exits(self) -> None:
        private = "fictitious server reply containing a password"
        for error, code, message in (
            (psycopg.errors.InvalidPassword(private), corpuscheck.SIGN_IN_REFUSED, "corpus sign-in refused\n"),
            (psycopg.errors.InvalidAuthorizationSpecification(private), corpuscheck.SIGN_IN_REFUSED, "corpus sign-in refused\n"),
            (psycopg.OperationalError(private), corpuscheck.HOST_UNREACHABLE, "corpus host unreachable\n"),
            (psycopg.OperationalError(f'FATAL:  password authentication failed for user "{private}"'),
             corpuscheck.SIGN_IN_REFUSED, "corpus sign-in refused\n"),
            (psycopg.OperationalError(f'FATAL:  role "{private}" does not exist'),
             corpuscheck.SIGN_IN_REFUSED, "corpus sign-in refused\n"),
            (psycopg.OperationalError(f'FATAL:  database "{private}" does not exist'),
             corpuscheck.HOST_UNREACHABLE, "corpus host unreachable\n"),
            (RuntimeError(private), corpuscheck.CHECK_FAILED, "corpus check failed\n"),
        ):
            with self.subTest(error=type(error).__name__):
                self.connect.side_effect = error
                self.assertEqual(self.run_check(), (code, "", message))
                self.connection.cursor.assert_not_called()

    def test_table_refusal_closes_the_connection_without_echoing_the_reply(self) -> None:
        self.cursor.execute.side_effect = psycopg.errors.InsufficientPrivilege("fictitious private table detail")
        self.assertEqual(self.run_check(), (corpuscheck.TABLE_REFUSED, "", "corpus table read refused\n"))
        self.connection.close.assert_called_once_with()
        self.cursor.fetchone.assert_not_called()

    def test_other_sqlstates_and_missing_settings_have_content_free_failures(self) -> None:
        self.cursor.execute.side_effect = psycopg.errors.UndefinedTable("fictitious private database detail")
        self.assertEqual(self.run_check(), (corpuscheck.CHECK_FAILED, "", "corpus check failed\n"))
        self.connection.close.assert_called_once_with()
        self.connect.reset_mock()
        del self.environ[settings.CORPUS_DATABASE_ROLE_ENV]
        self.assertEqual(self.run_check(), (corpuscheck.CHECK_FAILED, "", "corpus check failed\n"))
        self.connect.assert_not_called()
