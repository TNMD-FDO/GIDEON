"""Resolve an image's wheels on its mirrored base and replace its hashed build files."""

import json
import re
import stat
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from urllib.parse import unquote, urlsplit

from gideon.host import report
from gideon.host.cotenants import OWNERSHIP_PREFIX
from gideon.host.images import BuiltImagePin, RegistryTarget
from gideon.host.report import Problem
from gideon.host.sysio import Host, ReadBytesHost
from tools.imagebuild.build import (
    PROXY_ARGS,
    _child_env,
    docker_error,
    registry_repository,
)
from tools.ownership import sudo_ids
from tools.pinwatch import pypi
from tools.pinwatch.fetch import Fetcher, FetchError

_PYPI_HOST = "files.pythonhosted.org"
WHEEL_HOSTS: Final = {_PYPI_HOST, "download.pytorch.org", "download-r2.pytorch.org"}
_REVIEW = "Leave the proposal open and bring this package to the developer"
_REPORT_FIX = "Check pip's installation report on the mirrored base and retry"


@dataclass(frozen=True, slots=True)
class BuildFile:
    """One index and the packages installed from it."""

    filename: str
    index: str
    description: str
    packages: frozenset[str] = frozenset()
    local: str = ""


@dataclass(frozen=True, slots=True)
class Resolution:
    """A watched argument, its two generated files and the files carried unchanged."""

    argument: str
    project: str
    extras: tuple[str, ...]
    ordinary: BuildFile
    named: BuildFile
    carried: tuple[str, ...]


RESOLUTIONS: Final[Mapping[str, Resolution]] = {
    "gideon-parse": Resolution(
        "DOCLING_VERSION", "docling", ("rapidocr", "onnxruntime"),
        BuildFile("requirements.txt", pypi.PYPI_INDEX_ROOT, "PyPI"),
        BuildFile(
            "requirements-torch.txt", "https://download.pytorch.org/whl/cpu",
            "PyTorch's CPU index", frozenset({"torch", "torchvision"}), "cpu",
        ),
        carried=("model-files.txt", "fetch-models.py"),
    ),
}


@dataclass(frozen=True, slots=True)
class Wheel:
    """The installation report's evidence for one wheel."""

    name: str
    version: str
    host: str
    filename: str
    sha256: str | None
    extras: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ResolveResult:
    """The written files and index differences, or an operator refusal."""

    files: tuple[tuple[str, int, bool], ...] = ()
    notes: tuple[str, ...] = ()
    cpu_count: int = 0
    problem: str | None = None
    fix: str = ""
    refusal: bool = False


_INSTALL_FAILED = 10
_CHECK_FAILED = 11


def resolve_argv(
    pin: BuiltImagePin, resolution: Resolution, target: RegistryTarget,
    environment: Mapping[str, str],
) -> tuple[str, ...]:
    """Run pip on the mirrored base, reserving stdout for its JSON report.

    The install's log reaches stderr only when it fails, so a failed ``pip check``
    reads as its own lines alone.
    """

    script = (
        "pip --isolated install --ignore-installed --only-binary=:all: --no-cache-dir "
        f"--index-url {resolution.ordinary.index} --extra-index-url {resolution.named.index} "
        f'--report /tmp/report.json "$1" >/tmp/install.log 2>&1 '
        f"|| {{ cat /tmp/install.log >&2; exit {_INSTALL_FAILED}; }}; "
        f"pip check >&2 || exit {_CHECK_FAILED}; "
        "cat /tmp/report.json"
    )
    requirement = f"{resolution.project}[{','.join(resolution.extras)}]=={pin.build_args[resolution.argument]}"
    return (
        "docker", "run", "--rm", "--name", f"{OWNERSHIP_PREFIX}-resolve-{pin.name}",
        *(item for name in PROXY_ARGS if name in environment for item in ("--env", name)),
        "--entrypoint", "/bin/sh", f"{registry_repository(target, pin.name)}@{pin.base_digest}",
        "-c", script, "resolve", requirement,
    )


def _digest(archive: Mapping[str, object]) -> str | None:
    hashes = archive.get("hashes")
    digest = hashes.get("sha256") if isinstance(hashes, Mapping) else None
    legacy = archive.get("hash")
    if digest is None and isinstance(legacy, str) and legacy.startswith("sha256="):
        digest = legacy.removeprefix("sha256=")
    if isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest):
        return digest
    return None


def read_report(stdout: str) -> list[Wheel] | Problem:
    """Read pip's archive downloads and the extras their metadata declares."""

    try:
        document = json.loads(stdout)
    except ValueError:
        return Problem("unreadable pip installation report", _REPORT_FIX)
    if not isinstance(document, dict) or not isinstance(document.get("install"), list):
        return Problem("pip installation report has no install list", _REPORT_FIX)
    wheels: list[Wheel] = []
    for number, item in enumerate(document["install"]):
        if not isinstance(item, dict) or not isinstance(item.get("metadata"), dict):
            return Problem(f"pip install[{number}] has no metadata", _REPORT_FIX)
        metadata = item["metadata"]
        name = metadata.get("name")
        version = metadata.get("version")
        extras = metadata.get("provides_extra", [])
        if not isinstance(name, str) or not isinstance(version, str):
            return Problem(f"pip install[{number}] has no name or version", _REPORT_FIX)
        name = pypi.normalize_project(name)
        if not isinstance(extras, list) or not all(isinstance(extra, str) for extra in extras):
            return Problem(f"{name} has invalid provides_extra metadata", _REPORT_FIX)
        download = item.get("download_info")
        if item.get("is_direct") or not isinstance(download, dict):
            return Problem(f"{name} is a direct or missing download", _REVIEW)
        archive = download.get("archive_info")
        url = download.get("url")
        if not isinstance(archive, dict) or not isinstance(url, str):
            return Problem(f"{name} has no archive information or URL", _REPORT_FIX)
        try:
            parsed = urlsplit(url)
            filename = unquote(parsed.path.rsplit("/", 1)[-1], errors="strict")
        except ValueError:
            return Problem(f"{name} has an invalid wheel URL", _REPORT_FIX)
        if parsed.scheme != "https" or not filename.endswith(".whl") or "/" in filename:
            return Problem(f"{name} is not an HTTPS wheel download", _REVIEW)
        wheels.append(Wheel(
            name, version, parsed.hostname or "", filename, _digest(archive),
            tuple(pypi.normalize_project(extra) for extra in extras),
        ))
    return wheels


def _partition(
    wheels: Sequence[Wheel], resolution: Resolution, version: str,
) -> tuple[list[Wheel], list[Wheel]] | Problem:
    by_name: dict[str, Wheel] = {}
    for wheel in wheels:
        if not re.fullmatch("[a-z0-9]+(?:-[a-z0-9]+)*", wheel.name):
            return Problem(f"invalid package name {wheel.name!r}", _REVIEW)
        if not re.fullmatch(r"[0-9][A-Za-z0-9.!_+-]*", wheel.version) or pypi.version_order(wheel.version) is None:
            return Problem(f"{wheel.name} has an invalid version {wheel.version!r}", _REVIEW)
    for wheel in wheels:
        if wheel.name in by_name:
            return Problem(f"repeated normalized package name {wheel.name}", _REVIEW)
        by_name[wheel.name] = wheel
    for wheel in wheels:
        if wheel.host not in WHEEL_HOSTS:
            return Problem(f"{wheel.name} has an unknown wheel host {wheel.host!r}", _REVIEW)
    project = by_name.get(resolution.project)
    if project is None or project.version != version:
        return Problem(f"expected {resolution.project}=={version} in pip's resolution", "Check images.lock and retry")
    for extra in resolution.extras:
        if pypi.normalize_project(extra) not in project.extras:
            return Problem(
                f"{project.name} {version} does not declare the requested extra {extra}",
                "Leave the proposal open and bring the dropped extra to the developer",
            )
    required = resolution.named.packages
    missing = required.difference(by_name)
    if missing:
        return Problem(f"missing required package {min(missing)}", _REVIEW)
    named = [by_name[name] for name in sorted(required)]
    for wheel in named:
        if wheel.version.partition("+")[2] != resolution.named.local:
            return Problem(f"{wheel.name} {wheel.version} lacks +{resolution.named.local}", _REVIEW)
        if wheel.sha256 is None:
            return Problem(f"{wheel.name} has no SHA-256 in pip's report", _REVIEW)
    ordinary = [wheel for wheel in wheels if wheel.name not in required]
    for wheel in ordinary:
        if "+" in wheel.version:
            return Problem(f"{wheel.name} {wheel.version} has a local segment", _REVIEW)
    return ordinary, named


def _published(fetcher: Fetcher, wheel: Wheel) -> str | Problem:
    try:
        listing = pypi.pypi_wheel(fetcher, wheel.name, wheel.filename)
    except FetchError:
        return Problem(f"cannot read PyPI's index for {wheel.name}", "Check egress to PyPI and retry")
    label = f"{wheel.name} {wheel.version} as {wheel.filename}"
    if not listing.listed:
        return Problem(f"PyPI does not serve {label}", _REVIEW)
    if listing.yanked:
        return Problem(f"PyPI has yanked {label}", _REVIEW)
    if listing.sha256 is None:
        return Problem(f"PyPI publishes no SHA-256 for {label}", _REVIEW)
    if wheel.host == _PYPI_HOST:
        if wheel.sha256 is None:
            return Problem(f"{wheel.name} has no SHA-256 in pip's report", _REVIEW)
        if wheel.sha256 != listing.sha256:
            return Problem(f"pip's SHA-256 differs from PyPI's for {label}", _REVIEW)
    return listing.sha256


def render(rule: BuildFile, pins: Mapping[str, str]) -> str:
    """Render a complete build file from requirement lines keyed by project."""

    lines = [
        "# A build input that images.lock names and hashes.",
        "# Regenerate this file whole. Never edit individual lines.",
        f"# Installs from {rule.description}.",
        f"--index-url {rule.index}",
        "--only-binary=:all:",
        "--require-hashes",
    ]
    lines.extend(pins[name] for name in sorted(pins))
    return "\n".join(lines) + "\n"


@dataclass(frozen=True, slots=True)
class _Original:
    """The content and metadata to restore if the pair cannot be completed."""

    content: bytes | str
    mode: int
    uid: int
    gid: int


def _original(host: Host, path: Path) -> _Original | None:
    if not host.exists(path):
        return None
    info = host.stat(path)
    content = host.read_bytes(path) if isinstance(host, ReadBytesHost) else host.read_text(path)
    return _Original(content, stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid)


def _restore(host: Host, path: Path, original: _Original | None) -> None:
    if original is None:
        host.unlink(path)
        return
    if isinstance(original.content, bytes):
        if hasattr(host, "write_bytes"):
            host.write_bytes(path, original.content, mode=original.mode)
        else:
            host.write_text(path, original.content.decode(), mode=original.mode)
    else:
        host.write_text(path, original.content, mode=original.mode)
    host.chown(path, original.uid, original.gid)


def _replace_pair(
    host: Host, originals: Mapping[Path, _Original | None], rendered: Mapping[Path, str],
) -> Problem | None:
    # A second resolution of this checkout may have written since the save; a
    # rollback over its output would leave a mixed pair, so nothing is replaced.
    for path, original in originals.items():
        try:
            unchanged = _original(host, path) == original
        except (OSError, UnicodeError):
            unchanged = False
        if not unchanged:
            return Problem(
                f"{path} changed while the set was resolved; another resolution may have written it",
                "Run the command again once no other resolution of this checkout runs",
            )
    owner = sudo_ids()
    replaced: list[Path] = []
    try:
        for path, text in rendered.items():
            host.write_text(path, text)
            replaced.append(path)
            if owner is not None:
                host.chown(path, *owner)
    except (OSError, ValueError, OverflowError) as exc:
        failure = f"cannot replace or hand back {path.name} ({type(exc).__name__})"
        different: list[str] = []
        for saved in reversed(replaced):
            try:
                _restore(host, saved, originals[saved])
            except (OSError, ValueError, OverflowError):
                # A failed hand-back can still leave the original owner in place.
                try:
                    if _original(host, saved) == originals[saved]:
                        continue
                except (OSError, ValueError):
                    pass
                different.append(str(saved))
        if different:
            paths = ", ".join(different)
            return Problem(
                f"{failure}; restoration failed for {paths}",
                f"Restore {paths} from the original checkout and retry",
            )
        return Problem(
            f"{failure}; both files are as the run found them",
            "Check write and ownership permissions on the build files and retry",
        )
    return None


def _container_problem(
    result: subprocess.CompletedProcess[str], environment: Mapping[str, str], to: str | None,
) -> ResolveResult:
    # Docker's error formatter and pip's diagnostics both include the child's output.
    def redact(text: str) -> str:
        for value in environment.values():
            if value:
                text = text.replace(value, "[redacted]")
        return text

    detail = redact(report.command_detail(result))
    if result.returncode == _INSTALL_FAILED:
        # pip's install log runs to hundreds of lines; its ERROR lines carry the cause.
        errors = [line for line in result.stderr.splitlines() if line.startswith("ERROR:")]
        detail = redact(" ".join(errors)) if errors else detail
        return ResolveResult(
            problem=f"pip resolution failed: {detail}",
            fix="Check the proposed version and wheel availability on both indexes, then retry",
        )
    if result.returncode == _CHECK_FAILED:
        return ResolveResult(problem=f"pip check failed: {detail}", fix=_REVIEW)
    fix = "Check Docker and retry, removing a leftover resolution container only after its run ends"
    if any(marker in detail.lower() for marker in (
        "manifest unknown", "manifest not found", "not found", "pull access denied", "no such image",
    )):
        destination = f" --to {to}" if to else ""
        fix = f"Run {report.command('registry mirror')}{destination} from this checkout and retry"
    error = docker_error("run", result, fix=fix)
    message = redact(error.problem or "Docker run failed")
    return ResolveResult(problem=message, fix=error.fix, refusal=error.refusal)


def resolve(
    host: Host, fetcher: Fetcher, root: Path, pin: BuiltImagePin, resolution: Resolution,
    argv: Sequence[str], environment: Mapping[str, str], *, to: str | None = None,
) -> ResolveResult:
    """Save both originals before downloading, then replace the verified pair."""

    originals: dict[Path, _Original | None] = {}
    for rule in (resolution.ordinary, resolution.named):
        path = root / pin.build / rule.filename
        try:
            originals[path] = _original(host, path)
        except (OSError, UnicodeError) as exc:
            return ResolveResult(
                problem=f"cannot save {path} ({type(exc).__name__})",
                fix=f"Make {path} readable or remove it, then retry",
            )

    result = host.run(argv, env=_child_env(environment))
    if result.returncode != 0:
        return _container_problem(result, environment, to)
    wheels = read_report(result.stdout)
    if isinstance(wheels, Problem):
        return ResolveResult(problem=wheels.problem, fix=wheels.fix)
    groups = _partition(wheels, resolution, pin.build_args[resolution.argument])
    if isinstance(groups, Problem):
        return ResolveResult(problem=groups.problem, fix=groups.fix)
    ordinary, named = groups
    notes: list[str] = []
    cpu_count = 0
    pins: dict[str, str] = {}
    for wheel in ordinary:
        digest = _published(fetcher, wheel)
        if isinstance(digest, Problem):
            return ResolveResult(problem=digest.problem, fix=digest.fix)
        if wheel.host != _PYPI_HOST:
            cpu_count += 1
            if wheel.sha256 is not None and wheel.sha256 != digest:
                notes.append(f"{wheel.name} {wheel.version} differs on the CPU index; using PyPI's SHA-256")
        pins[wheel.name] = f"{wheel.name}=={wheel.version} --hash=sha256:{digest}"
    cpu_pins = {
        wheel.name: f"{wheel.name}=={wheel.version} --hash=sha256:{wheel.sha256}"
        for wheel in named
    }
    rendered: dict[Path, str] = {}
    files: list[tuple[str, int, bool]] = []
    for rule, lines in ((resolution.ordinary, pins), (resolution.named, cpu_pins)):
        path = root / pin.build / rule.filename
        text = render(rule, lines)
        rendered[path] = text
        original = originals[path]
        changed = original is None or original.content != (
            text.encode() if isinstance(original.content, bytes) else text
        )
        files.append((rule.filename, len(lines), changed))
    problem = _replace_pair(host, originals, rendered)
    if problem:
        return ResolveResult(problem=problem.problem, fix=problem.fix)
    return ResolveResult(tuple(files), tuple(notes), cpu_count)
