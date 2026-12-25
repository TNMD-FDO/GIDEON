"""Validate the parse service's socket, writable directories and model snapshots."""

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final, NamedTuple

SOCKET_ENV: Final = "GIDEON_PARSE_SOCKET"
SCRATCH_ROOT_ENV: Final = "GIDEON_PARSE_SCRATCH_ROOT"
WRITABLE_LOCATIONS_ENV: Final = "GIDEON_PARSE_WRITABLE_LOCATIONS"
MODEL_SNAPSHOTS_ENV: Final = "GIDEON_PARSE_MODEL_SNAPSHOTS"
HUB_OFFLINE_ENV: Final = "HF_HUB_OFFLINE"
HUB_OFFLINE_VALUE: Final = "1"
_NAME_PART = r"[A-Za-z0-9_]+(?:[.-][A-Za-z0-9_]+)*"
_VIEW_FOLDER = re.compile(rf"{_NAME_PART}--{_NAME_PART}")
_FIX = "Fix: check the parse service's rendered environment and writable mounts."


class ParseSettingsError(ValueError):
    """A content-free, actionable startup refusal."""


class ModelSnapshot(NamedTuple):
    folder: str
    path: str
    files: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Settings:
    socket_path: Path
    scratch_root: Path
    writable_locations: tuple[Path, ...]
    model_snapshots: tuple[ModelSnapshot, ...] = ()


def read_model_snapshots(value: str) -> tuple[ModelSnapshot, ...]:
    """Read ordered [folder, snapshot, files] triples without probing the mount."""

    refusal = ParseSettingsError(
        f"Environment variable {MODEL_SNAPSHOTS_ENV} must list valid model snapshots. {_FIX}"
    )
    try:
        entries = json.loads(value)
    except (ValueError, RecursionError):
        raise refusal from None
    if not isinstance(entries, list) or not entries:
        raise refusal
    snapshots = []
    folders: set[str] = set()
    for entry in entries:
        if not isinstance(entry, list) or len(entry) != 3:
            raise refusal
        folder, path, files = entry
        if not isinstance(folder, str) or not _VIEW_FOLDER.fullmatch(folder) or folder in folders:
            raise refusal
        folders.add(folder)
        if not isinstance(path, str) or "\0" in path or not Path(path).is_absolute():
            raise refusal
        if not isinstance(files, list) or not files:
            raise refusal
        seen: set[Path] = set()
        for file in files:
            if not isinstance(file, str) or not file.strip() or "\0" in file:
                raise refusal
            relative = Path(file)
            if (
                not relative.parts
                or relative.is_absolute()
                or ".." in relative.parts
                or relative in seen
            ):
                raise refusal
            seen.add(relative)
        snapshots.append(ModelSnapshot(folder, path, tuple(files)))
    return tuple(snapshots)


def write_model_snapshots(snapshots: tuple[ModelSnapshot, ...]) -> str:
    """Encode validated entries for a parse child in their original order."""

    return json.dumps(snapshots, separators=(",", ":"))


def _path(value: str, name: str) -> Path:
    if not value.strip():
        raise ParseSettingsError(
            f"Environment variable {name} is missing or empty. {_FIX}"
        )
    if "\0" in value or not Path(value).is_absolute():
        raise ParseSettingsError(
            f"Environment variable {name} must contain absolute paths. {_FIX}"
        )
    # Linux treats repeated leading slashes as the same absolute path.
    return Path(os.path.abspath("/" + value.lstrip("/")))


def load_socket_path(environ: Mapping[str, str] | None = None) -> Path:
    """Read the socket path used by the service and the health probe."""

    values = os.environ if environ is None else environ
    return _path(values.get(SOCKET_ENV, ""), SOCKET_ENV)


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    """Read the rendered paths without including their values in refusals."""

    values = os.environ if environ is None else environ
    socket_path = load_socket_path(values)
    scratch_root = _path(values.get(SCRATCH_ROOT_ENV, ""), SCRATCH_ROOT_ENV)
    writable = tuple(
        dict.fromkeys(
            _path(part.strip(), WRITABLE_LOCATIONS_ENV)
            for part in values.get(WRITABLE_LOCATIONS_ENV, "").split(",")
        )
    )
    if Path("/") in writable:
        raise ParseSettingsError(
            f"Environment variable {WRITABLE_LOCATIONS_ENV} must name dedicated directories. {_FIX}"
        )
    if any(location.is_relative_to(socket_path) for location in writable):
        raise ParseSettingsError(
            f"Environment variable {SOCKET_ENV} overlaps a writable directory. {_FIX}"
        )
    for directory, name in (
        (scratch_root, SCRATCH_ROOT_ENV),
        (socket_path.parent, SOCKET_ENV),
    ):
        if directory not in writable:
            raise ParseSettingsError(
                f"Environment variable {WRITABLE_LOCATIONS_ENV} must include the directory for {name}. {_FIX}"
            )
    snapshots = (
        read_model_snapshots(values[MODEL_SNAPSHOTS_ENV])
        if MODEL_SNAPSHOTS_ENV in values
        else ()
    )
    return Settings(socket_path, scratch_root, writable, snapshots)
