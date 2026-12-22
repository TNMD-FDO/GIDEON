"""Check the worker's corpus sign-in and table access without returning rows."""

import re
import sys
from collections.abc import Callable, Mapping
from contextlib import closing
from typing import Any, Final

import psycopg

from .settings import corpus_connection_kwargs, load_settings

# exempt: the one-shot corpus probe has a bounded connection wait.
CONNECT_TIMEOUT: Final = 3
# The sibling tool reads these exit codes across the container boundary.
SIGN_IN_REFUSED: Final = 2
HOST_UNREACHABLE: Final = 3
TABLE_REFUSED: Final = 4
CHECK_FAILED: Final = 1
# libpq raises a refused sign-in before a session exists, often with no
# SQLSTATE, so the server's English reply is matched and never printed.
_SIGN_IN_REPLIES: Final = re.compile(
    r'password authentication failed|no pg_hba\.conf entry|role "[^"]*" does not exist'
)


def main(
    connect: Callable[..., Any] | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    """Report a content-free verdict on the corpus connection and read."""

    try:
        connector: Callable[..., Any] = psycopg.connect if connect is None else connect
        settings = load_settings(environ)
        with (
            closing(connector(
                **corpus_connection_kwargs(settings), connect_timeout=CONNECT_TIMEOUT, autocommit=True,
            )) as connection,
            connection.cursor() as cursor,
        ):
            cursor.execute("SELECT 1 FROM public.documents LIMIT 0")
    except psycopg.Error as error:
        state = error.sqlstate
        if state is not None and state.startswith("28"):
            print("corpus sign-in refused", file=sys.stderr)
            return SIGN_IN_REFUSED
        if state == "42501":
            print("corpus table read refused", file=sys.stderr)
            return TABLE_REFUSED
        if state is None and isinstance(error, psycopg.OperationalError):
            if _SIGN_IN_REPLIES.search(str(error)):
                print("corpus sign-in refused", file=sys.stderr)
                return SIGN_IN_REFUSED
            print("corpus host unreachable", file=sys.stderr)
            return HOST_UNREACHABLE
    except Exception:  # noqa: BLE001 - every other failure is reported without its text.
        pass
    else:
        return 0
    print("corpus check failed", file=sys.stderr)
    return CHECK_FAILED


if __name__ == "__main__":
    raise SystemExit(main())
