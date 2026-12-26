"""Compose definition for postgres."""

from collections.abc import Mapping
from typing import Final

from gideon.host.images import RegistryTarget, reference
from gideon.host.render import RenderInputs
from gideon.host.render.pgbackrest import (
    PG_BACKREST_CONF_PATH,
    PGDATA,
    POSTGRES_ENV_FILE,
    REPOSITORY_PATH,
    STANZA,
)
from gideon.host.render.services import ServiceDefinition, image_pin

# The drill and the sibling inherit this healthcheck through the block.
POSTGRES_HEALTHCHECK: Mapping[str, object] = {
    "test": ["CMD", "pg_isready", "-U", "postgres", "-h", "127.0.0.1"],
    "interval": "10s",
    "timeout": "5s",
    "retries": 12,
    "start_period": "30s",
}
# Docker's default 64 MB /dev/shm cannot hold a parallel plan's dynamic
# shared memory. The drill and the sibling inherit this through the block.
POSTGRES_SHM_SIZE_BYTES: Final[int] = 1 << 30

# E64's starting values, inside the 20 GB row (E9); reopened by the first four
# weeks after go-live of the buffer hit ratio, peak backends against
# max_connections, and the working set against the row. The drill starts with
# them too: recovery stops on a max_connections below the backup's.
POSTGRES_SERVER_SETTINGS: Final[Mapping[str, str]] = {
    "shared_buffers": "6GB",
    "effective_cache_size": "12GB",
    "max_connections": "200",
}

# What a failed write may put in the server's log, for every table and every
# writer of every cluster: a data-handling rule, not sizing, so every command
# carries it. The panic threshold keeps a failed statement's text out of the
# log, and terse verbosity its DETAIL, HINT, QUERY, and CONTEXT lines, a
# failing row's values among them. Two residuals stay: an error whose primary
# message quotes its value, and a superuser's own session setting either back.
POSTGRES_LOG_SETTINGS: Final[Mapping[str, str]] = {
    "log_min_error_statement": "panic",
    "log_error_verbosity": "terse",
}


def postgres_argv(*, archive: bool, sizes: bool) -> list[str]:
    """Return the server command with unconditional log settings, optional archiving and sizes."""

    argv = ["postgres"]
    for name, value in POSTGRES_LOG_SETTINGS.items():
        argv.extend(("-c", f"{name}={value}"))
    if archive:
        argv.extend([
            "-c",
            "archive_mode=on",
            "-c",
            f"archive_command=pgbackrest --stanza={STANZA} archive-push %p",
            "-c",
            "archive_timeout=300",
        ])
    if sizes:
        for name, value in POSTGRES_SERVER_SETTINGS.items():
            argv.extend(("-c", f"{name}={value}"))
    return argv


class PostgresService(ServiceDefinition):
    """The postgres service in the Compose project."""

    name = "postgres"
    store = True
    turn_path = True
    internal = True

    def block(
        self, inputs: RenderInputs, target: RegistryTarget
    ) -> Mapping[str, object]:
        return {
            "image": reference(target, image_pin(inputs, "postgres")),
            "restart": "unless-stopped",
            "env_file": [dict(entry) for entry in POSTGRES_ENV_FILE],
            "environment": {
                "POSTGRES_PASSWORD_FILE": "/run/secrets/postgres_superuser_password",
                "PGDATA": PGDATA,
                "TZ": inputs.site.office.timezone,
            },
            "command": postgres_argv(archive=True, sizes=True),
            "volumes": [
                "/data/fast/postgres:/var/lib/postgresql",
                f"{REPOSITORY_PATH}:{REPOSITORY_PATH}",
                f"/etc/gideon/rendered/postgres/pgbackrest.conf:{PG_BACKREST_CONF_PATH}:ro",
            ],
            "secrets": ["postgres_superuser_password"],
            "healthcheck": dict(POSTGRES_HEALTHCHECK),
            "shm_size": POSTGRES_SHM_SIZE_BYTES,
            "networks": self.networks(),
        }
