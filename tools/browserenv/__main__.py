"""Generate the browser lock on the box, or check the committed lock offline."""

import argparse
import hashlib
import json
import re
import shutil
import sys
import tempfile
import zipfile
from dataclasses import asdict
from importlib import metadata
from pathlib import Path
from urllib.request import urlopen

from packaging.tags import sys_tags
from packaging.utils import parse_wheel_filename

from gideon.evaluation.turns import chromium
from gideon.host import browserenv

LOCK = Path(__file__).with_name("lock.json")
PROJECTS = ("playwright", "greenlet", "pyee", "typing-extensions")


class Refusal(ValueError):
    """A diagnostic that can be printed without disclosing local paths."""


def _wheel(project: str, version: str) -> browserenv.Archive:
    """Choose the first compatible manylinux x86_64 or pure Python wheel."""
    with urlopen(f"https://pypi.org/pypi/{project}/{version}/json", timeout=60) as reply:
        listing = json.load(reply)
    wheels = {}
    for row in listing["urls"]:
        if row["packagetype"] != "bdist_wheel" or row["yanked"]:
            continue
        name, release, _, tags = parse_wheel_filename(row["filename"])
        if name != project or str(release) != version:
            raise Refusal(f"unexpected wheel for {project}")
        archive = browserenv.Archive(row["url"], row["size"], row["digests"]["sha256"], "wheel")
        if archive.name != row["filename"]:
            raise Refusal(f"unexpected download name for {project}")
        for tag in tags:
            wheels[tag] = archive
    for tag in sys_tags():
        if tag in wheels and (
            tag.platform == "any" or re.fullmatch(r"manylinux[0-9_]+_x86_64", tag.platform)
        ):
            return wheels[tag]
    raise Refusal(f"no compatible wheel for {project}")


def _shell(driver: Path) -> tuple[str, str]:
    """Read the directory revision and Chrome for Testing URL from the driver."""
    browsers = json.loads((driver / "browsers.json").read_text(encoding="utf-8"))
    shell, = [row for row in browsers["browsers"] if row["name"] == "chromium-headless-shell"]
    revision = shell["revision"]
    version = shell["browserVersion"]
    if not re.fullmatch(r"[0-9]+", revision) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", version):
        raise Refusal("unexpected headless shell revision or version")

    registry = (driver / "lib/coreBundle.js").read_text(encoding="utf-8")
    # cftUrl uses its own mirror and interpolates browserVersion, not revision.
    helper = registry.split("function cftUrl(suffix) {", 1)[1].split("\n}", 1)[0]
    template, = re.findall(r"path:\s*`([^`]+)`", helper)
    host, = re.findall(r'mirrors:\s*\[\s*"(https://[^"]+)"\s*\]', helper)
    downloads = registry.split("DOWNLOAD_PATHS = {", 1)[1]
    table = downloads.split('"chromium-headless-shell": {', 1)[1].split("\n      }", 1)[0]
    suffix, = re.findall(r'"ubuntu26\.04-x64": cftUrl\("([^"]+)"\)', table)
    path = template.replace("${browserVersion}", version).replace("${suffix}", suffix)
    if not re.fullmatch(r"builds/cft/[0-9.]+/linux64/[\w-]+\.zip", path):
        raise Refusal("unexpected headless shell download path")
    return f"{host}/{path}", f"browsers/chromium_headless_shell-{revision}"


def _fetch(
    directory: Path, url: str, prefix: str, expected: browserenv.Archive | None = None,
) -> tuple[browserenv.Archive, list[browserenv.File]]:
    """Verify PyPI's digest before reading a wheel. The shell gets its first digest here."""
    download = directory / "download"
    with urlopen(url, timeout=60) as reply, download.open("wb") as writer:
        shutil.copyfileobj(reply, writer)
        size = writer.tell()
    with download.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        archive = browserenv.Archive(url, size, digest, "wheel" if expected else "browser")
        if expected is not None and archive != expected:
            raise Refusal("download differs from PyPI")
        stream.seek(0)
        files = []
        with zipfile.ZipFile(stream) as contents:
            for member in browserenv.members(contents):
                mode = 0o755 if (member.external_attr >> 16) & 0o111 else 0o644
                checksum = hashlib.sha256()
                with contents.open(member) as reader:
                    while chunk := reader.read(1024 * 1024):
                        checksum.update(chunk)
                files.append(browserenv.File(
                    archive.name, f"{prefix}/{member.filename}", mode, checksum.hexdigest(),
                ))
        return archive, files


def _generate(directory: Path) -> Path:
    if Path(sys.prefix).resolve() != (LOCK.parents[2] / ".venv").resolve():
        raise Refusal("run with the checkout's development interpreter")
    versions = {name: metadata.version(name) for name in PROJECTS}
    if versions["playwright"] != chromium.PLAYWRIGHT_VERSION:
        raise Refusal("Playwright differs from the pin; rebuild the development environment")
    driver = Path(str(metadata.distribution("playwright").locate_file("playwright/driver/package")))
    url, prefix = _shell(driver)
    archives = []
    files = []
    for project, version in versions.items():
        wheel = _wheel(project, version)
        archive, rows = _fetch(directory, wheel.url, "packages", wheel)
        archives.append(archive)
        files.extend(rows)
    shell, rows = _fetch(directory, url, prefix)
    archives.append(shell)
    files.extend(rows)
    data = {
        "format": 1,
        "python": next(sys_tags()).interpreter,
        "playwright": versions["playwright"],
        "archives": [asdict(archive) for archive in archives],
        "files": [asdict(file) for file in sorted(files, key=lambda file: file.path)],
    }
    candidate = directory / LOCK.name
    candidate.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    browserenv.read_lock(candidate)
    return candidate


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check", action="store_true", help="validate the lock offline")
    action.add_argument("--rewrite", action="store_true", help="replace a lock at the current pin")
    args = parser.parse_args()
    try:
        if args.check:
            if browserenv.read_lock(LOCK).playwright != chromium.PLAYWRIGHT_VERSION:
                raise Refusal("lock differs from the Playwright pin")
        else:
            if (LOCK.exists() and not args.rewrite
                    and browserenv.read_lock(LOCK).playwright == chromium.PLAYWRIGHT_VERSION):
                print("browserenv: already locked. Fix: pass --rewrite to replace it.", file=sys.stderr)
                return 1
            with tempfile.TemporaryDirectory(dir=LOCK.parent) as directory:
                _generate(Path(directory)).replace(LOCK)
    except (OSError, ValueError, KeyError, IndexError, TypeError, ImportError,
            zipfile.BadZipFile, RuntimeError) as error:
        problem = "invalid or missing lock" if args.check else "generation failed"
        if isinstance(error, Refusal):
            problem = str(error)
        print(f"browserenv: {problem}. Fix: run .venv/bin/python -m tools.browserenv "
              "with the pinned venv and reachable archive hosts.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
