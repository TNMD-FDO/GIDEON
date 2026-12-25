"""Environment and secret-file settings for the queue worker."""

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

import gideon.host.cas

DATABASE_HOST_ENV: Final = "GIDEON_WORKER_DB_HOST"
DATABASE_PORT_ENV: Final = "GIDEON_WORKER_DB_PORT"
DATABASE_NAME_ENV: Final = "GIDEON_WORKER_DB_NAME"
DATABASE_ROLE_ENV: Final = "GIDEON_WORKER_DB_ROLE"
PASSWORD_FILE_ENV: Final = "GIDEON_WORKER_PASSWORD_FILE"
CORPUS_DATABASE_HOST_ENV: Final = "GIDEON_WORKER_CORPUS_DB_HOST"
CORPUS_DATABASE_PORT_ENV: Final = "GIDEON_WORKER_CORPUS_DB_PORT"
CORPUS_DATABASE_NAME_ENV: Final = "GIDEON_WORKER_CORPUS_DB_NAME"
CORPUS_DATABASE_ROLE_ENV: Final = "GIDEON_WORKER_CORPUS_DB_ROLE"
CORPUS_PASSWORD_FILE_ENV: Final = "GIDEON_WORKER_CORPUS_PASSWORD_FILE"
READER_DATABASE_HOST_ENV: Final = "GIDEON_WORKER_READER_DB_HOST"
READER_DATABASE_PORT_ENV: Final = "GIDEON_WORKER_READER_DB_PORT"
READER_DATABASE_NAME_ENV: Final = "GIDEON_WORKER_READER_DB_NAME"
READER_DATABASE_ROLE_ENV: Final = "GIDEON_WORKER_READER_DB_ROLE"
READER_PASSWORD_FILE_ENV: Final = "GIDEON_WORKER_READER_PASSWORD_FILE"
CONCURRENCY_ENV: Final = "GIDEON_WORKER_CONCURRENCY"
OPENSEARCH_URL_ENV: Final = "GIDEON_WORKER_OPENSEARCH_URL"
OPENSEARCH_USER_ENV: Final = "GIDEON_WORKER_OPENSEARCH_USER"
OPENSEARCH_PASSWORD_FILE_ENV: Final = "GIDEON_WORKER_OPENSEARCH_PASSWORD_FILE"
QDRANT_URL_ENV: Final = "GIDEON_WORKER_QDRANT_URL"
QDRANT_KEY_FILE_ENV: Final = "GIDEON_WORKER_QDRANT_KEY_FILE"
SERVING_CEILING_CHUNKS_ENV: Final = "GIDEON_WORKER_SERVING_CEILING_CHUNKS"
EMBED_URL_ENV: Final = "GIDEON_WORKER_EMBED_URL"
EMBED_MODEL_ENV: Final = "GIDEON_WORKER_EMBED_MODEL"
EMBED_SPACE_ENV: Final = "GIDEON_WORKER_EMBED_SPACE"
EMBED_DIMENSIONS_ENV: Final = "GIDEON_WORKER_EMBED_DIMENSIONS"
EMBED_KEY_FILE_ENV: Final = "GIDEON_WORKER_EMBED_KEY_FILE"
PARSE_SOCKETS_ENV: Final = "GIDEON_WORKER_PARSE_SOCKETS"
PARSE_CLIENT_DIRECTORY_ENV: Final = "GIDEON_WORKER_PARSE_CLIENT_DIRECTORY"
UPLOAD_STORE_ROOT_ENV: Final = "GIDEON_WORKER_UPLOAD_STORE_ROOT"

# Held equal to the dense client's bounds and the profile's space grammar by test.
SERVED_MODEL_PATTERN: Final = r"[A-Za-z0-9._-]{1,64}"
EMBEDDING_SPACE_ID: Final = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
# exempt: the bound caps the embedder's configured vector width.
DIMENSIONS_MAX: Final = 65_536


class WorkerSettingsError(ValueError):
    """A safe, actionable refusal for worker settings or its secret file."""


@dataclass(frozen=True, slots=True)
class Settings:
    """Service coordinates, secret and upload paths, and the search ceiling."""

    database_host: str
    database_port: int
    database_name: str
    database_role: str
    password_file: Path
    concurrency: int
    opensearch_url: str
    opensearch_user: str
    opensearch_password_file: Path
    qdrant_url: str
    qdrant_key_file: Path
    embed_url: str
    embed_key_file: Path
    corpus_database_host: str
    corpus_database_port: int
    corpus_database_name: str
    corpus_database_role: str
    corpus_password_file: Path
    upload_store_root: Path = gideon.host.cas.ROOT
    parse_sockets: tuple[Path, ...] = ()
    parse_client_directory: Path | None = None
    embed_model: str | None = None
    embed_space: str | None = None
    embed_dimensions: int | None = None
    serving_ceiling_chunks: int | None = None
    reader_database_host: str | None = None
    reader_database_port: int | None = None
    reader_database_name: str | None = None
    reader_database_role: str | None = None
    reader_password_file: Path | None = None

    @property
    def reader_configured(self) -> bool:
        """The loader accepts the reader coordinates only as a complete set."""

        return self.reader_database_host is not None


def _required(environ: Mapping[str, str], name: str) -> str:
    value = environ.get(name, "").strip()
    if not value:
        raise WorkerSettingsError(
            f"Environment variable {name} is missing or empty. "
            "Fix: rerun sudo python3 -m gideon apply."
        )
    return value


def _positive_integer(environ: Mapping[str, str], name: str) -> int:
    value = _required(environ, name)
    try:
        number = int(value)
    except ValueError as exc:
        raise WorkerSettingsError(
            f"Environment variable {name} must be a positive integer. "
            "Fix: rerun sudo python3 -m gideon apply."
        ) from exc
    if number < 1:
        raise WorkerSettingsError(
            f"Environment variable {name} must be a positive integer. "
            "Fix: rerun sudo python3 -m gideon apply."
        )
    return number


def _reader_identity(
    environ: Mapping[str, str],
) -> tuple[str | None, int | None, str | None, str | None, Path | None]:
    names = (
        READER_DATABASE_HOST_ENV, READER_DATABASE_PORT_ENV, READER_DATABASE_NAME_ENV,
        READER_DATABASE_ROLE_ENV, READER_PASSWORD_FILE_ENV,
    )
    if not any(name in environ for name in names):
        return None, None, None, None, None

    host = _required(environ, READER_DATABASE_HOST_ENV)
    port = _database_port(environ, READER_DATABASE_PORT_ENV)
    database = _required(environ, READER_DATABASE_NAME_ENV)
    role = _required(environ, READER_DATABASE_ROLE_ENV)
    password_file = Path(_required(environ, READER_PASSWORD_FILE_ENV))
    read_password(password_file)
    return host, port, database, role, password_file


def _embed_identity(environ: Mapping[str, str]) -> tuple[str | None, str | None, int | None]:
    if not any(name in environ for name in (EMBED_MODEL_ENV, EMBED_SPACE_ENV, EMBED_DIMENSIONS_ENV)):
        return None, None, None

    model = environ.get(EMBED_MODEL_ENV, "")
    if re.fullmatch(SERVED_MODEL_PATTERN, model) is None:
        raise WorkerSettingsError(
            f"Environment variable {EMBED_MODEL_ENV} must name a served model. "
            "Fix: rerun sudo python3 -m gideon apply."
        )
    space = environ.get(EMBED_SPACE_ENV, "")
    if EMBEDDING_SPACE_ID.fullmatch(space) is None:
        raise WorkerSettingsError(
            f"Environment variable {EMBED_SPACE_ENV} must name an embedding space. "
            "Fix: rerun sudo python3 -m gideon apply."
        )
    dimensions = _positive_integer(environ, EMBED_DIMENSIONS_ENV)
    if dimensions > DIMENSIONS_MAX:
        raise WorkerSettingsError(
            f"Environment variable {EMBED_DIMENSIONS_ENV} exceeds the vector width limit. "
            "Fix: rerun sudo python3 -m gideon apply."
        )
    return model, space, dimensions


def read_password(path: Path) -> str:
    """Read a mounted credential when validating or constructing a client."""

    try:
        password = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError) as exc:
        raise WorkerSettingsError(
            f"Secret file {path} is missing or empty. "
            "Fix: restore the worker secret file and rerun apply."
        ) from exc
    if not password:
        raise WorkerSettingsError(
            f"Secret file {path} is missing or empty. "
            "Fix: restore the worker secret file and rerun apply."
        )
    return password


def _http_url(environ: Mapping[str, str], name: str) -> str:
    value = _required(environ, name)
    try:
        parsed = urlsplit(value)
        valid = (
            parsed.scheme == "http" and bool(parsed.hostname)
            and parsed.port is not None and 1 <= parsed.port <= 65_535
            and parsed.username is None and parsed.password is None
            and parsed.path in ("", "/") and not parsed.query and not parsed.fragment
            and not any(character.isspace() for character in value)
        )
    except ValueError:
        valid = False
    if not valid:
        raise WorkerSettingsError(
            f"Environment variable {name} must be an HTTP URL with a host and TCP port. "
            "Fix: rerun sudo python3 -m gideon apply."
        )
    return value


def _database_port(environ: Mapping[str, str], name: str) -> int:
    port = _positive_integer(environ, name)
    if port > 65_535:
        raise WorkerSettingsError(
            f"Environment variable {name} must be a valid TCP port. "
            "Fix: rerun sudo python3 -m gideon apply."
        )
    return port


def _absolute_path(value: str, name: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        raise WorkerSettingsError(
            f"Environment variable {name} must name absolute paths alone. "
            "Fix: rerun sudo python3 -m gideon apply."
        )
    return path


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    """Validate the environment and mounted secrets without retaining their values."""

    values = os.environ if environ is None else environ
    port = _database_port(values, DATABASE_PORT_ENV)
    password_file = Path(_required(values, PASSWORD_FILE_ENV))
    read_password(password_file)
    corpus_port = _database_port(values, CORPUS_DATABASE_PORT_ENV)
    corpus_password_file = Path(_required(values, CORPUS_PASSWORD_FILE_ENV))
    read_password(corpus_password_file)
    reader_host, reader_port, reader_name, reader_role, reader_password_file = _reader_identity(values)
    opensearch_url = _http_url(values, OPENSEARCH_URL_ENV)
    opensearch_user = _required(values, OPENSEARCH_USER_ENV)
    opensearch_password_file = Path(_required(values, OPENSEARCH_PASSWORD_FILE_ENV))
    read_password(opensearch_password_file)
    qdrant_url = _http_url(values, QDRANT_URL_ENV)
    qdrant_key_file = Path(_required(values, QDRANT_KEY_FILE_ENV))
    read_password(qdrant_key_file)
    embed_url = _http_url(values, EMBED_URL_ENV)
    embed_key_file = Path(_required(values, EMBED_KEY_FILE_ENV))
    read_password(embed_key_file)
    embed_model, embed_space, embed_dimensions = _embed_identity(values)
    upload_store_root = _absolute_path(
        _required(values, UPLOAD_STORE_ROOT_ENV), UPLOAD_STORE_ROOT_ENV
    )
    parse_sockets = tuple(
        _absolute_path(part.strip(), PARSE_SOCKETS_ENV)
        for part in _required(values, PARSE_SOCKETS_ENV).split(",")
    )
    if len(set(parse_sockets)) != len(parse_sockets):
        raise WorkerSettingsError(
            f"Environment variable {PARSE_SOCKETS_ENV} names a socket more than once. "
            "Fix: rerun sudo python3 -m gideon apply."
        )
    parse_client_directory = _absolute_path(
        _required(values, PARSE_CLIENT_DIRECTORY_ENV), PARSE_CLIENT_DIRECTORY_ENV
    )
    return Settings(
        database_host=_required(values, DATABASE_HOST_ENV),
        database_port=port,
        database_name=_required(values, DATABASE_NAME_ENV),
        database_role=_required(values, DATABASE_ROLE_ENV),
        password_file=password_file,
        concurrency=_positive_integer(values, CONCURRENCY_ENV),
        opensearch_url=opensearch_url,
        opensearch_user=opensearch_user,
        opensearch_password_file=opensearch_password_file,
        qdrant_url=qdrant_url,
        qdrant_key_file=qdrant_key_file,
        embed_url=embed_url,
        embed_key_file=embed_key_file,
        corpus_database_host=_required(values, CORPUS_DATABASE_HOST_ENV),
        corpus_database_port=corpus_port,
        corpus_database_name=_required(values, CORPUS_DATABASE_NAME_ENV),
        corpus_database_role=_required(values, CORPUS_DATABASE_ROLE_ENV),
        corpus_password_file=corpus_password_file,
        reader_database_host=reader_host,
        reader_database_port=reader_port,
        reader_database_name=reader_name,
        reader_database_role=reader_role,
        reader_password_file=reader_password_file,
        upload_store_root=upload_store_root,
        parse_sockets=parse_sockets,
        parse_client_directory=parse_client_directory,
        embed_model=embed_model,
        embed_space=embed_space,
        embed_dimensions=embed_dimensions,
        serving_ceiling_chunks=(
            _positive_integer(values, SERVING_CEILING_CHUNKS_ENV)
            if SERVING_CEILING_CHUNKS_ENV in values else None
        ),
    )


def connection_kwargs(settings: Settings) -> dict[str, str | int]:
    """Resolve credentials when a pool or listener opens a connection."""

    return {
        "host": settings.database_host,
        "port": settings.database_port,
        "dbname": settings.database_name,
        "user": settings.database_role,
        "password": read_password(settings.password_file),
    }


def corpus_connection_kwargs(settings: Settings) -> dict[str, str | int]:
    """Resolve the corpus credential when opening a connection."""

    return {
        "host": settings.corpus_database_host,
        "port": settings.corpus_database_port,
        "dbname": settings.corpus_database_name,
        "user": settings.corpus_database_role,
        "password": read_password(settings.corpus_password_file),
    }


def reader_connection_kwargs(settings: Settings) -> dict[str, str | int]:
    """Read the frontend reader's mounted password for each connection."""

    if (
        settings.reader_database_host is None or settings.reader_database_port is None
        or settings.reader_database_name is None or settings.reader_database_role is None
        or settings.reader_password_file is None
    ):
        raise WorkerSettingsError(
            "Frontend reader settings are incomplete. Fix: rerun sudo python3 -m gideon apply."
        )
    return {
        "host": settings.reader_database_host,
        "port": settings.reader_database_port,
        "dbname": settings.reader_database_name,
        "user": settings.reader_database_role,
        "password": read_password(settings.reader_password_file),
    }


def opensearch_auth(settings: Settings) -> tuple[str, str]:
    """Resolve the mounted store credential for each new lexical client."""

    return settings.opensearch_user, read_password(settings.opensearch_password_file)


def qdrant_key(settings: Settings) -> str:
    """Resolve the mounted key for each new vector store client."""

    return read_password(settings.qdrant_key_file)


def embed_key(settings: Settings) -> str:
    """Resolve the mounted key for each new embedding client."""

    return read_password(settings.embed_key_file)
