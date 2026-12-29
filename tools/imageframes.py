"""Read a browser tool's framed output into a new session-owned directory."""

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from gideon.evaluation.turns.imageframes import FrameError, read_images


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args(argv)
    try:
        return read_images(sys.stdin.buffer, sys.stdout.buffer, args.directory)
    except FrameError as exc:
        print(f"imageframes: {exc}. Fix: Use a new directory and pipe a complete run again.", file=sys.stderr)
    except OSError as exc:
        print(f"imageframes: {exc.strerror}. Fix: Check the input and output permissions and free space.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
