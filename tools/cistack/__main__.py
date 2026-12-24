"""Run the CI stack command module."""

import sys

if __name__ == "__main__":
    from gideon.host import report

    try:
        from tools.cistack.cli import main

        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(line_buffering=True)
        code = main()
    except Exception as exc:
        if not report.session_wrapper_invoked():
            raise
        print(
            f"tools.cistack: internal error: {type(exc).__name__}. "
            "Fix: Report the failure with this run's rows, then retry.",
            file=sys.stderr,
        )
        code = 1
    sys.exit(code)
