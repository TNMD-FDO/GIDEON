"""Qdrant identity and the collection-scoped read token used by the frontend.

These readers need the same store name, ports, and data root without importing
one another's render or provisioning code.
"""

import base64
import hmac
import json
from typing import Final

QDRANT_SERVICE_NAME: Final = "qdrant"
QDRANT_REST_PORT: Final = 6333
QDRANT_GRPC_PORT: Final = 6334
QDRANT_METRICS_PORT: Final = 6336
QDRANT_SECRET_NAME: Final = "qdrant_api_key"
QDRANT_READ_ONLY_SECRET_NAME: Final = "qdrant_read_only_api_key"
QDRANT_JOB_NAME: Final = "qdrant"
QDRANT_DATA_ROOT: Final = "/data/fast/qdrant"
QDRANT_STORAGE_MOUNT: Final = "/qdrant/storage"
QDRANT_SNAPSHOTS_ROOT: Final = "/data/fast/qdrant-snapshots"
QDRANT_SNAPSHOTS_MOUNT: Final = "/qdrant/snapshots"
# The server builds a snapshot under "<temp path>/tmp" and renames it into the
# snapshots directory, so both sit on one mount and no copy crosses filesystems.
QDRANT_TEMP_PATH: Final = QDRANT_SNAPSHOTS_MOUNT
QDRANT_SNAPSHOTS_TEMP_DIR: Final = "tmp"


def qdrant_metrics_target() -> str:
    """Return the metrics listener as a Compose host and port."""

    return f"{QDRANT_SERVICE_NAME}:{QDRANT_METRICS_PORT}"


def qdrant_rest_url() -> str:
    """Return HTTP; the pinned client defaults a scheme-less address with a key to HTTPS."""

    return f"http://{QDRANT_SERVICE_NAME}:{QDRANT_REST_PORT}"


def qdrant_read_token(main_key: str, collections: tuple[str, ...]) -> str:
    """Sign a deterministic read-only token for the given collection names."""

    if not main_key:
        raise ValueError("The Qdrant main key is empty.")
    if not collections:
        raise ValueError("The Qdrant read token requires collection names.")
    if len(set(collections)) != len(collections):
        raise ValueError("The Qdrant read token has repeated collection names.")

    def encode(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")

    # A claim without access grants full manage on the server, so build the
    # whole claim here. The token dies with the main key and has no other revocation.
    header = {"alg": "HS256", "typ": "JWT"}
    claim = {"access": [{"collection": name, "access": "r"} for name in collections]}
    signing_input = ".".join(
        encode(json.dumps(part, separators=(",", ":")).encode("utf-8"))
        for part in (header, claim)
    )
    signature = hmac.digest(main_key.encode("utf-8"), signing_input.encode("ascii"), "sha256")
    return f"{signing_input}.{encode(signature)}"
