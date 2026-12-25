"""Run the parse service until the container receives a stop signal."""

import signal
import sys
import threading
from collections.abc import Mapping
from typing import Final

from .server import ParseServer, bind_listener, protect_server
from .settings import ParseSettingsError, load_settings

# exempt: Unix socket access is restricted to the service owner and group.
SOCKET_MODE: Final = 0o660


def install_stop_handlers(stop: threading.Event) -> None:
    """Cancel an active parse and stop serving on SIGTERM or SIGINT."""

    def request_stop(signum: int, frame: object) -> None:
        del signum, frame
        stop.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)


def main(environ: Mapping[str, str] | None = None) -> int:
    """Validate settings, protect the server, bind the socket and serve."""

    try:
        settings = load_settings(environ)
        protect_server()
        stop = threading.Event()
        install_stop_handlers(stop)
        server = ParseServer(
            settings.scratch_root,
            writable_locations=settings.writable_locations,
            model_snapshots=settings.model_snapshots,
        )
        with bind_listener(settings.socket_path, SOCKET_MODE) as listening:
            server.serve(listening, stop)
        if server.unusable:
            # A writable location could not be emptied: the runtime restarts
            # the process instead of serving a parse beside leftovers.
            print(
                "parse failed: cleanup. Fix: check the writable locations and socket directory.",
                file=sys.stderr,
            )
            return 1
    except ParseSettingsError as exc:
        print(f"parse failed: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - startup failures must be content-free.
        print(
            f"parse failed: {type(exc).__name__}. "
            "Fix: check the parse listener, writable mounts and runtime permissions.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
