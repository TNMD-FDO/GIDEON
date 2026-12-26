"""Pure pgBackRest configuration and secret environment rendering for Postgres."""

from collections.abc import Mapping
from string import Template
from typing import Final

from gideon.host.render import Artifact, RenderInputs
from gideon.host.secrets import secret_path

STANZA: Final = "gideon"
PLAIN_REPOSITORY_ROOT: Final = "pgbackrest"
CIPHER_REPOSITORY_ROOT: Final = "pgbackrest-cipher"
PLAIN_REPOSITORY_PATH: Final = f"/data/backup-staging/{PLAIN_REPOSITORY_ROOT}"
REPOSITORY_PATH: Final = f"/data/backup-staging/{CIPHER_REPOSITORY_ROOT}"
REPOSITORY_CIPHER: Final = "aes-256-cbc"
REPOSITORY_PASSPHRASE_NAME: Final = "pgbackrest_repository_passphrase"
REPOSITORY_PASSPHRASE_ENV: Final = "PGBACKREST_REPO1_CIPHER_PASS"
PGDATA: Final = "/var/lib/postgresql/18/docker"
PG_BACKREST_CONF_PATH: Final = "/etc/pgbackrest.conf"
POSTGRES_ENV_FILE: Final[tuple[Mapping[str, str], ...]] = (
    {"path": "/etc/gideon/rendered/postgres/env", "format": "raw"},
)

_TEMPLATE_PATH: Final = "postgres/pgbackrest.conf.tmpl"


class PgBackRestConfArtifact(Artifact):
    """Render the Postgres service's pgBackRest configuration."""

    name = "pgbackrest-conf"
    relative_path = "postgres/pgbackrest.conf"
    mode = 0o644
    owners = ("postgres",)
    template_paths = (_TEMPLATE_PATH,)

    def emit(self, inputs: RenderInputs) -> str:
        try:
            template_text = inputs.templates[_TEMPLATE_PATH]
        except KeyError as exc:
            raise ValueError(
                f"Render template {_TEMPLATE_PATH} is missing."
            ) from exc
        try:
            return Template(template_text).substitute(
                stanza=STANZA,
                repository_path=REPOSITORY_PATH,
                repository_cipher=REPOSITORY_CIPHER,
                local_days=inputs.site.backup.local_days,
                pgdata=PGDATA,
            )
        except KeyError as exc:
            placeholder = exc.args[0] if exc.args else "unknown"
            raise ValueError(
                f"Render template {_TEMPLATE_PATH} has an unfilled "
                f"placeholder: {placeholder}."
            ) from exc


class PgBackRestEnvArtifact(Artifact):
    """Render the raw secret environment file carrying the repository passphrase."""

    name = "pgbackrest-env"
    relative_path = "postgres/env"
    mode = 0o600
    owners = ("postgres",)
    secret = True

    def secret_names(self, inputs: RenderInputs) -> tuple[str, ...]:
        return (REPOSITORY_PASSPHRASE_NAME,)

    def emit(self, inputs: RenderInputs) -> str:
        passphrase = inputs.secrets.get(REPOSITORY_PASSPHRASE_NAME)
        if passphrase is None:
            raise ValueError(f"Render secret is missing: {REPOSITORY_PASSPHRASE_NAME}.")
        if not passphrase or any(character.isspace() for character in passphrase):
            raise ValueError(" ".join((
                "Repository passphrase file is empty or holds whitespace: "
                f"{secret_path(REPOSITORY_PASSPHRASE_NAME)}.",
                "pgBackRest does not trim an environment value, so whitespace "
                "would be part of the passphrase.",
                "Put back the file that opens the repository, from the newest "
                "set's secrets tarball (docs/runbooks/backup-restore.md §5), "
                "then re-run apply.",
            )))
        return f"{REPOSITORY_PASSPHRASE_ENV}={passphrase}\n"
