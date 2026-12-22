"""Pure Caddyfile rendering."""

from gideon.host.render import Artifact, RenderInputs, substitute_template
from gideon.host.render.searxng import (
    SEARCH_HOP_PORT,
    search_enabled,
    searxng_upstream_address,
)

_TEMPLATE_PATH = "caddy/Caddyfile.tmpl"
_HOP_TEMPLATE_PATH = "caddy/search-hop.caddyfile.tmpl"


def render_search_hop(inputs: RenderInputs, upstream: str) -> str:
    """Render the internal search hop for the given upstream address."""

    return substitute_template(
        inputs, _HOP_TEMPLATE_PATH, {"port": SEARCH_HOP_PORT, "upstream": upstream}
    )


class CaddyfileArtifact(Artifact):
    """Render the HTTPS ingress and its internal sites."""

    name = "caddyfile"
    relative_path = "caddy/Caddyfile"
    owners = ("caddy",)
    template_paths = (_TEMPLATE_PATH, _HOP_TEMPLATE_PATH)

    def emit(self, inputs: RenderInputs) -> str:
        site = inputs.site
        main = substitute_template(
            inputs,
            _TEMPLATE_PATH,
            {
                "hostname": site.hostname,
                "default_sni": f"\tdefault_sni {site.hostname}\n" if site.https_address else "",
                "https_address": f", https://{site.https_address}" if site.https_address else "",
            },
        )
        if not search_enabled(inputs):
            return main
        return f"{main}\n{render_search_hop(inputs, searxng_upstream_address())}"
