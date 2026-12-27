"""Run one reader in a fresh interpreter with lowered kernel resource limits."""

import json
import math
import resource
import signal
import sys
from collections.abc import Sequence
from dataclasses import fields
from pathlib import Path
from types import MappingProxyType
from typing import Final

from .limits import LimitExceeded, Limits, ReaderRefusal
from .readers import load_reader

INPUT_FILE: Final = "input"
OUTPUT_FILE: Final = "output"
LIMITS_FILE: Final = "limits.json"
# The child's exit statuses, kept apart from the wire codes and from the
# statuses the interpreter (1, 2) and a shell (126 to 128 and above) use, so an
# interpreter's own failure never reads as a bound or a refusal. Any other status is
# the reader's failure.
CHILD_STATUS: Final = MappingProxyType(
    {
        "pages": 80,
        "nesting": 81,
        "written": 82,
        "reader": 83,
        "local": 84,
        "undecodable": 85,
        "empty": 86,
        "media": 87,
        "case-file": 88,
        "database": 89,
        "disk-image": 90,
        "program": 91,
        "encrypted": 92,
        "zeros": 93,
        "unlisted": 94,
        "damaged": 95,
        "split": 96,
        "members": 97,
        "models": 98,
    }
)


def _lower_limit(kind: int, soft: int, hard: int) -> None:
    current_soft, current_hard = resource.getrlimit(kind)
    if current_hard != resource.RLIM_INFINITY:
        hard = min(hard, current_hard)
    if current_soft != resource.RLIM_INFINITY:
        soft = min(soft, current_soft)
    resource.setrlimit(kind, (min(soft, hard), hard))


def _apply_limits(limits: Limits) -> None:
    # CPU rlimits are whole seconds; the watchdog measures finer intervals.
    # Leave one second between soft and hard so the kernel can send SIGXCPU.
    cpu = math.ceil(limits.cpu_seconds)
    _lower_limit(resource.RLIMIT_CPU, cpu, cpu + 1)
    _lower_limit(resource.RLIMIT_FSIZE, limits.written_bytes, limits.written_bytes)
    _lower_limit(resource.RLIMIT_CORE, 0, 0)
    signal.signal(signal.SIGXCPU, signal.SIG_DFL)
    # Python normally ignores SIGXFSZ; the server needs the bound's signal.
    signal.signal(signal.SIGXFSZ, signal.SIG_DFL)


def main(argv: Sequence[str] | None = None) -> int:
    """Read the bounds beside the input and run the server-selected callable."""

    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        return CHILD_STATUS["local"]
    try:
        scratch = Path.cwd()
        values = json.loads((scratch / LIMITS_FILE).read_text(encoding="utf-8"))
        if not isinstance(values, dict) or values.keys() != {
            field.name for field in fields(Limits)
        }:
            return CHILD_STATUS["local"]
        limits = Limits(**values)
        _apply_limits(limits)
    except Exception:  # noqa: BLE001 - setup errors carry only a reason.
        return CHILD_STATUS["local"]
    try:
        reader = load_reader(args[0])
        reader(scratch / INPUT_FILE, scratch / OUTPUT_FILE, limits)
    except (LimitExceeded, ReaderRefusal) as exc:
        return CHILD_STATUS[exc.reason]
    except BaseException:  # noqa: BLE001 - even a reader's SystemExit must yield a failure.
        return CHILD_STATUS["reader"]
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
