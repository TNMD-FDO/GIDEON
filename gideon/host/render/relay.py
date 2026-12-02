"""Shared Compose blocks for relays to production services."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from gideon.host.images import RegistryTarget, reference
from gideon.host.render import RenderInputs
from gideon.host.render.compose import with_memory_limit
from gideon.host.render.services import image_pin

RELAY_SOURCE: Final[str] = "gideon/relay/relay.py"
RELAY_CONTAINER_PATH: Final[str] = "/relay/relay.py"
RELAY_MEMORY_LIMIT: Final[int] = 128 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class RelayRow:
    """One relay's service name, production endpoint, and networks."""

    service_name: str
    target_host: str
    target_port: int
    networks: tuple[str, ...]


def relay_service(
    inputs: RenderInputs, target: RegistryTarget, service_name: str,
    target_host: str, target_port: int, networks: Sequence[str],
) -> tuple[str, object]:
    """Build one relay to a production service with listener and target probes."""

    block: dict[str, object] = {
        "image": reference(target, image_pin(inputs, "gideon")),
        "restart": "unless-stopped",
        "entrypoint": ["python3", RELAY_CONTAINER_PATH],
        "environment": {
            "RELAY_TARGET": f"{target_host}:{target_port}",
            "RELAY_PORT": str(target_port),
        },
        "volumes": [f"{inputs.checkout}/{RELAY_SOURCE}:{RELAY_CONTAINER_PATH}:ro"],
        # exempt: two two-second connects fit inside the five-second probe bound.
        "healthcheck": {
            "test": [
                "CMD", "python3", "-c",
                "import os, socket; "
                "socket.create_connection(('127.0.0.1', int(os.environ['RELAY_PORT'])), timeout=2).close(); "
                "host, port = os.environ['RELAY_TARGET'].rsplit(':', 1); "
                "socket.create_connection((host, int(port)), timeout=2).close()",
            ],
            "interval": "30s",
            "timeout": "5s",
            "retries": 3,
            "start_period": "5s",
        },
        "networks": list(networks),
    }
    return service_name, with_memory_limit(block, RELAY_MEMORY_LIMIT, swap=True)
