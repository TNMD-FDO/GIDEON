"""Compose definition for one isolated parse service."""

from collections.abc import Mapping

from gideon.host import weights
from gideon.host.images import RegistryTarget, reference
from gideon.host.render import RenderInputs
from gideon.host.render.api import API_MOUNT_TARGET, API_WORKING_DIRECTORY
from gideon.host.render.parse import (
    MODEL_SNAPSHOTS_ENV,
    PARSE_GID,
    PARSE_HEALTHCHECK,
    PARSE_IMAGE_NAME,
    PARSE_PIDS_LIMIT,
    PARSE_PRIVATE_DIR_MODE,
    PARSE_SCRATCH_BYTES,
    PARSE_SCRATCH_ROOT,
    PARSE_SHM_BYTES,
    PARSE_SOCKET_PATH,
    PARSE_SOURCES_DIGEST_LABEL,
    PARSE_SPOOL_MOUNT,
    PARSE_STOP_GRACE_PERIOD,
    PARSE_UID,
    PARSE_WRITABLE_LOCATIONS,
    SCRATCH_ROOT_ENV,
    SOCKET_ENV,
    WRITABLE_LOCATIONS_ENV,
    parse_service_names,
    parse_spool_paths,
    render_model_snapshots,
)
from gideon.host.render.services import ServiceDefinition, image_pin, source_digest


class ParseService(ServiceDefinition):
    """A parse process with its own socket, private IPC, and bounded scratch."""

    swap = False
    sources = ("gideon/parse",)

    def __init__(self, position: int) -> None:
        self.name = parse_service_names()[position - 1]
        self.spool = parse_spool_paths()[position - 1]

    def block(
        self, inputs: RenderInputs, target: RegistryTarget
    ) -> Mapping[str, object]:
        if not inputs.checkout:
            raise ValueError(
                "Render input checkout is empty; the parse service needs the "
                "release checkout's absolute path. Re-run render with a checkout."
            )
        return {
            "image": reference(target, image_pin(inputs, PARSE_IMAGE_NAME)),
            "restart": "unless-stopped",
            "init": False,
            "command": ["python", "-m", "gideon.parse"],
            "working_dir": API_WORKING_DIRECTORY,
            "user": f"{PARSE_UID}:{PARSE_GID}",
            "read_only": True,
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            "network_mode": "none",
            "pids_limit": PARSE_PIDS_LIMIT,
            "tmpfs": [
                f"{PARSE_SCRATCH_ROOT}:size={PARSE_SCRATCH_BYTES},uid={PARSE_UID},gid={PARSE_GID},"
                f"mode={PARSE_PRIVATE_DIR_MODE:04o},nosuid,nodev,noexec",
            ],
            "shm_size": PARSE_SHM_BYTES,
            "ipc": "private",
            "sysctls": {"kernel.shm_rmid_forced": "1"},
            "volumes": [
                f"{inputs.checkout}/gideon:{API_MOUNT_TARGET}:ro",
                f"{weights.MODELS_ROOT}:{weights.MODELS_ROOT}:ro",
                f"{self.spool}:{PARSE_SPOOL_MOUNT}",
            ],
            "environment": {
                SOCKET_ENV: str(PARSE_SOCKET_PATH),
                SCRATCH_ROOT_ENV: str(PARSE_SCRATCH_ROOT),
                WRITABLE_LOCATIONS_ENV: ",".join(PARSE_WRITABLE_LOCATIONS),
                MODEL_SNAPSHOTS_ENV: render_model_snapshots(inputs.unserved),
                "TZ": inputs.site.office.timezone,
            },
            "labels": {
                PARSE_SOURCES_DIGEST_LABEL: source_digest(inputs, self.name),
            },
            "healthcheck": dict(PARSE_HEALTHCHECK),
            "stop_grace_period": PARSE_STOP_GRACE_PERIOD,
        }
