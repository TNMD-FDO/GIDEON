"""Read the hosted toolchain pins and compare them with the watch's runner."""

import os
import re
import sys
from pathlib import Path

from gideon.host.sysio import Host
from tools.pinwatch.paths import TOOLCHAIN_CHECK_PATH, TOOLCHAIN_PINS_PATH

_VERSION = r"[0-9]+\.[0-9]+\.[0-9]+"
_GRAMMAR = {
    "BASE": r"docker\.io/library/ubuntu:[0-9]{2}\.[0-9]{2}",
    "BASE_DIGEST": r"sha256:[0-9a-f]{64}",
    "PYTHON_VERSION": _VERSION,
    "PYTHON_URL": (
        rf"https://github\.com/actions/python-versions/releases/download/{_VERSION}-[0-9]+/"
        rf"python-{_VERSION}-linux-[0-9]{{2}}\.[0-9]{{2}}-x64\.tar\.gz"
    ),
    "PYTHON_SHA256": r"[0-9a-f]{64}",
    "GIT_VERSION": _VERSION,
    "GIT_COMMIT": r"[0-9a-f]{40}",
}


def read_pins(text: str) -> dict[str, str]:
    """Validate a single reading, naming the offending line or end of file."""
    pins: dict[str, str] = {}
    lines = text.splitlines()
    for number, line in enumerate(lines, 1):
        key, separator, value = line.partition("=")
        where = f"pins line {number} ({key or 'empty key'})"
        if not separator:
            raise ValueError(f"{where} lacks '='")
        if key not in _GRAMMAR:
            raise ValueError(f"{where} is unknown")
        if key in pins:
            raise ValueError(f"{where} is duplicated")
        if not re.fullmatch(_GRAMMAR[key], value):
            raise ValueError(f"{where} has an invalid value")
        pins[key] = value
    for key in _GRAMMAR:
        if key not in pins:
            raise ValueError(f"pins line {len(lines) + 1} (end of file) missing {key}")
    return pins


def toolchain_row(host: Host, root: Path) -> tuple[str, bool] | None:
    """Report hosted drift once, outside the pin proposal and pull request loop."""
    path = root / TOOLCHAIN_PINS_PATH
    if not host.exists(path):
        return None
    if os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        return "hosted-toolchain: skipped — not on a GitHub-hosted runner", False

    try:
        pins = read_pins(host.read_text(path))
    except (OSError, ValueError) as error:
        return (
            f"hosted-toolchain: failed — cannot read {TOOLCHAIN_PINS_PATH}: {error}. "
            "Fix: Restore the toolchain pins in the checkout, then re-run the pin watch.",
            True,
        )

    image = " ".join(
        os.environ.get(key) or "unknown" for key in ("ImageOS", "ImageVersion")
    )
    differences = []
    for tool, command, prefix, pinned in (
        ("Python", (sys.executable, "--version"), "Python ", pins["PYTHON_VERSION"]),
        ("git", ("git", "--version"), "git version ", pins["GIT_VERSION"]),
    ):
        probe = " ".join(command)
        try:
            result = host.run(command)
        except OSError as error:
            differences.append(f"cannot run {probe} ({error}), pinned {tool} {pinned}")
            continue
        if result.returncode:
            differences.append(
                f"{probe} exited {result.returncode}, pinned {tool} {pinned}"
            )
            continue
        match = re.fullmatch(rf"{prefix}({_VERSION})", result.stdout.strip())
        if not match:
            differences.append(f"cannot read {probe}, pinned {tool} {pinned}")
        elif match[1] != pinned:
            differences.append(f"{tool} hosted {match[1]}, pinned {pinned}")
    if differences:
        return (
            f"hosted-toolchain: failed — {image} | {' | '.join(differences)}. "
            "Fix: Open a workflow ticket to move the pins (versions, CPython asset URL "
            f"and SHA-256, git tag commit) and run {TOOLCHAIN_CHECK_PATH}.",
            True,
        )
    return (
        f"hosted-toolchain: current — {image} | Python {pins['PYTHON_VERSION']} | git {pins['GIT_VERSION']}",
        False,
    )
