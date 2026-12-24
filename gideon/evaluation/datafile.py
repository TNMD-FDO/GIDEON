"""Read a harness's data file or standard input to a fixed byte bound."""

import os
import stat
import sys
from pathlib import Path
from typing import BinaryIO, Final

# exempt: a guard against an input that does not end, never tuned.
# Clears the 433,378-byte assessments file and 696,076-byte fused ranked list
# covering all 53 judgments queries.
MAX_BYTES: Final = 8 * 1024 * 1024
_READ_FAILURE: Final = "file cannot be read"


def read(path: str | Path, *, stdin: BinaryIO | None = None, missing: str = _READ_FAILURE) -> bytes | str:
    """Return the bytes or a content-free finding, reading at most one byte past the bound."""

    try:
        if str(path) == "-":
            data = (sys.stdin.buffer if stdin is None else stdin).read(MAX_BYTES + 1)
        else:
            if not stat.S_ISREG(os.stat(path).st_mode):
                return _READ_FAILURE
            # Nonblocking open also covers a FIFO swapped in after the stat.
            descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            with os.fdopen(descriptor, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    return _READ_FAILURE
                data = stream.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return missing
    except (OSError, ValueError):
        return _READ_FAILURE
    if len(data) > MAX_BYTES:
        return f"file exceeds the {MAX_BYTES}-byte bound"
    return data
