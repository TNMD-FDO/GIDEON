"""Compose definition for the Loki log store."""

from collections.abc import Mapping
from typing import Final

from gideon.host.images import RegistryTarget, reference
from gideon.host.render import RenderInputs
from gideon.host.render.loki import (
    LOKI_CONFIG_MOUNT,
    LOKI_CONFIG_PATH,
    LOKI_DATA_MOUNT,
    LOKI_DATA_ROOT,
    LOKI_SERVICE_NAME,
    loki_gomemlimit,
)
from gideon.host.render.services import ServiceDefinition, image_pin

# The distroless image has no shell, so Docker executes Loki's own probe.
# exempt: these startup bounds give the probe's five-second HTTP timeout and
# Loki's measured 17-second readiness time room to complete.
LOKI_HEALTHCHECK: Final[Mapping[str, object]] = {
    "test": ["CMD", "/usr/bin/loki", "-health"],
    "interval": "10s",
    "timeout": "6s",
    "retries": 3,
    "start_period": "30s",
}


class LokiService(ServiceDefinition):
    """The unpublished Loki service in the Compose project."""

    name = LOKI_SERVICE_NAME

    def block(
        self, inputs: RenderInputs, target: RegistryTarget
    ) -> Mapping[str, object]:
        # Compose loads the service registry while it initializes.
        from gideon.host.render.compose import memory_limit_bytes

        return {
            "image": reference(target, image_pin(inputs, self.name)),
            "restart": "unless-stopped",
            "environment": {
                "TZ": inputs.site.office.timezone,
                "GOMEMLIMIT": loki_gomemlimit(memory_limit_bytes(inputs.profile, self.name)),
            },
            "command": [f"-config.file={LOKI_CONFIG_MOUNT}", "-reporting.enabled=false"],
            "volumes": [
                f"/etc/gideon/rendered/{LOKI_CONFIG_PATH}:{LOKI_CONFIG_MOUNT}:ro",
                f"{LOKI_DATA_ROOT}:{LOKI_DATA_MOUNT}",
            ],
            "healthcheck": dict(LOKI_HEALTHCHECK),
            "networks": self.networks(),
        }
