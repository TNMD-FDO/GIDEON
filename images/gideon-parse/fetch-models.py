"""Fetch and verify the parse image's model files during the build."""

import argparse
import hashlib
import re
import sys
from http.client import HTTPException
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import NamedTuple
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPErrorProcessor, OpenerDirector, build_opener

MAX_REDIRECTS = 5
HOST = re.compile(r"[a-z0-9]+(?:[.-][a-z0-9]+)*")


class Model(NamedTuple):
    digest: str
    size: int
    name: str
    url: str


class Refusal(Exception):
    """A build input or response failed verification."""


def checked_host(url: str, hosts: set[str]) -> str:
    if not url.isascii() or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        raise Refusal("invalid URL")
    parts = urlsplit(url)
    if parts.scheme != "https" or not HOST.fullmatch(parts.netloc):
        raise Refusal("expected an HTTPS URL with a bare host")
    if parts.netloc not in hosts:
        raise Refusal(f"unlisted host {parts.netloc}")
    return parts.netloc


def read_pins(path: Path) -> tuple[set[str], list[Model]]:
    hosts: set[str] = set()
    models: list[Model] = []
    names: set[str] = set()
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        fields = line.split()
        if not fields or fields[0].startswith("#"):
            continue
        match fields:
            case ["host", host] if HOST.fullmatch(host):
                hosts.add(host)
            case ["file", digest, size, name, url]:
                if not re.fullmatch(r"[0-9a-f]{64}", digest) or not re.fullmatch(r"[1-9][0-9]*", size):
                    raise Refusal(f"line {number}: invalid sha256 or size")
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name) or name in names:
                    raise Refusal(f"line {number}: unsafe or repeated name")
                names.add(name)
                models.append(Model(digest, int(size), name, url))
            case _:
                raise Refusal(f"line {number}: malformed pin")
    if not hosts or not models:
        raise Refusal("expected both host and file lines")
    for model in models:
        checked_host(model.url, hosts)
        if urlsplit(model.url).path.rsplit("/", 1)[-1] != model.name:
            raise Refusal(f"{model.name}: URL filename differs")
    return hosts, models


class ManualRedirects(HTTPErrorProcessor):
    # Return the response before urllib can dispatch a redirect to another URL.
    def https_response(self, request, response):
        return response


def install(response, model: Model, destination: Path) -> None:
    digest = hashlib.sha256()
    count = 0
    with NamedTemporaryFile(dir=destination, delete_on_close=False) as output:
        while chunk := response.read(min(65536, model.size - count + 1)):
            count += len(chunk)
            if count > model.size:
                raise Refusal(f"expected {model.size} bytes, found at least {count}")
            digest.update(chunk)
            output.write(chunk)
        if count != model.size:
            raise Refusal(f"expected {model.size} bytes, found {count}")
        if digest.hexdigest() != model.digest:
            raise Refusal(f"expected sha256 {model.digest}, found {digest.hexdigest()}")
        output.close()
        temporary = Path(output.name)
        temporary.chmod(0o644)
        temporary.replace(destination / model.name)


def fetch(model: Model, hosts: set[str], destination: Path, opener: OpenerDirector) -> None:
    url = model.url
    reached = []
    for _ in range(MAX_REDIRECTS + 1):
        reached.append(checked_host(url, hosts))
        with opener.open(url, timeout=60) as response:
            if response.status == 200:
                install(response, model, destination)
                print(f"{model.name}: {' -> '.join(reached)}")
                return
            location = response.headers.get("Location")
            if response.status not in (301, 302, 303, 307, 308) or not location:
                raise Refusal(f"unexpected HTTP status {response.status}")
            url = urljoin(url, location)
    raise Refusal("too many redirects")


def main(argv: list[str], opener: OpenerDirector | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pins", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args(argv)
    subject = "model pins"
    try:
        hosts, models = read_pins(args.pins)
        args.destination.mkdir(parents=True, exist_ok=True)
        args.destination.chmod(0o755)
        if opener is None:
            opener = build_opener(ManualRedirects())
        for model in models:
            subject = model.name
            fetch(model, hosts, args.destination, opener)
    except Refusal as error:
        print(f"{subject}: {error}. Check the model pins and source.", file=sys.stderr)
        return 1
    except (OSError, HTTPException, ValueError) as error:
        # Proxy and transport errors can include credentials.
        print(f"{subject}: {type(error).__name__}. Check paths, network and proxy settings.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
