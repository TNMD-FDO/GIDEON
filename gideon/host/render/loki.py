"""Loki's service identity and the configuration for its filesystem store."""

from typing import Final

from gideon.host.journal import JOURNAL_RETENTION_DAYS
from gideon.host.render import Artifact, RenderInputs, substitute_template

LOKI_SERVICE_NAME: Final = "loki"
LOKI_HTTP_PORT: Final = 3100
LOKI_JOB_NAME: Final = "loki"
LOKI_DATA_ROOT: Final = "/data/observability/loki"
LOKI_DATA_MOUNT: Final = "/loki"
LOKI_UID: Final = 10001
LOKI_GID: Final = 10001
LOKI_CONFIG_PATH: Final = "loki/config.yaml"
LOKI_CONFIG_MOUNT: Final = "/etc/loki/local-config.yaml"
LOKI_DATASOURCE_NAME: Final = "Loki"
LOKI_DATASOURCE_UID: Final = "loki"
LOKI_RETENTION_PERIOD: Final = f"{JOURNAL_RETENTION_DAYS}d"
# exempt: one query can cover the full retention period with an hour to spare.
LOKI_MAX_QUERY_LENGTH: Final = f"{LOKI_RETENTION_PERIOD}1h"
# Loki includes query text in info logs and in warnings for some failed requests.
LOKI_LOG_LEVEL: Final = "error"
# exempt: Loki's Helm chart leaves Go memory headroom using 85% of the limit.
_GOMEMLIMIT_PERCENT: Final = 85


def loki_metrics_target() -> str:
    """Return Loki's Compose host and port for Prometheus."""

    return f"{LOKI_SERVICE_NAME}:{LOKI_HTTP_PORT}"


def loki_http_url() -> str:
    """Return Loki's HTTP address on the Compose network."""

    return f"http://{loki_metrics_target()}"


def loki_gomemlimit(limit_bytes: int) -> str:
    """Return Go's memory limit as a decimal byte count, rounded down."""

    return str(limit_bytes * _GOMEMLIMIT_PERCENT // 100)


class LokiConfigArtifact(Artifact):
    """The configuration mounted into the single Loki container."""

    name = "loki-config"
    relative_path = LOKI_CONFIG_PATH
    owners = (LOKI_SERVICE_NAME,)
    template_paths = (f"{LOKI_CONFIG_PATH}.tmpl",)

    def emit(self, inputs: RenderInputs) -> str:
        return substitute_template(
            inputs,
            self.template_paths[0],
            {
                "http_port": LOKI_HTTP_PORT,
                "log_level": LOKI_LOG_LEVEL,
                "data_mount": LOKI_DATA_MOUNT,
                "retention_period": LOKI_RETENTION_PERIOD,
                "max_query_length": LOKI_MAX_QUERY_LENGTH,
            },
        )
