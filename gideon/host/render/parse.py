"""Identity, spool paths, and container backstops for the parse services."""

from collections.abc import Mapping
from pathlib import Path
from typing import Final

PARSE_IMAGE_NAME: Final = "gideon-parse"
PARSE_SERVICE_PREFIX: Final = f"{PARSE_IMAGE_NAME}-"
# E73 starting value: one parse per container, with two concurrent slots.
PARSE_CONTAINER_COUNT: Final = 2
# exempt: the parse image's fixed user and the worker's shared socket owner.
PARSE_UID: Final = 10001
PARSE_GID: Final = 10001
PARSE_SPOOL_ROOT: Final = Path("/data/spool")
PARSE_CLIENT_DIRECTORY: Final = PARSE_SPOOL_ROOT / "parse-client"
PARSE_SPOOL_MOUNT: Final = Path("/spool")
PARSE_SOCKET_NAME: Final = "parse.sock"
PARSE_SOCKET_PATH: Final = PARSE_SPOOL_MOUNT / PARSE_SOCKET_NAME
PARSE_SCRATCH_ROOT: Final = Path("/scratch")
# exempt: the root is traversable and each writable directory private.
PARSE_SPOOL_ROOT_MODE: Final = 0o755
PARSE_PRIVATE_DIR_MODE: Final = 0o700
SOCKET_ENV: Final = "GIDEON_PARSE_SOCKET"
SCRATCH_ROOT_ENV: Final = "GIDEON_PARSE_SCRATCH_ROOT"
WRITABLE_LOCATIONS_ENV: Final = "GIDEON_PARSE_WRITABLE_LOCATIONS"
PARSE_WRITABLE_LOCATIONS: Final = (
    str(PARSE_SCRATCH_ROOT), str(PARSE_SPOOL_MOUNT), "/dev/shm", "/dev/mqueue",
)
# E73 starting value: 2.25 GiB, one eighth above the parse scratch bound.
PARSE_SCRATCH_BYTES: Final = 2_415_919_104
# E73 starting value: the ceiling counts threads as well as processes.
PARSE_PIDS_LIMIT: Final = 512
# exempt: Docker's default shared-memory size, stated explicitly.
PARSE_SHM_BYTES: Final = 64 * 1024**2
PARSE_SOURCES_DIGEST_LABEL: Final = "org.gideon.parse-sources-digest"
# exempt: the timeout exceeds the probe's socket stall bound.
PARSE_HEALTHCHECK: Final[Mapping[str, object]] = {
    "test": ["CMD", "python", "-m", "gideon.parse.health"],
    "interval": "30s",
    "timeout": "20s",
    "retries": 3,
    "start_period": "30s",
}
# exempt: room to kill and reap a parse and empty its files before the server's drain ends.
PARSE_STOP_GRACE_PERIOD: Final = "10s"


def parse_service_names() -> tuple[str, ...]:
    """Return the parse service names in position order."""

    return tuple(
        f"{PARSE_SERVICE_PREFIX}{position}"
        for position in range(1, PARSE_CONTAINER_COUNT + 1)
    )


def parse_spool_paths() -> tuple[Path, ...]:
    """Return one dedicated socket directory per parse service."""

    return tuple(
        PARSE_SPOOL_ROOT / f"parse-{position}"
        for position in range(1, PARSE_CONTAINER_COUNT + 1)
    )
