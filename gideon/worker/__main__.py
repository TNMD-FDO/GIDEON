"""Wait for the queue schema, serve metrics, and run the worker process."""

import asyncio
import logging
import signal
import sys
import threading
from collections.abc import Callable, Mapping
from http.server import HTTPServer
from typing import Any, Final

import psycopg

from .app import build_app
from .logs import install_handler
from .metrics import start_metrics_server
from .settings import Settings, WorkerSettingsError, connection_kwargs, load_settings

# exempt: two seconds bounds schema discovery without a busy connection loop.
SCHEMA_WAIT_SECONDS: Final = 2
# exempt: the connection probe is shorter than the next schema poll.
SCHEMA_CONNECT_TIMEOUT: Final = 1
SCHEMA_PROBE: Final = "SELECT 'public.matter_regroup_ask(text)'::regprocedure FROM procrastinate_jobs LIMIT 0"
REGROUP_CATCH_UP: Final = (
    "SELECT public.matter_regroup_ask(kb_id) FROM ("
    "SELECT DISTINCT kb_id FROM public.kb_documents WHERE state = 'indexed'"
    ") AS tenants"
)


def install_stop_handlers(stop: threading.Event) -> None:
    """Make the container's first process leave its schema wait on either signal."""

    def request_stop(signum: int, frame: object) -> None:
        del signum, frame
        stop.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)


def wait_for_schema(
    settings: Settings, stop: threading.Event, connect: Callable[..., Any]
) -> bool:
    """Wait for the job table and the regroup function or a stop signal."""

    logger = logging.getLogger(__name__)
    logger.info("Waiting for queue schema")
    while not stop.is_set():
        kwargs = connection_kwargs(settings)
        try:
            with (
                connect(**kwargs, connect_timeout=SCHEMA_CONNECT_TIMEOUT) as connection,
                connection.cursor() as cursor,
            ):
                cursor.execute(SCHEMA_PROBE)
        except Exception:  # noqa: BLE001 - the schema may be absent during apply.
            stop.wait(SCHEMA_WAIT_SECONDS)
            continue
        logger.info("Queue schema ready")
        return True
    logger.info("Queue schema wait stopped")
    return False


def ask_for_regroup(settings: Settings, connect: Callable[..., Any]) -> None:
    """Ask for existing matters once a worker that can group them is starting."""

    logger = logging.getLogger(__name__)
    try:
        with connect(**connection_kwargs(settings), connect_timeout=SCHEMA_CONNECT_TIMEOUT) as connection:
            tenants = connection.execute(REGROUP_CATCH_UP).rowcount
    except Exception as exc:  # noqa: BLE001 - a later start can ask again.
        logger.warning("Regroup catch-up failed: %s", type(exc).__name__)
        return
    logger.info("Regroup tenants=%d", tenants)


def main(
    environ: Mapping[str, str] | None = None,
    *,
    server_factory: Callable[[Settings], HTTPServer] = start_metrics_server,
) -> int:
    """Start the worker after its role can query the queue schema."""

    install_handler()
    try:
        settings = load_settings(environ)
        if not settings.reader_configured:
            logging.getLogger(__name__).info(
                "Binding reconcile is not scheduled: the frontend reader settings are absent, and apply renders them."
            )
        stop = threading.Event()
        install_stop_handlers(stop)
        if not wait_for_schema(settings, stop, psycopg.connect):
            return 0
        ask_for_regroup(settings, psycopg.connect)
        server = server_factory(settings)
        try:
            app = build_app(settings)

            async def run() -> None:
                async with app.open_async():
                    await app.run_worker_async()

            asyncio.run(run())
        finally:
            server.shutdown()
            server.server_close()
    except WorkerSettingsError as exc:
        print(f"worker failed: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 - keep other failures content-free.
        print(
            f"worker failed: {type(exc).__name__}. "
            "Fix: check the worker's mounted secret and database logs.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
