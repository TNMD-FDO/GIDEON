"""Parse the CI sibling commands whose containers mount the last converged checkout."""

import argparse
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Final, cast

from gideon.host import owui, siblingtree
from gideon.host.render.ci import CI_BASE_URL, CI_ROOT, CI_SECRETS_DIR
from gideon.host.sysio import BoundedOutputHost, PathLike, RealHost
from tools.cistack import run

DEFAULT_SITE_PATH: Final[Path] = Path("/etc/gideon/site.yaml")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python3 -m tools.cistack")
    commands = parser.add_subparsers(dest="command", required=True)

    up = commands.add_parser("up")
    up.add_argument("--checkout", type=Path, metavar="PATH")

    smoke = commands.add_parser("smoke")
    smoke.add_argument("--checkout", type=Path, metavar="PATH")

    for verb in ("turns", "eval-run", "sample-build"):
        harness = commands.add_parser(verb, allow_abbrev=False)
        harness.add_argument("--checkout", type=Path, metavar="PATH")
        harness.add_argument("--over", metavar="SLUG")

    program = commands.add_parser("program", allow_abbrev=False)
    program.add_argument("--checkout", type=Path, metavar="PATH")
    program.add_argument("service")

    down = commands.add_parser("down")
    down.add_argument("--wipe", action="store_true")

    commands.add_parser("status")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    host: run.SiblingHost | None = None,
    client_factory: Callable[..., owui.Client] | None = None,
    run_eval: Callable[..., int] | None = None,
    checkout: Path | None = None,
    site_path: PathLike = DEFAULT_SITE_PATH,
) -> int:
    """Parse one CI stack command and run it through the host seam."""

    parser = _parser()
    options, words = parser.parse_known_args(argv)
    harness = options.command in {"turns", "eval-run", "sample-build"}
    if not harness and words and not (options.command == "program" and words == ["-"]):
        parser.error("unrecognized arguments: " + " ".join(words))
    if (harness and options.over is not None
            and (not siblingtree.SLUG_RE.fullmatch(options.over) or options.over.startswith("-")
                 or options.over in {".", "..", siblingtree.PUSH_TREE_NAME})):
        parser.error("--over requires a worktree slug")
    io = host or RealHost()
    tree = checkout or Path(__file__).resolve().parents[2]
    if (harness or options.command in {"up", "smoke", "program"}) and options.checkout is not None:
        # Compose resolves a relative mount source against the project
        # directory, /data/ci, so the checkout is made absolute here.
        tree = options.checkout.resolve()
    ci_stack = run.CiStack(
        project_dir=Path(CI_ROOT),
        secrets_dir=Path(CI_SECRETS_DIR),
        base_url=CI_BASE_URL,
        checkout=tree,
    )
    if options.command == "up":
        return run.up(ci_stack, io, site_path=site_path, client_factory=client_factory)
    if options.command == "smoke":
        return run.smoke(
            ci_stack,
            io,
            site_path=site_path,
            client_factory=client_factory,
            run_eval=run_eval,
        )
    if options.command == "down":
        return run.down(ci_stack, io, wipe=options.wipe)
    if options.command == "turns":
        return run.turns(
            ci_stack, io, words, site_path=site_path, client_factory=client_factory, over=options.over,
        )
    if options.command == "eval-run":
        return run.eval_run(
            ci_stack, io, words, site_path=site_path, client_factory=client_factory, over=options.over, run_eval=run_eval,
        )
    if options.command == "sample-build":
        return run.sample_build(
            ci_stack, io, words, site_path=site_path, client_factory=client_factory, over=options.over, run_eval=run_eval,
        )
    if options.command == "program":
        return run.program(ci_stack, cast(BoundedOutputHost, io), options.service)
    return run.status(ci_stack, io)
