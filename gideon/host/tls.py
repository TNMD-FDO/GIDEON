"""TLS material validation and ingress verification for the host command path."""

import http.client
import re
import ssl
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from gideon.host import report, stack
from gideon.host.ingress import SniHTTPSConnection
from gideon.host.report import Problem, command_detail, refusal
from gideon.host.site import load_site
from gideon.host.site import render_errors as render_site_errors
from gideon.host.sysio import CompletedText, Host, PathLike, RealHost

CERT_PATH: Final = "/etc/gideon/tls/cert.pem"
KEY_PATH: Final = "/etc/gideon/secrets/tls_key"
CA_PATH: Final = "/etc/gideon/ca.pem"
_RENDERED_DIR: Final = "/etc/gideon/rendered"
_OPENSSL_FIX: Final = (
    "openssl ships with Ubuntu Server; reinstall it with apt-get install -y openssl, "
    "then re-run tls reload."
)
_OPENSSL_REINSTALL: Final = "Reinstall openssl with apt-get install -y openssl"
# Exempt operational constants: one openssl invocation's bound, one
# handshake's timeout, and how long a just-recreated Caddy is given to bind
# 443 before the probe gives up.
_OPENSSL_TIMEOUT: Final = 30.0
_PROBE_TIMEOUT: Final = 15.0
_PROBE_ATTEMPTS: Final = 10
_PROBE_RETRY_SECONDS: Final = 1.0
_CERTIFICATE_BLOCK = re.compile(
    r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", re.DOTALL
)
_FINGERPRINT = re.compile(r"fingerprint\s*=\s*([0-9a-f:]+)", re.IGNORECASE)
# The one served_fingerprint problem probe_ingress retries: a just-recreated
# container needs a moment to bind 443; every other problem is final.
HANDSHAKE_FAILED: Final = "HTTPS ingress handshake failed"


def _root_fix() -> str:
    return report.root_fix("tls reload")


def _apply_fix() -> str:
    return report.apply_fix()


def _caddy_fix() -> str:
    return stack.logs_fix(_RENDERED_DIR, "caddy")


@dataclass(frozen=True, slots=True)
class ProbeResult:
    """The result of the local HTTPS ingress probe."""

    ok: bool
    detail: str
    fix: str


def _refusal(problem: str, fix: str) -> str:
    return f"{problem} Fix: {fix}"


def _openssl_missing() -> str:
    return _refusal("openssl is not available", _OPENSSL_FIX)


def _run_openssl(
    host: Host, argv: list[str]
) -> tuple[CompletedText | None, str | None]:
    # Closed stdin and a bound: openssl must never wait on a terminal here.
    try:
        result = host.run(argv, input="", timeout=_OPENSSL_TIMEOUT)
    except subprocess.SubprocessError as exc:
        return None, _refusal(f"openssl did not finish: {exc}", _OPENSSL_FIX)
    except OSError as exc:
        return None, _refusal(f"could not run openssl: {exc}", _OPENSSL_FIX)
    if result.returncode == 127:
        return None, _openssl_missing()
    return result, None


def _check_command(
    host: Host,
    argv: list[str],
    path: str,
    description: str,
) -> tuple[CompletedText | None, str | None]:
    result, refusal = _run_openssl(host, argv)
    if refusal is not None:
        return None, refusal
    assert result is not None
    if result.returncode != 0:
        return None, _refusal(
            f"{description} failed for {path}: {command_detail(result)}",
            f"Replace or repair {path}, then re-run tls reload.",
        )
    return result, None


def certificate_address_problem(
    host: Host,
    address: str,
    *,
    after_reissue: str,
    after_withdrawal: str,
    retry: str,
) -> Problem | None:
    """Judge the placed certificate's address name with the caller's next steps.

    *retry* re-runs the caller's own command, for a check that could not run:
    nothing about the certificate is known then, so neither branch applies.
    """

    # Withdrawing the key cannot help a certificate that is absent or unreadable:
    # the web front needs that file either way, so those refusals offer the repair.
    reissue = (
        "Install a certificate covering the hostname and https_address as described in "
        f"docs/runbooks/office-services-setup.md §4, {after_reissue}."
    )
    fix = f"{reissue} Or remove https_address from /etc/gideon/site.yaml, {after_withdrawal}."
    openssl_fix = f"{_OPENSSL_REINSTALL}, {retry}."
    try:
        exists = host.exists(CERT_PATH)
    except OSError:
        return Problem(f"TLS file is unreadable for the https_address check: {CERT_PATH}", reissue)
    if not exists:
        return Problem(f"TLS file is missing for the https_address check: {CERT_PATH}", reissue)
    try:
        result = host.run(
            ["openssl", "x509", "-in", CERT_PATH, "-noout", "-checkip", address],
            input="",
            timeout=_OPENSSL_TIMEOUT,
        )
    except subprocess.SubprocessError:
        return Problem("openssl did not finish the https_address certificate check", openssl_fix)
    except OSError:
        return Problem("could not run openssl for the https_address certificate check", openssl_fix)
    if result.returncode == 127:
        return Problem("openssl is not available for the https_address certificate check", openssl_fix)
    if result.returncode != 0:
        return Problem(
            f"certificate check for https_address failed (openssl exit {result.returncode})",
            reissue,
        )
    # Like -checkhost, -checkip can exit zero while reporting a mismatch.
    if "does match" not in result.stdout.lower():
        return Problem(f"certificate does not match https_address: {CERT_PATH}", fix)
    return None


def validate_material(
    host: Host, hostname: str, *, address: str | None = None
) -> tuple[str, ...]:
    """Validate the placed certificate, key, and CA without reading key bytes."""

    errors: list[str] = []
    for path in (CERT_PATH, KEY_PATH, CA_PATH):
        if not host.exists(path):
            errors.append(
                _refusal(
                    f"TLS file is missing: {path}",
                    f"Place the required TLS material at {path}, then re-run tls reload.",
                )
            )
    if errors:
        return tuple(errors)

    cert, refusal = _check_command(
        host,
        ["openssl", "x509", "-in", CERT_PATH, "-noout"],
        CERT_PATH,
        "certificate parsing",
    )
    if refusal is not None:
        errors.append(refusal)
    # -passin pass: with an empty password: an encrypted key fails here with a
    # refusal instead of prompting — Caddy needs an unencrypted key anyway.
    key, refusal = _check_command(
        host,
        ["openssl", "pkey", "-in", KEY_PATH, "-noout", "-passin", "pass:"],
        KEY_PATH,
        "key parsing",
    )
    if refusal is not None:
        errors.append(refusal)

    if cert is not None and key is not None:
        cert_public, refusal = _check_command(
            host,
            ["openssl", "x509", "-in", CERT_PATH, "-noout", "-pubkey"],
            CERT_PATH,
            "certificate public-key extraction",
        )
        if refusal is not None:
            errors.append(refusal)
        key_public, refusal = _check_command(
            host,
            ["openssl", "pkey", "-in", KEY_PATH, "-pubout", "-passin", "pass:"],
            KEY_PATH,
            "key public-key extraction",
        )
        if refusal is not None:
            errors.append(refusal)
        if (
            cert_public is not None
            and key_public is not None
            and cert_public.stdout != key_public.stdout
        ):
            errors.append(
                _refusal(
                    f"certificate public key does not match {KEY_PATH}",
                    f"Replace {CERT_PATH} or {KEY_PATH} with a matching pair, then re-run tls reload.",
                )
            )

    if cert is not None:
        _, refusal = _check_command(
            host,
            ["openssl", "verify", "-CAfile", CA_PATH, CERT_PATH],
            CA_PATH,
            "certificate chain verification",
        )
        if refusal is not None:
            errors.append(refusal)
        name_result, refusal = _check_command(
            host,
            ["openssl", "x509", "-in", CERT_PATH, "-noout", "-checkhost", hostname],
            CERT_PATH,
            f"certificate hostname check for {hostname}",
        )
        if refusal is not None:
            errors.append(refusal)
        elif name_result is not None and "does match" not in name_result.stdout.lower():
            errors.append(
                _refusal(
                    f"certificate does not match hostname {hostname}: {CERT_PATH}",
                    f"Replace {CERT_PATH} with a certificate covering {hostname}, then re-run tls reload.",
                )
            )
        if address is not None:
            problem = certificate_address_problem(
                host,
                address,
                after_reissue=f"then re-run {report.command('tls reload')}",
                retry=f"then re-run {report.command('tls reload')}",
                after_withdrawal=(
                    f"run {report.command('render')}, then re-run {report.command('tls reload')}, "
                    f"then run {report.command('apply')} if the address had been applied"
                ),
            )
            if problem is not None:
                errors.append(_refusal(problem.problem, problem.fix))
        _, refusal = _check_command(
            host,
            ["openssl", "x509", "-in", CERT_PATH, "-noout", "-checkend", "0"],
            CERT_PATH,
            "certificate expiry check",
        )
        if refusal is not None:
            errors.append(refusal)
    return tuple(errors)


def _fingerprint(stdout: str) -> str | None:
    match = _FINGERPRINT.search(stdout)
    if match is None:
        return None
    return match.group(1).replace(":", "").lower()


def _probe_failure(detail: str, fix: str | None = None) -> ProbeResult:
    return ProbeResult(False, detail, _caddy_fix() if fix is None else fix)


def _address_probe_fix() -> str:
    return (
        f"Run {report.command('apply')}, then read Caddy's logs with "
        f"{stack.logs_fix(_RENDERED_DIR, 'caddy')}."
    )


def _served_problem(
    problem: str,
    address: str | None,
    *,
    detail: str | None = None,
    tool_failure: bool = False,
) -> Problem:
    # OpenSSL's diagnostics (and timeout exceptions' argv) can carry the address.
    if address is not None:
        fix = _address_probe_fix()
        if tool_failure:
            fix = f"{_OPENSSL_REINSTALL}. {fix}"
        return Problem(f"{problem} for the address origin", fix)
    return Problem(
        problem if detail is None else f"{problem}: {detail}",
        _OPENSSL_FIX if tool_failure else _caddy_fix(),
    )


def _served_certificate(
    host: Host,
    *,
    connect: str,
    hostname: str,
    cafile: PathLike,
    address: str | None = None,
) -> str | Problem:
    """Return the PEM certificate served at *connect* through the bounded handshake."""

    verification = (
        ["-servername", hostname, "-verify_hostname", hostname]
        if address is None
        else ["-noservername", "-verify_ip", address]
    )
    handshake_argv = [
        "openssl",
        "s_client",
        "-connect",
        connect,
        *verification,
        "-CAfile",
        str(cafile),
        "-verify_return_error",
    ]
    try:
        handshake = host.run(
            handshake_argv,
            input="",
            timeout=_PROBE_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return _served_problem(
            "could not run openssl s_client", address, detail=str(exc), tool_failure=True
        )
    if handshake.returncode == 127:
        return _served_problem("openssl is not available", address, tool_failure=True)
    if handshake.returncode != 0:
        return _served_problem(
            HANDSHAKE_FAILED, address, detail=command_detail(handshake)
        )
    match = _CERTIFICATE_BLOCK.search(handshake.stdout)
    if match is None:
        return _served_problem("HTTPS ingress probe returned no certificate", address)
    return match.group(0)


def served_fingerprint(
    host: Host,
    *,
    connect: str,
    hostname: str,
    cafile: PathLike,
    address: str | None = None,
) -> str | Problem:
    """Return the SHA-256 fingerprint of the certificate served at *connect*."""

    certificate = _served_certificate(
        host, connect=connect, hostname=hostname, cafile=cafile, address=address
    )
    if isinstance(certificate, Problem):
        return certificate
    try:
        served = host.run(
            ["openssl", "x509", "-noout", "-fingerprint", "-sha256"],
            input=certificate,
            timeout=_OPENSSL_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return _served_problem(
            "could not run openssl x509", address, detail=str(exc), tool_failure=True
        )
    if served.returncode == 127:
        return _served_problem("openssl is not available", address, tool_failure=True)
    if served.returncode != 0:
        return _served_problem(
            "served certificate fingerprint failed", address, detail=command_detail(served)
        )
    fingerprint = _fingerprint(served.stdout)
    if fingerprint is None:
        return _served_problem("served certificate returned no SHA-256 fingerprint", address)
    return fingerprint


def served_expiry(
    host: Host,
    *,
    connect: str,
    hostname: str,
    cafile: PathLike,
) -> datetime | Problem:
    """Return the UTC expiry of the leaf certificate served at *connect*."""

    certificate = _served_certificate(
        host, connect=connect, hostname=hostname, cafile=cafile
    )
    if isinstance(certificate, Problem):
        return certificate
    try:
        served = host.run(
            ["openssl", "x509", "-noout", "-enddate"],
            input=certificate,
            timeout=_OPENSSL_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return Problem(f"could not run openssl x509: {exc}", _OPENSSL_FIX)
    if served.returncode == 127:
        return Problem("openssl is not available", _OPENSSL_FIX)
    if served.returncode != 0:
        return Problem(
            f"served certificate expiry failed: {command_detail(served)}",
            _caddy_fix(),
        )
    line = next(
        (line.strip() for line in served.stdout.splitlines() if line.startswith("notAfter=")),
        None,
    )
    if line is None:
        return Problem("served certificate returned no expiry date", _caddy_fix())
    date_text = line.removeprefix("notAfter=")
    if not date_text.endswith(" GMT"):
        return Problem("served certificate returned an invalid expiry date", _caddy_fix())
    try:
        expiry = datetime.strptime(
            date_text.removesuffix(" GMT") + " +0000", "%b %d %H:%M:%S %Y %z"
        )
    except ValueError:
        return Problem("served certificate returned an invalid expiry date", _caddy_fix())
    return expiry.astimezone(UTC)


def file_fingerprint(host: Host, path: PathLike) -> str | Problem:
    """Return the SHA-256 fingerprint of a certificate file through Host."""

    certificate = str(path)
    try:
        result = host.run(
            ["openssl", "x509", "-in", certificate, "-noout", "-fingerprint", "-sha256"],
            input="",
            timeout=_OPENSSL_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return Problem(f"could not run openssl x509: {exc}", _OPENSSL_FIX)
    if result.returncode == 127:
        return Problem("openssl is not available", _OPENSSL_FIX)
    if result.returncode != 0:
        return Problem(
            f"placed certificate fingerprint failed: {command_detail(result)}",
            f"Replace {certificate}, then re-run tls reload.",
        )
    fingerprint = _fingerprint(result.stdout)
    if fingerprint is None:
        return Problem("placed certificate returned no SHA-256 fingerprint", _caddy_fix())
    return fingerprint


def _probe_address_route(
    address: str,
    *,
    connect_address: str,
    connect_port: int,
    cafile: PathLike,
    connection_factory: Callable[..., http.client.HTTPSConnection],
) -> Problem | None:
    """Check the ingress's own redirect, independent of upstream health."""

    fix = _address_probe_fix()
    try:
        context = ssl.create_default_context(cafile=str(cafile))
    except OSError:
        return Problem("could not load the site CA for the address origin", fix)
    try:
        connection = connection_factory(
            connect_address, connect_port, context=context,
            server_hostname=address, timeout=_PROBE_TIMEOUT,
        )
        with closing(connection):
            connection.request("GET", "/grafana", headers={"Host": address})
            with closing(connection.getresponse()) as response:
                if response.status == 200:
                    return Problem("the web front is not serving the address origin", fix)
                if response.status not in (301, 302, 303, 307, 308):
                    return Problem(
                        f"the address origin returned HTTP {response.status} instead of a redirect", fix
                    )
                if response.getheader("Location") != "/grafana/":
                    return Problem("the address origin did not redirect /grafana to /grafana/", fix)
    except (OSError, http.client.HTTPException):
        return Problem("HTTPS request to the address origin failed", fix)
    return None


def probe_ingress(
    host: Host,
    hostname: str,
    *,
    attempts: int = _PROBE_ATTEMPTS,
    sleep: Callable[[float], None] = time.sleep,
    connect_address: str = "127.0.0.1",
    connect_port: int = 443,
    cafile: PathLike = CA_PATH,
    leaf_path: PathLike = CERT_PATH,
    address: str | None = None,
    connection_factory: Callable[..., http.client.HTTPSConnection] | None = None,
) -> ProbeResult:
    """Verify the local HTTPS chain and that Caddy serves the placed leaf.

    A failed handshake is retried up to *attempts* times, one second apart,
    because a just-recreated container needs a moment to bind 443.  A served
    certificate whose fingerprint differs from the placed file is never
    retried — that is a wrong certificate, not a slow start.
    The address origin, when set, gets one handshake and one route check
    after the hostname origin has passed.
    """

    total = max(attempts, 1)
    connect = f"{connect_address}:{connect_port}"
    served: str | Problem
    for attempt in range(1, total + 1):
        served = served_fingerprint(
            host,
            connect=connect,
            hostname=hostname,
            cafile=cafile,
        )
        if isinstance(served, str):
            break
        if not served.problem.startswith(HANDSHAKE_FAILED):
            return _probe_failure(served.problem, served.fix)
        if attempt == total:
            return _probe_failure(
                f"HTTPS ingress probe failed after {total} attempts: {served.problem.split(': ', 1)[-1]}"
            )
        sleep(_PROBE_RETRY_SECONDS)

    placed = file_fingerprint(host, leaf_path)
    if isinstance(placed, Problem):
        return _probe_failure(placed.problem, placed.fix)
    if served != placed:
        return _probe_failure(
            f"served certificate fingerprint does not match {leaf_path}"
        )
    if address is not None:
        address_served = served_fingerprint(
            host, connect=connect, hostname=hostname, cafile=cafile, address=address
        )
        if isinstance(address_served, Problem):
            return _probe_failure(address_served.problem, address_served.fix)
        if address_served != placed:
            return _probe_failure(
                "served certificate fingerprint for the address origin does not match the placed certificate",
                _address_probe_fix(),
            )
        problem = _probe_address_route(
            address,
            connect_address=connect_address,
            connect_port=connect_port,
            cafile=cafile,
            connection_factory=connection_factory or SniHTTPSConnection,
        )
        if problem is not None:
            return _probe_failure(problem.problem, problem.fix)
        return ProbeResult(
            True, "Both HTTPS origins verified and their served certificates match the placed certificate", ""
        )
    return ProbeResult(
        True,
        f"HTTPS chain verified and served certificate matches {leaf_path}",
        "",
    )


def run_tls_reload(
    args: object,
    *,
    host: Host | None = None,
    site_path: PathLike = "/etc/gideon/site.yaml",
    rendered_dir: PathLike = _RENDERED_DIR,
) -> int:
    """Validate TLS, recreate Caddy, and verify the local HTTPS ingress."""

    del args
    io = host or RealHost()
    if io.geteuid() != 0:
        print(refusal("tls reload", "root is required.", _root_fix()), file=sys.stderr)
        return 1

    site_result = load_site(Path(site_path), host=io)
    if site_result.errors or site_result.config is None:
        print(render_site_errors(site_result.errors), file=sys.stderr)
        return 1
    output = Path(rendered_dir)
    compose_path = output / "compose.yaml"
    if not io.exists(compose_path):
        print(
            refusal("tls reload", f"rendered Compose file is missing: {compose_path}.", _apply_fix()),
            file=sys.stderr,
        )
        return 1

    site = site_result.config
    address = site.https_address or None
    material_errors = validate_material(io, site.hostname, address=address)
    if material_errors:
        print("\n".join(material_errors), file=sys.stderr)
        return 1
    print("material: ok — TLS material is valid")

    try:
        recreated = stack.force_recreate(io, rendered_dir, "caddy")
    except OSError as exc:
        detail: str | None = str(exc)
    else:
        detail = command_detail(recreated) if recreated.returncode != 0 else None
    if detail is not None:
        print(
            f"recreate: refuse — Caddy recreate failed: {detail}. "
            f"Fix: {_caddy_fix()}",
            file=sys.stdout,
        )
        return 1
    print("recreate: ok — caddy recreated")

    probe = probe_ingress(io, site.hostname, address=address)
    if not probe.ok:
        print(f"ingress: refuse — {probe.detail} Fix: {probe.fix}")
        return 1
    print(f"ingress: ok — {probe.detail}")
    return 0
