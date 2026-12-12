"""Compose definition for postgres."""

from collections.abc import Mapping
from typing import Final

from gideon.host.images import RegistryTarget, reference
from gideon.host.render import RenderInputs
from gideon.host.render.egress import INTERNAL_NETWORK_NAME
from gideon.host.render.pgbackrest import (
    PG_BACKREST_CONF_PATH,
    PGDATA,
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


def postgres_argv(*, archive: bool) -> list[str]:
    """Return the server command with the release settings and optional archiving."""

    argv = ["postgres"]
    if archive:
        argv.extend([
            "-c",
            "archive_mode=on",
            "-c",
            f"archive_command=pgbackrest --stanza={STANZA} archive-push %p",
            "-c",
            "archive_timeout=300",
        ])
    for name, value in POSTGRES_SERVER_SETTINGS.items():
        argv.extend(("-c", f"{name}={value}"))
    return argv


class PostgresService(ServiceDefinition):
    """The postgres service in the Compose project."""

    name = "postgres"
    store = True
    turn_path = True

    def block(
        self, inputs: RenderInputs, target: RegistryTarget
    ) -> Mapping[str, object]:
        return {
            "image": reference(target, image_pin(inputs, "postgres")),
            "restart": "unless-stopped",
            "environment": {
                "POSTGRES_PASSWORD_FILE": "/run/secrets/postgres_superuser_password",
                "PGDATA": PGDATA,
                "TZ": inputs.site.office.timezone,
            },
            "command": postgres_argv(archive=True),
            "volumes": [
                "/data/fast/postgres:/var/lib/postgresql",
                f"{REPOSITORY_PATH}:{REPOSITORY_PATH}",
                f"/etc/gideon/rendered/postgres/pgbackrest.conf:{PG_BACKREST_CONF_PATH}:ro",
            ],
            "secrets": ["postgres_superuser_password"],
            "healthcheck": dict(POSTGRES_HEALTHCHECK),
            "shm_size": POSTGRES_SHM_SIZE_BYTES,
            "networks": ["gideon", INTERNAL_NETWORK_NAME],
        }
