"""Check that the parse service answers a ping on its Unix socket."""

import socket
import sys
from collections.abc import Mapping
from pathlib import Path

from . import protocol
from .limits import STALL_SECONDS
from .settings import load_socket_path


def check_health(socket_path: Path) -> None:
    """Raise when the listener cannot answer a ping."""

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as caller:
        caller.settimeout(STALL_SECONDS)
        caller.connect(str(socket_path))
        caller.sendall(
            protocol.encode_header(protocol.Header(protocol.Operation.PING, "", 0))
        )
        if protocol.decode_answer(
            caller.recv(protocol.ANSWER_SIZE)
        ) is not None or caller.recv(1):
            raise ValueError("invalid ping answer")


def main(environ: Mapping[str, str] | None = None) -> int:
    """Print only a failure's class and return the healthcheck exit code."""

    try:
        check_health(load_socket_path(environ))
    except Exception as exc:  # noqa: BLE001 - the health probe prints a class only.
        print(type(exc).__name__, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
