"""Match written case patterns in a bounded, isolated child interpreter."""

import json
import subprocess
import sys
from collections.abc import Callable, Sequence
from typing import Final

# exempt: guards against an input that does not end, never tuned. These clear
# the longest committed written pattern over a 160,000-character answer.
CPU_SECONDS: Final = 2
WALL_SECONDS: Final = 4
ADDRESS_SPACE_BYTES: Final = 128 * 1024 * 1024

_PROGRAM: Final = f"""\
import re, json, resource
resource.setrlimit(resource.RLIMIT_CPU, ({CPU_SECONDS}, {CPU_SECONDS}))
resource.setrlimit(resource.RLIMIT_AS, ({ADDRESS_SPACE_BYTES}, {ADDRESS_SPACE_BYTES}))
patterns, text = json.loads(input())
print(json.dumps([re.search(pattern, text) is not None for pattern in patterns]))
"""


def match(
    patterns: Sequence[str], text: str, *,
    run: Callable[..., subprocess.CompletedProcess[bytes]] = subprocess.run,
) -> tuple[bool, ...] | None:
    """Return the matches in source order, or None when the check did not finish."""

    if not patterns:
        return ()
    try:
        result = run(
            (sys.executable, "-I", "-S", "-B", "-c", _PROGRAM),
            input=(json.dumps([list(patterns), text], ensure_ascii=True) + "\n").encode("ascii"),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env={}, cwd="/",
            timeout=WALL_SECONDS, check=False,
        )
        if result.returncode != 0:
            return None
        matches = json.loads(result.stdout)
        if not isinstance(matches, list) or len(matches) != len(patterns) or any(type(item) is not bool for item in matches):
            return None
        return tuple(matches)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, RecursionError, OverflowError, MemoryError):
        return None
