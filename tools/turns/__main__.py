"""Run the turn harness as ``python3 -m tools.turns``."""

import sys

if __name__ == "__main__":
    # Root runs the harness from a CSA's checkout: bytecode written before the
    # hand-back would remain root-owned in that checkout.
    sys.dont_write_bytecode = True
    from gideon.host import report

    try:
        from tools.turns.cli import main

        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(line_buffering=True)
        code = main()
    except Exception as exc:
        if not report.session_wrapper_invoked():
            raise
        print(
            f"tools.turns: internal error: {type(exc).__name__}. "
            "Fix: Report the failure with this run's rows, then retry.",
            file=sys.stderr,
        )
        code = 1
    sys.exit(code)
