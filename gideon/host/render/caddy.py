"""Pure Caddyfile rendering."""

from gideon.host.render import Artifact, RenderInputs, substitute_template
from gideon.host.render.api import (
    OPINION_INGRESS_PREFIX,
    OPINION_POLICY_HEADERS,
    OPINION_UNAVAILABLE_TEXT,
    api_enabled,
    opinion_ingress_matcher,
    opinion_upstream_address,
)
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


def _policy_lines(indent: str) -> str:
    return "".join(f'{indent}{name} "{value}"\n' for name, value in OPINION_POLICY_HEADERS.items())


def opinion_matchers() -> str:
    """Return the opinion matchers, the access-line skip, and the outage answer, at the site block's level."""

    matcher = opinion_ingress_matcher()
    headers = _policy_lines("\t" * 4)
    return (
        f"\t@opinion {matcher}\n"
        "\t@invalid_opinion {\n"
        f"\t\texpression `{{http.request.orig_uri}}.startsWith('{OPINION_INGRESS_PREFIX}')"
        f" || path('{OPINION_INGRESS_PREFIX}*')`\n"
        f"\t\tnot {matcher}\n"
        "\t}\n"
        "\tlog_skip @invalid_opinion\n"
        # An unreachable API makes the proxy fail before any upstream header, so
        # the ingress gives the policy and the fixed words itself; other paths'
        # errors match nothing here and keep the server's own empty answer.
        "\thandle_errors {\n"
        f"\t\t@opinion_unavailable {matcher}\n"
        "\t\thandle @opinion_unavailable {\n"
        "\t\t\theader {\n"
        f"{headers}"
        '\t\t\t\tContent-Type "text/plain; charset=utf-8"\n'
        "\t\t\t}\n"
        f'\t\t\trespond "{OPINION_UNAVAILABLE_TEXT}" 503\n'
        "\t\t}\n"
        "\t}\n"
    )


def opinion_handles() -> str:
    """Return the proxy for the plain shapes and the empty refusal, inside the route block."""

    headers = _policy_lines("\t" * 4)
    return (
        "\t\thandle @opinion {\n"
        f"\t\t\treverse_proxy {opinion_upstream_address()} {{\n"
        "\t\t\t\tflush_interval -1\n"
        "\t\t\t}\n"
        "\t\t}\n"
        "\t\thandle @invalid_opinion {\n"
        "\t\t\theader {\n"
        f"{headers}"
        "\t\t\t}\n"
        "\t\t\trespond 404\n"
        "\t\t}\n"
    )


class CaddyfileArtifact(Artifact):
    """Render the HTTPS ingress and its internal sites."""

    name = "caddyfile"
    relative_path = "caddy/Caddyfile"
    owners = ("caddy",)
    template_paths = (_TEMPLATE_PATH, _HOP_TEMPLATE_PATH)

    def emit(self, inputs: RenderInputs) -> str:
        site = inputs.site
        # A host without the API has no opinion route, so its prefix is the frontend's like any typed path.
        opinions = api_enabled(inputs.no_gpu)
        main = substitute_template(
            inputs,
            _TEMPLATE_PATH,
            {
                "hostname": site.hostname,
                "default_sni": f"\tdefault_sni {site.hostname}\n" if site.https_address else "",
                "https_address": f", https://{site.https_address}" if site.https_address else "",
                "opinion_matchers": opinion_matchers() if opinions else "",
                "opinion_handles": opinion_handles() if opinions else "",
            },
        )
        if not search_enabled(inputs):
            return main
        return f"{main}\n{render_search_hop(inputs, searxng_upstream_address())}"
