"""Read the rendered model pins and compare them with the installed release."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

import yaml  # type: ignore[import-untyped]

from gideon.host import models, report
from gideon.host.render.engine import MODEL_SERVERS
from gideon.host.report import Problem
from gideon.host.sysio import Host, PathLike

INSTALL_HOME: Final = Path("/opt/gideon")


@dataclass(frozen=True, slots=True)
class ServedPin:
    """One model server's role, service name, and rendered pin."""

    role: str
    service_name: str
    repo: str = field(repr=False)
    revision: str = field(repr=False)


def _rendered_problem(detail: str, path: Path) -> Problem:
    return Problem(detail, f"Run {report.command('apply')} to regenerate {path}, then retry.")


def _read_rendered_yaml(io: Host, path: Path, description: str) -> object:
    try:
        return yaml.safe_load(io.read_text(path))
    except (OSError, UnicodeDecodeError):
        return _rendered_problem(f"{description} is unavailable", path)
    except (yaml.YAMLError, ValueError, RecursionError):
        return _rendered_problem(f"{description} is invalid", path)


def served_pins(io: Host, rendered_dir: PathLike) -> tuple[ServedPin, ...] | Problem:
    """Read the model servers' repos and revisions in registry order."""

    path = Path(rendered_dir) / "compose.yaml"
    document = _read_rendered_yaml(io, path, "rendered Compose file")
    if isinstance(document, Problem):
        return document
    services = document.get("services") if isinstance(document, Mapping) else None
    if not isinstance(services, Mapping):
        return _rendered_problem("rendered Compose file has no services map", path)

    pins: list[ServedPin] = []
    for member in MODEL_SERVERS:
        if member.service_name not in services:
            continue
        service = services[member.service_name]
        command = service.get("command") if isinstance(service, Mapping) else None
        if not isinstance(command, list) or not command or not all(isinstance(token, str) for token in command):
            return _rendered_problem(f"rendered {member.service_name} command is invalid", path)
        flags = [index for index, token in enumerate(command[1:], start=1) if token == "--revision"]
        revision = command[flags[-1] + 1] if flags and flags[-1] + 1 < len(command) else ""
        if not revision or revision.startswith("-"):
            return _rendered_problem(f"rendered {member.service_name} command has no revision value", path)
        pins.append(ServedPin(member.role, member.service_name, command[0], revision))
    return tuple(pins)


def _rendered_profile(io: Host, rendered_dir: PathLike) -> str | Problem:
    path = Path(rendered_dir) / "manifest.yaml"
    document = _read_rendered_yaml(io, path, "rendered manifest")
    if isinstance(document, Problem):
        return document
    inputs = document.get("inputs") if isinstance(document, Mapping) else None
    profile = inputs.get("hardware_profile") if isinstance(inputs, Mapping) else None
    if not isinstance(profile, str) or not profile:
        return _rendered_problem("rendered manifest has no hardware profile name", path)
    return profile


def differing_pins(
    io: Host, rendered_dir: PathLike, *, install_home: PathLike = INSTALL_HOME,
) -> tuple[ServedPin, ...] | Problem:
    """Return the served pins missing from the installed release's profile."""

    pins = served_pins(io, rendered_dir)
    if isinstance(pins, Problem) or not pins:
        return pins
    name = _rendered_profile(io, rendered_dir)
    if isinstance(name, Problem):
        return name

    path = Path(install_home) / "models.lock"
    try:
        loaded = models.load_models_lock(path, host=io)
    except (TypeError, ValueError, RecursionError):
        # YAML construction can fail before the loader returns a result.
        loaded = None
    if loaded is None or loaded.errors or loaded.lock is None:
        return Problem(
            f"the installed models lock could not be loaded from {path}",
            f"Restore models.lock from the installed release checkout in {install_home}, then retry.",
        )
    profile = loaded.lock.profile(name)
    if profile is None:
        return pins

    differing: list[ServedPin] = []
    for pin in pins:
        installed = profile.model(pin.role)
        if installed is None or (pin.repo, pin.revision) != (installed.repo, installed.revision):
            differing.append(pin)
    return tuple(differing)
