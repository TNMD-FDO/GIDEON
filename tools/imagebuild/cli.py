"""Command-line orchestration for ``python3 -m tools.imagebuild``."""

import argparse
import shlex
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

from gideon.host.egress import load_egress_allowlist
from gideon.host.egress import render_errors as render_egress_errors
from gideon.host.images import (
    BuiltImagePin,
    ProxyEnvironment,
    compute_inputs_digest,
    load_image_lock,
    parse_registry,
    proxy_environment,
)
from gideon.host.images import (
    render_errors as render_image_errors,
)
from gideon.host.report import Problem
from gideon.host.site import SiteConfig, load_site
from gideon.host.sysio import Host, PathLike, RealHost
from tools.imagebuild.build import (
    BuildPlan,
    build,
    build_file_digests,
    build_plan,
    check,
    prune,
    read_build_files,
    record,
)
from tools.imagebuild.resolve import RESOLUTIONS, resolve, resolve_argv
from tools.pinwatch.fetch import Fetcher, FetchError, UrllibFetcher

_SITE_PATH: PathLike = "/etc/gideon/site.yaml"
_EGRESS_FIX = "allow these hosts from the box, or set egress_proxy"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python3 -m tools.imagebuild")
    parser.add_argument("name")
    parser.add_argument("--to", metavar="REGISTRY")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true")
    mode.add_argument(
        "--resolve", action="store_true",
        help="resolve the image's package set and write its hashed build files",
    )
    parser.add_argument("--dry-run", action="store_true")
    return parser


def _proxies(variables: Mapping[str, str]) -> dict[str, str]:
    """The ``ProxyHandler`` mapping for the resolved proxy variables (empty without a proxy)."""

    return {
        scheme: variables[name]
        for scheme, name in (("http", "HTTP_PROXY"), ("https", "HTTPS_PROXY"))
        if name in variables
    }


def _refusal(problem: object, fix: str) -> str:
    return f"tools.imagebuild: {problem}. Fix: {fix}"


def _row(name: str, status: str, detail: str, fix: str = "") -> str:
    suffix = f" Fix: {fix}" if fix else ""
    return f"{name}: {status} — {detail}{suffix}"


def _site_and_target(
    io: Host, site_path: PathLike, destination: str | None
) -> tuple[SiteConfig | None, str | None]:
    site_result = load_site(Path(site_path), host=io)
    if destination is not None:
        return site_result.config, destination
    if site_result.errors or site_result.config is None:
        print(
            _refusal(
                "a destination registry is unavailable from the site file",
                "Pass --to <registry> or correct /etc/gideon/site.yaml",
            ),
            file=sys.stderr,
        )
        return None, None
    return site_result.config, site_result.config.registry


def _network(
    site: SiteConfig | None, io: Host, fetcher: Fetcher | None,
) -> tuple[Mapping[str, str], Fetcher] | None:
    """Use the same proxy for egress probes, wheel lookups and Docker."""
    proxy = ProxyEnvironment()
    if site is not None and site.egress_proxy:
        proxy = proxy_environment(site, io)
        if not proxy.ok:
            print(_refusal(proxy.problem or "proxy is unusable", proxy.fix), file=sys.stderr)
            return None
    return proxy.variables, fetcher or UrllibFetcher(proxies=_proxies(proxy.variables))


def _probe_egress(fetcher: Fetcher, root: Path, io: Host) -> list[str] | None:
    result = load_egress_allowlist(root / "config/egress.yaml", host=io)
    if result.errors or result.allowlist is None:
        print(render_egress_errors(result.errors), file=sys.stderr)
        return None
    group = result.allowlist.group("image-build")
    if group is None:
        print(_refusal("egress allowlist has no image-build group", "Edit config/egress.yaml"), file=sys.stderr)
        return None
    unreachable: list[str] = []
    for host in group.hosts:
        try:
            fetcher.get(host.probe_url)
        except FetchError:
            unreachable.append(host.host)
    return unreachable


def _egress_ready(fetcher: Fetcher, root: Path, io: Host) -> bool:
    unreachable = _probe_egress(fetcher, root, io)
    if unreachable:
        print(_refusal(f"unreachable egress hosts: {', '.join(unreachable)}", _EGRESS_FIX), file=sys.stderr)
    return unreachable == []


def _dockerfile(io: Host, path: Path) -> bytes | None:
    if not io.exists(path):
        print(_refusal(f"Dockerfile is missing: {path}", "Add the Dockerfile named by the built pin"), file=sys.stderr)
        return None
    try:
        return io.read_text(path).encode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        print(_refusal(f"Dockerfile is unreadable: {path} ({exc})", "Fix the Dockerfile"), file=sys.stderr)
        return None


def _print_result(name: str, result: object) -> int:
    refusal = bool(getattr(result, "refusal", False))
    problem = getattr(result, "problem", None)
    fix = getattr(result, "fix", "")
    if refusal:
        print(_refusal(problem or "Docker operation refused", fix), file=sys.stderr)
    else:
        print(_row(name, "failed", str(problem or "operation failed"), fix))
    return 1


def main(
    argv: Sequence[str] | None = None,
    *,
    host: Host | None = None,
    fetcher: Fetcher | None = None,
    root: Path | None = None,
    site_path: PathLike = _SITE_PATH,
) -> int:
    """Build, check, or resolve one lock pin with injectable Host and HTTP seams."""

    options = _parser().parse_args(argv)
    io = host or RealHost()
    checkout = root or Path(__file__).resolve().parents[2]
    result = load_image_lock(checkout / "images.lock", host=io)
    if result.errors or result.lock is None:
        print(render_image_errors(result.errors), file=sys.stderr)
        return 1
    pin = next((item for item in result.lock.images if item.name == options.name), None)
    if pin is None:
        print(_refusal(f"unknown image '{options.name}'", "Correct the image name in images.lock"), file=sys.stderr)
        return 1
    if not isinstance(pin, BuiltImagePin):
        print(_refusal(f"image '{pin.name}' is mirrored, not built", "Use a built pin in images.lock"), file=sys.stderr)
        return 1
    resolution = RESOLUTIONS.get(pin.name) if options.resolve else None
    if options.resolve and (
        resolution is None or pin.build_files != dict.fromkeys(
            (resolution.ordinary.filename, resolution.named.filename, *resolution.carried),
            resolution.argument,
        )
    ):
        print(_refusal(
            f"{pin.name} has no registered resolution matching its build files in images.lock",
            f"Use --resolve with {', '.join(sorted(RESOLUTIONS))} and its registered build files",
        ), file=sys.stderr)
        return 1
    if options.check and not pin.built:
        print(_refusal("built image is unbuilt", f"Build it with python3 -m tools.imagebuild {pin.name}"), file=sys.stderr)
        return 1
    site, destination = _site_and_target(io, site_path, options.to)
    if destination is None:
        return 1
    target = parse_registry(destination)
    if target is None:
        print(_refusal(f"registry destination is not usable: {destination}", "Correct the registry destination"), file=sys.stderr)
        return 1
    if resolution is not None:
        network = _network(site, io, fetcher)
        if network is None:
            return 1
        variables, http = network
        container = resolve_argv(pin, resolution, target, variables)
        if options.dry_run:
            print(_row(pin.name, "would resolve", shlex.join(container)))
            return 0
        if not _egress_ready(http, checkout, io):
            return 1
        resolved = resolve(io, http, checkout, pin, resolution, container, variables, to=options.to)
        if resolved.problem:
            print(_refusal(resolved.problem, resolved.fix), file=sys.stderr)
            return 1
        for note in resolved.notes:
            print(_row(pin.name, "note", note))
        if resolution.carried:
            files = ", ".join(resolution.carried)
            print(_row(pin.name, "note", f"If the RapidOCR pin moved, re-read {files}"))
        details = [
            f"{name}: {count} packages, {'changed' if changed else 'unchanged'}"
            for name, count, changed in resolved.files
        ]
        details.append(f"{resolved.cpu_count} ordinary packages from the CPU index")
        destination_arg = f" --to {options.to}" if options.to else ""
        details.append(f"next: python3 -m tools.imagebuild {pin.name}{destination_arg}")
        print(_row(pin.name, "resolved", "; ".join(details)))
        return 0
    dockerfile = _dockerfile(io, checkout / pin.build / "Dockerfile")
    if dockerfile is None:
        return 1
    build_files = read_build_files(io, checkout, pin)
    if isinstance(build_files, Problem):
        print(_refusal(build_files.problem, build_files.fix), file=sys.stderr)
        return 1
    file_digests = build_file_digests(build_files)
    network = _network(site, io, fetcher)
    if network is None:
        return 1
    variables, http = network
    plan: BuildPlan
    try:
        plan = build_plan(pin, target, checkout, file_digests, variables)
    except ValueError as exc:
        print(_refusal(exc, "Add a smoke command for this built image"), file=sys.stderr)
        return 1
    if options.dry_run:
        print(_row(pin.name, "would build", " ".join(plan.build_argv)))
        print(_row(
            pin.name,
            "would prune",
            f"{' '.join(plan.usage_argv)}, then {' '.join(plan.prune_argv)} "
            "id=^(<GIDEON's record ids>)$",
        ))
        return 0
    if options.check:
        report = check(io, target, pin, file_digests, plan.environment)
        if report.refusal:
            print(_refusal(report.problem, report.fix), file=sys.stderr)
            return 1
        if not report.ok:
            print(_row(pin.name, "failed", report.problem, report.fix))
            return 1
        print(_row(pin.name, "ok", plan.reference))
        return 0
    if not _egress_ready(http, checkout, io):
        return 1
    built = build(io, plan)
    if not built.ok:
        return _print_result(pin.name, built)
    assert built.digest is not None
    pruned = prune(io, plan)
    if not pruned.ok:
        print(_row(pin.name, "prune failed", pruned.problem or "cache prune failed", pruned.fix))
    elif pruned.named == 0:
        print(_row(pin.name, "pruned", "nothing to prune"))
    else:
        print(_row(
            pin.name,
            "pruned",
            f"{pruned.reclaimed} reclaimed from {pruned.pruned} of {pruned.named} records",
        ))
    inputs_digest = compute_inputs_digest(pin.base_digest, pin.build_args, dockerfile, build_files)
    recorded = record(io, checkout, pin, built.digest, inputs_digest)
    if not recorded.ok:
        return _print_result(pin.name, recorded)
    print(_row(pin.name, "built", f"{plan.repository}@{built.digest}; images.lock and tests/fixtures/render updated: commit them"))
    return 0 if pruned.ok else 1
