"""The one product CLI: ``python3 -m gideon <command>``.

A bare invocation opens the command menu with terminal input and output.
Otherwise it prints the start screen and exits 0. A command is a stub until
its behaviour lands: its help names where it lands, and it prints
"not implemented" with the same text and exits non-zero. A group holding only
stubs carries their landing in the top-level help.
``preflight.sh``, ``install.sh``, and ``upgrade.sh`` at the repo root are thin
entrypoints over this CLI.

This module is on the bare-host path (the install runs ``python3 -m gideon
host provision`` on a fresh Ubuntu Server install), so at module level it may
import only the standard library, ``yaml``, and ``gideon.host`` — enforced by
tests/test_host_import_boundary.py. Commands outside the host subtree grow
heavier dependencies inside their handlers, never at module level.
"""

import argparse
import os
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from functools import cache, partial
from typing import Any, Final, Literal, Never

import gideon
from gideon.host import cli as host_cli
from gideon.host import menu, report, startscreen, style, sysio, unitstate
from gideon.host.cotenants import ACKNOWLEDGE_DISRUPTION_FLAG
from gideon.host.index.generations import COLLECTIONS
from gideon.host.render.ci import CI_STACK, PRODUCTION_STACK, STACKS
from gideon.host.render.stackroots import DRILL_STACK
from gideon.host.secrets import RotationClass, rotatable_names_by_class
from gideon.host.sysio import Host, RealHost

# The eval run's named baselines, held equal to the evaluation registry by the CLI
# surface test, so the parser stays free of evaluation imports.
BASELINE_CHOICES: Final = ("off", "plan-off", "plan-on", "rerank-off", "floor-0", "rescore-off")

_PLAIN_FLAG: Final = "--plain"
_PLAIN_ENVIRONMENT: Final = {"TERM": "dumb", "PYTHON_COLORS": "0"}
_FOREIGN_STDOUT_COMMANDS: Final = frozenset({"logs", "tables read", "audit query", "render", "feedback review"})

_LANDING: Final = {
    "host gpu": "the escape hatch, pulled only on eval evidence of reranker latency during bulk embedding",
    "registry gc": "in the recorded command surface, no slice scheduled",
}

_ROTATION_CLASS_PHRASES: Final[Mapping[RotationClass, str]] = {
    "rewrite": "(a new value written to the file)",
    "remint": "(the file removed and re-minted)",
    "seeded": (
        "(Grafana's stored password reset through its CLI, then the file rewritten "
        "with nothing recreated)"
    ),
}


def _rotation_name_help() -> str:
    groups = ", ".join(
        f"{', '.join(names)} {_ROTATION_CLASS_PHRASES[rotation]}"
        for rotation, names in rotatable_names_by_class()
    )
    return (
        f"the secret to rotate: {groups}; every other registry name refuses before any "
        "change, naming the office's path"
    )


def _read_menu_attention() -> int | None:
    from gideon.status import attention

    return attention.read_menu_count()


def _start(_args: argparse.Namespace, *, parser: menu.CommandParser) -> int:
    if sys.stdin.isatty() and sys.stdout.isatty():
        return menu.run_menu(parser, read_attention=_read_menu_attention)
    print(startscreen.start_screen())
    return 0


def _stub(args: argparse.Namespace) -> int:
    landing = getattr(args, "landing", "")
    print(f"gideon {args.command_path}: not implemented{f'; {landing}' if landing else ''}", file=sys.stderr)
    return 1


def _stub_parser[Parser: argparse.ArgumentParser](
    parent: argparse._SubParsersAction[Parser],
    name: str,
    command_path: str,
    summary: str,
) -> Parser:
    """Add a stub parser whose help, description, and refusal share its landing text."""
    landing = _LANDING[command_path]
    labeled = f"{summary} ({landing})"
    parser = parent.add_parser(name, help=labeled, description=labeled)
    parser.set_defaults(handler=_stub, command_path=command_path, landing=landing)
    return parser


def _label_stub_groups[Parser: argparse.ArgumentParser](commands: argparse._SubParsersAction[Parser]) -> None:
    """Label each group whose every subcommand is a stub with their landings on its top-level help line."""
    for name, group in commands.choices.items():
        # argparse exposes nested choices and their help lines only through _actions and _choices_actions.
        subcommands = next(
            (action.choices for action in group._actions if isinstance(action.choices, Mapping)),
            None,
        )
        if not subcommands or not all(child.get_default("handler") is _stub for child in subcommands.values()):
            continue
        landings = dict.fromkeys(child.get_default("landing") for child in subcommands.values())
        help_action = next(action for action in commands._choices_actions if action.dest == name)
        help_action.help = f"{help_action.help} ({'; '.join(landings)})"


def _run_eval(args: argparse.Namespace) -> int:
    from gideon.evaluation import command

    return host_cli._guarded("eval run", command.run_eval, args)


def _parse_thinking_budget(value: str) -> int | Literal["off"]:
    if value == "off":
        return "off"
    digits = value[1:] if value.startswith(("+", "-")) else value
    if not digits.isdecimal():
        raise argparse.ArgumentTypeError("expected a decimal integer or off")
    return int(value)


def _parse_override(value: str) -> tuple[str, str]:
    key, separator, text = value.partition("=")
    if not separator or not key:
        raise argparse.ArgumentTypeError("expected KEY=VALUE with a nonempty key")
    return key, text


def _index_build(args: argparse.Namespace) -> int:
    if args.sample:
        from gideon.evaluation import sample

        return host_cli._guarded("index build", sample.run_sample_build, args)
    return host_cli.run_index_build(args)


def _index_promote(args: argparse.Namespace) -> int:
    def gates(
        run: argparse.Namespace, *, host: Host, checkout_root: str | os.PathLike[str] | None, run_id_factory: Callable[[], str],
    ) -> int:
        from gideon.evaluation import command

        return command.run_eval(run, host=host, checkout_root=checkout_root, run_id_factory=run_id_factory)

    return host_cli.run_index_promote(args, run_gates=gates)


def _run_reference(args: argparse.Namespace) -> int:
    from gideon.evaluation import reference_command

    return host_cli._guarded("eval reference", reference_command.run_reference, args)


def _run_pair(args: argparse.Namespace) -> int:
    from gideon.evaluation import pair_command

    return host_cli._guarded("eval pair", pair_command.run_pair, args)


def _run_cross_judge(args: argparse.Namespace) -> int:
    from gideon.evaluation import cross_judge_command

    return host_cli._guarded("eval cross-judge", cross_judge_command.run_cross_judge, args)


def _run_proposals(args: argparse.Namespace) -> int:
    from gideon.improvement import proposals

    return host_cli._guarded("proposals", proposals.run_proposals, args)


def _run_review(args: argparse.Namespace) -> int:
    from gideon.improvement import review

    return host_cli._guarded(review.COMMAND_PATH, review.run_review, args)


def _run_status(args: argparse.Namespace) -> int:
    from gideon.status import command

    return host_cli._guarded("status", command.run_status, args)


class _MatterParser(menu.CommandParser):
    """Refuse stray tokens here before the parent can include them in its error."""

    def parse_known_args(
        self, args: Iterable[str] | None = None, namespace: Any = None,
    ) -> tuple[Any, list[str]]:
        """Handle the entire argument list for this leaf."""
        parsed, extra = super().parse_known_args(args, namespace)
        if extra:
            self.error("unexpected arguments")
        return parsed, extra

    def error(self, message: str) -> Never:
        """Keep malformed options out of the usage diagnostic."""
        if self.get_default("command_path") == "matters import":
            super().error("expected a matter id and a production name, optionally followed by --list [all]")
        if self.get_default("command_path") == "matters hold":
            super().error("expected <kb-id> [--lift] [--asked-by <role-id>], or --list alone")
        super().error("expected one matter id and one sign-in address")


class _MatterValue(str):
    """Keep matter command arguments out of the parsed command's repr."""

    def __repr__(self) -> str:
        return "<redacted>"


def build_parser() -> menu.CommandParser:
    parser = menu.CommandParser(
        prog="gideon",
        description="GIDEON product CLI. Run gideon alone to see where to start.",
    )
    parser.set_defaults(handler=partial(_start, parser=parser), command_path="")
    parser.add_argument(
        "--version", action="version", version=f"gideon {gideon.__version__}"
    )
    parser.add_argument(
        _PLAIN_FLAG, action="store_true",
        help="print the same plain text as a pipe, for a screen reader or to paste into a ticket",
    )
    commands = parser.add_subparsers(dest="command", metavar="<command>", required=False)

    host = commands.add_parser("host", help="host provisioning and GPU layout")
    host_sub = host.add_subparsers(dest="subcommand", metavar="<subcommand>", required=True)
    provision = host_sub.add_parser(
        "provision", help="bring the host to the target state (check/apply)"
    )
    provision.add_argument("--only", metavar="<step>", help="run a single step")
    provision.add_argument(
        "--dry-run", action="store_true", help="report failing checks, change nothing"
    )
    provision.add_argument(
        "--list", action="store_true", help="list the provisioning steps"
    )
    provision.add_argument(
        ACKNOWLEDGE_DISRUPTION_FLAG,
        action="store_true",
        help=(
            "acknowledge that this run may restart or reboot every container "
            "on the box, after the maintenance window is announced"
        ),
    )
    provision_mode = provision.add_mutually_exclusive_group()
    provision_mode.add_argument(
        "--no-gpu",
        action="store_true",
        help="declare a host without a GPU: the engine is pinned out",
    )
    provision_mode.add_argument(
        "--build-box",
        action="store_true",
        help="declare this host the build box: the KVM, registry, and runner steps converge here and on no other host",
    )
    provision.set_defaults(handler=host_cli.run_provision, command_path="host provision")
    gpu = _stub_parser(host_sub, "gpu", "host gpu", "GPU layout escape hatch (MIG)")
    gpu.add_argument("--mig", metavar="<layout>", help="MIG layout for GPU 1, e.g. 2x48")

    render = commands.add_parser(
        "render", help="site file + release + profile + host facts → /etc/gideon/rendered"
    )
    render.add_argument("--diff", action="store_true", help="show what would change")
    render.set_defaults(handler=host_cli.run_render, command_path="render")

    apply_ = commands.add_parser(
        "apply",
        help="render → diff → recreate what changed → verify",
        description="render → diff → recreate changed services → verify",
    )
    apply_.set_defaults(handler=host_cli.run_apply, command_path="apply")

    preflight = commands.add_parser(
        "preflight", help="provisioning checks + install-time checks"
    )
    preflight.set_defaults(handler=host_cli.run_preflight, command_path="preflight")

    install = commands.add_parser(
        "install", help="install sequence: preflight → apply → backup → drill"
    )
    install.set_defaults(handler=host_cli.run_install, command_path="install")

    upgrade = commands.add_parser(
        "upgrade", help="upgrade to a tag or rollback with --rollback"
    )
    upgrade.add_argument("tag", nargs="?", help="release tag to upgrade to")
    upgrade.add_argument(
        "--rollback", action="store_true", help="restore the pre-upgrade backup"
    )
    upgrade.add_argument(
        "--acknowledge-breaking",
        action="store_true",
        help="required to cross a major version",
    )
    upgrade.add_argument(
        ACKNOWLEDGE_DISRUPTION_FLAG,
        action="store_true",
        help="pass the disruption acknowledgment to the new release's host provision",
    )
    upgrade.set_defaults(handler=host_cli.run_upgrade, command_path="upgrade")

    uninstall = commands.add_parser(
        "uninstall",
        help=(
            "remove GIDEON from this box: its projects, units, firewall chain, networks, "
            "and command; configuration and data stay unless --purge"
        ),
    )
    uninstall.add_argument(
        "--purge",
        action="store_true",
        help=(
            "also remove /etc/gideon, GIDEON's /data directories, and its volumes; "
            "never /data itself"
        ),
    )
    uninstall.set_defaults(handler=host_cli.run_uninstall, command_path="uninstall")

    tls = commands.add_parser("tls", help="TLS certificate operations")
    tls_sub = tls.add_subparsers(dest="subcommand", metavar="<subcommand>", required=True)
    tls_reload = tls_sub.add_parser("reload", help="pick up replaced certificate files")
    tls_reload.set_defaults(handler=host_cli.run_tls_reload, command_path="tls reload")

    secrets = commands.add_parser("secrets", help="secret files: rotation")
    secrets_sub = secrets.add_subparsers(
        dest="subcommand", metavar="<subcommand>", required=True
    )
    rotate = secrets_sub.add_parser(
        "rotate",
        help="regenerate one rotatable secret and recreate exactly its consumers",
    )
    rotate.add_argument(
        "name",
        metavar="<name>",
        help=_rotation_name_help(),
    )
    rotate.set_defaults(handler=host_cli.run_secrets_rotate, command_path="secrets rotate")

    users = commands.add_parser("users", help="user and group reconciliation")
    users_sub = users.add_subparsers(dest="subcommand", metavar="<subcommand>", required=True)
    reconcile = users_sub.add_parser(
        "reconcile", help="reconcile Open WebUI users against LDAP"
    )
    reconcile.add_argument("--now", action="store_true", help="run once, immediately")
    reconcile.set_defaults(handler=host_cli.run_users_reconcile, command_path="users reconcile")

    matters = commands.add_parser("matters", help="matter ownership, folder imports, and litigation holds")
    matters_sub = matters.add_subparsers(
        dest="subcommand", metavar="<subcommand>", required=True, parser_class=_MatterParser,
    )
    reassign = matters_sub.add_parser(
        "reassign", help="move an unowned matter to an active account, keeping its sharing",
        description=(
            "Move an unowned matter to an active account and keep its sharing. "
            "Run users reconcile --now to clear the mark."
        ),
    )
    reassign.add_argument("matter_id", type=_MatterValue, metavar="<matter-id>", help="matter id from status")
    reassign.add_argument("address", type=_MatterValue, metavar="<address>", help="new owner's sign-in address")
    reassign.set_defaults(handler=host_cli.run_matters_reassign, command_path="matters reassign")
    production = matters_sub.add_parser(
        "import", help="import a folder from the import home into a matter as root and resume it after a stop",
        description=(
            "Import a folder of files from the import home into a matter. Run as root. "
            "You can stop the import and run the same command again to resume it."
        ),
    )
    production.add_argument("matter_id", type=_MatterValue, metavar="<matter-id>", help="knowledge base id")
    production.add_argument("name", type=_MatterValue, metavar="<name>", help="production name in YYYY-MM-DD-NN form")
    production.add_argument(
        "--list", nargs="?", const="unread", choices=("all",), metavar="all",
        help="list files that were not read, or use --list all for every file",
    )
    production.set_defaults(handler=host_cli.run_matters_import, command_path="matters import")
    hold = matters_sub.add_parser(
        "hold",
        help="set or lift a litigation hold on a matter, or list held matters (needs root)",
        description="Set or lift a litigation hold on a matter, or list held matters. Needs root.",
    )
    hold.add_argument("kb_id", nargs="?", metavar="<kb-id>", help="knowledge base ID of the matter to hold")
    hold.add_argument("--lift", action="store_true", help="lift the hold on this matter")
    hold.add_argument("--list", action="store_true", help="list held matters and when each hold began in office time")
    hold.add_argument("--asked-by", metavar="<role-id>", help="record the role ID of the person who asked")
    hold.set_defaults(handler=host_cli.run_matters_hold, command_path="matters hold")

    engine = commands.add_parser("engine", help="serving-engine operations")
    engine_sub = engine.add_subparsers(dest="subcommand", metavar="<subcommand>", required=True)
    verify = engine_sub.add_parser("verify", help="engine verification gate")
    verify.set_defaults(handler=host_cli.run_engine_verify, command_path="engine verify")

    worker = commands.add_parser("worker", help="job worker operations")
    worker_sub = worker.add_subparsers(
        dest="subcommand", metavar="<subcommand>", required=True
    )
    worker_verify = worker_sub.add_parser(
        "verify", help="run one job through the queue and read its row back"
    )
    worker_verify.set_defaults(
        handler=host_cli.run_worker_verify, command_path="worker verify"
    )

    models = commands.add_parser("models", help="model artifacts")
    models_sub = models.add_subparsers(dest="subcommand", metavar="<subcommand>", required=True)
    pull = models_sub.add_parser(
        "pull",
        help="fetch and verify the profile's models, and a named candidate, into /data/models",
    )
    pull.add_argument(
        "candidate",
        nargs="?",
        metavar="<candidate>",
        help="candidate from models.lock to pull beside the profile's models",
    )
    pull.set_defaults(handler=host_cli.run_models_pull, command_path="models pull")

    corpus = commands.add_parser(
        "corpus",
        help="corpus lockfile cuts, upstream watch, and installs",
        description="Cut corpus lockfiles, run the upstream watch, and install lockfiles.",
    )
    corpus_sub = corpus.add_subparsers(dest="subcommand", metavar="<subcommand>", required=True)
    cut = corpus_sub.add_parser("cut", help="fetch and verify a corpus snapshot, then write its lockfile")
    cut.add_argument("--base", metavar="<lockfile>",
                     help="copy the pins of this committed lockfile label (a derived cut)")
    cut.add_argument("--add-courts", metavar="<ids>",
                     help="comma-separated court ids to add to the base's courts")
    cut.add_argument("--line", metavar="<name>",
                     help="lockfile line this cut extends; the default line when absent; "
                          "not for use with --base or --add-courts")
    cut.add_argument("--courts", metavar="<ids>",
                     help="comma-separated court ids for the line's case-law courts; "
                          "requires --line; not for use with --base or --add-courts")
    cut.set_defaults(handler=host_cli.run_corpus_cut, command_path="corpus cut")
    watch = corpus_sub.add_parser(
        "watch",
        help="read each corpus source's index and record whether a cut is due",
        description=(
            "Read each corpus source's index and record what is newest and whether a cut is due. "
            "It fetches no corpus file. The weekly timer runs it, and a person may run it too."
        ),
    )
    watch.set_defaults(handler=host_cli.run_corpus_watch, command_path="corpus watch")
    corpus_install = corpus_sub.add_parser(
        "install", help="fetch, verify, stage, and ingest each court's rows, then measure its citation edges against the dump's map, then build the generations whose inputs changed"
    )
    corpus_install.add_argument("label", help="lockfile label, e.g. corpus-2026-08-31")
    corpus_install.set_defaults(handler=host_cli.run_corpus_install, command_path="corpus install")

    index = commands.add_parser("index", help="index generations")
    index_sub = index.add_subparsers(dest="subcommand", metavar="<subcommand>", required=True)
    build = index_sub.add_parser(
        "build", help="build a collection's index generation from the record",
        description=(
            "Build a collection's index generation from the record: its near-duplicate clusters, "
            "its lexical index in the search store, and its vectors in the vector store. The build "
            "materializes each cited case's risk state for the generation before writing its "
            "build report to the record: the documents per court by status, precedential "
            "status, and text source, the page-anchor coverage, the agreement figure, "
            "the distribution of risk states, and the wall-clock."
        ),
    )
    build.add_argument("collection", choices=[item.name for item in COLLECTIONS], help="collection to build")
    build.add_argument("--lockfile", metavar="LABEL", help="committed corpus lockfile label; defaults to the newest on the profile's line")
    build.add_argument(
        "--sample", action="store_true",
        help="build the eval sample generation on the CI sibling, without clusters, risk states, or a report",
    )
    build.set_defaults(handler=_index_build, command_path="index build")
    promote = index_sub.add_parser(
        "promote", help="switch serving to a built generation",
        description=(
            "Switch serving to a built generation. Run build-gates as one recorded evaluation run, "
            "promote the record, then point both stores' aliases at the generation. The previous "
            "generation is retired for seven days. A name ending in __sample targets the CI sibling. "
            "Run again on a live generation to converge its aliases without repeating the gates. "
            "For matters, check the fill and finish the switch without corpus gates. "
            "The matters timer runs with --unattended to switch when the fill is complete."
        ),
    )
    promote.add_argument("gen", help="built corpus generation or the release's matters generation")
    promote.add_argument(
        "--unattended", action="store_true",
        help=(
            "run the timer's check for the release's matters generation only; "
            "exit 0 while a fill or another command is running and never retry a failed fill"
        ),
    )
    promote.set_defaults(handler=_index_promote, command_path="index promote")
    retire = index_sub.add_parser(
        "retire", help="retire a generation that was never promoted",
        description=(
            "Retire a building, built, or failed generation so that index gc drops its index "
            "and vectors. The record moves to retired; both stores stand until the next gc. "
            "A live generation retires only when another is promoted. A name ending in __sample "
            "targets the CI sibling. Run again on a retired generation to confirm it. "
            "For matters, another generation must be live and this release must use a different generation."
        ),
    )
    retire.add_argument("gen", help="generation to retire")
    for command, selects in ((promote, "the record, stores, and secrets"), (retire, "the record")):
        command.add_argument(
            "--stack", choices=STACKS,
            help=(
                f"select {selects} for matters (default: production); "
                "CI corpus names must end in __sample and production names must not"
            ),
        )
    retire.set_defaults(handler=host_cli.run_index_retire, command_path="index retire")
    gc = index_sub.add_parser("gc", help="drop retired generations past their hold, never-promoted ones at once")
    gc.add_argument(
        "--stack", choices=STACKS, default=PRODUCTION_STACK,
        help="sweep the standing CI sibling's stores instead of production's",
    )
    gc.set_defaults(handler=host_cli.run_index_gc, command_path="index gc")
    reseed = index_sub.add_parser(
        "reseed", help="reload the lexical store's users and roles while keeping its indices",
        description=(
            "The lexical store reads its users and roles only when it first starts on empty data. "
            "Take a snapshot, set the old data aside, start the store empty, and restore its "
            "indices from the snapshot."
        ),
    )
    reseed.add_argument(
        "--rollback", action="store_true", help="put the old data back after a reseed that stopped",
    )
    reseed.set_defaults(handler=host_cli.run_index_reseed, command_path="index reseed")
    level = index_sub.add_parser(
        "level", help="check the search stores against each matter's recorded passages",
        description=(
            "Check that the search stores hold exactly the passages the record binds to each matter. "
            "Read only by default. Report a difference only if a second read confirms it."
        ),
    )
    level.add_argument(
        "--repair", action="store_true",
        help="remove unbound passages and reindex missing ones",
    )
    level.set_defaults(handler=host_cli.run_index_level, command_path="index level")
    index_report = index_sub.add_parser(
        "report", help="print the corpus inventory from the record",
        description=(
            "Print the corpus inventory: the recorded lockfiles, every index generation "
            "and its state, and the live or named generation's documents per court by "
            "status and text source, anchor coverage, agreement, and gates. Read from "
            "the generation rows and the newest build report."
        ),
    )
    index_report.add_argument(
        "generation", nargs="?", metavar="<generation>",
        help="a recorded generation's id; bare, each collection's live generation",
    )
    index_report.set_defaults(handler=host_cli.run_index_report, command_path="index report")

    registry = commands.add_parser("registry", help="local release registry")
    registry_sub = registry.add_subparsers(dest="subcommand", metavar="<subcommand>", required=True)
    mirror = registry_sub.add_parser(
        "mirror", help="copy images.lock into the release registry by digest"
    )
    mirror.add_argument(
        "--to", metavar="<registry>", help="destination registry (default: the site file's registry key)"
    )
    mirror.set_defaults(handler=host_cli.run_registry_mirror, command_path="registry mirror")
    _stub_parser(registry_sub, "gc", "registry gc", "garbage-collect unreferenced blobs")

    eval_ = commands.add_parser("eval", help="evaluation suites")
    eval_sub = eval_.add_subparsers(dest="subcommand", metavar="<subcommand>", required=True)
    eval_run = eval_sub.add_parser("run", help="run the eval suites")
    eval_run.add_argument(
        "--challenger",
        action="store_true",
        help="run the committed configuration experiment beside the release's configuration on the CI sibling",
    )
    eval_run.add_argument(
        "--decision",
        action="store_true",
        help="a decision run: five repeats paired against --against's recorded run",
    )
    eval_run.add_argument(
        "--force",
        action="store_true",
        help="start outside the window, recorded on the run row",
    )
    eval_run.add_argument(
        "--against",
        metavar="ID",
        help="recorded run a --decision run pairs against",
    )
    eval_run.add_argument(
        "--stack",
        choices=STACKS,
        default=PRODUCTION_STACK,
        help="run the turns against the standing CI sibling instead of production",
    )
    eval_run.add_argument(
        "--kind",
        choices=("manual", "smoke", "nightly", "candidate", "weekly-off"),
        default="manual",
        help=(
            "the word the run's record carries for its purpose. Nightly waits for a held engine and stops at 06:00. "
            "Candidate records a full release candidate run on the CI sibling and runs its own list. "
            "Weekly-off runs its own list on the weekend and records the shipped configuration and each Off arm. "
            "Only the shipped configuration gates the run."
        ),
    )
    eval_run.add_argument(
        "--slice",
        action="append",
        metavar="NAME",
        help=(
            "frozen slice to run. Repeat with --kind nightly for the night's suites in order. "
            "For a kind with its own list, the names narrow that list."
        ),
    )
    eval_run.add_argument(
        "--width",
        type=int,
        metavar="N",
        help="how many of a slice's cases run at once",
    )
    eval_run.add_argument(
        "--set",
        metavar="DIR",
        help="eval set version directory",
    )
    eval_run.add_argument(
        "--ranked",
        metavar="FILE|-",
        help="ranked-list JSONL file or - for standard input, to score in place of calling /turn",
    )
    eval_run.add_argument(
        "--baseline",
        choices=BASELINE_CHOICES,
        help=(
            "off runs with every model-driven stage off. plan-off runs with only the query plan off. "
            "plan-on runs with the query plan on. With rerank-off, both rerank stages are off and the floor is zero. "
            "With floor-0, only the abstention floor is set to zero. "
            "With rescore-off, only the dense search rescore is off."
        ),
    )
    eval_run.add_argument(
        "--override",
        action="append",
        type=_parse_override,
        metavar="KEY=VALUE",
        help="set one retrieval setting for this run; repeat for more, each laid over --baseline's settings",
    )
    eval_run.add_argument(
        "--thinking-budget",
        type=_parse_thinking_budget,
        metavar="<n>|off",
        help="run through /turn with the generator's reasoning bounded to this many tokens, or off",
    )
    eval_run.add_argument(
        "--sampling",
        metavar="<id>",
        help="run through /turn with Legal's answer and repair calls sampling at this named set",
    )
    eval_run.add_argument(
        "--instruction",
        metavar="<id>",
        help="run through /turn with Legal's answer and repair calls written from this named version of Legal's instruction",
    )
    eval_run.add_argument(
        "--unsigned",
        action="store_true",
        help="also run the slice's unsigned cases, marked and counted in no gate",
    )
    eval_run.add_argument(
        "--tuning",
        action="store_true",
        help="run the tuning cases alone; a held-out case is never read",
    )
    eval_run.add_argument(
        "--assessed",
        metavar="FILE|-",
        help="model assessor's grades for the judgments report, from a file or - for standard input",
    )
    eval_run.add_argument(
        "--generation",
        metavar="NAME",
        help="index generation to score. With /turn, NAME is a built or live generation of the selected stack, sent by name",
    )
    eval_run.add_argument(
        "--keep",
        nargs="?",
        const="\0home",  # A NUL cannot occur in argv. The surface test checks keeping's mark.
        metavar="FILE",
        help=(
            "keep the run's graded answers in the box's root-only home by run id, "
            "or give an absolute path for a new root-only file outside backup roots and every checkout. "
            "Use one slice: research-qa-synthesis, research-qa-trap or research-qa-poisoned-premise "
            "with --kind manual or --kind candidate --stack ci."
        ),
    )
    eval_run.set_defaults(handler=_run_eval, command_path="eval run")
    eval_reference = eval_sub.add_parser(
        "reference", help="write or print a reference from a recorded run"
    )
    eval_reference.add_argument(
        "--run",
        required=True,
        metavar="ID",
        help="recorded evaluation run id",
    )
    eval_reference.add_argument(
        "--print", action="store_true", help="print the reference files as JSON lines to standard output",
    )
    eval_reference.set_defaults(handler=_run_reference, command_path="eval reference")
    eval_pair = eval_sub.add_parser(
        "pair",
        help=(
            "compare two recorded judgments runs on retrieval metrics or pair two arms of recorded research-qa-synthesis runs "
            "on the judge's grades. Writes nothing and gives no pass or fail."
        ),
        description=(
            "Pair two recorded judgments runs and report each metric's paired verdict beside each arm's "
            "unjudged top-ten passages and lost gold. Use --assessed with judgments to include a second "
            "verdict that combines model grades with the attorneys' grades. "
            "The command also pairs two arms of recorded research-qa-synthesis runs on the judge's grades. "
            "It writes nothing and gives no pass or fail."
        ),
    )
    eval_pair.add_argument(
        "--run", action="append", required=True, metavar="<run id>",
        help="tested run id. Repeat for a synthesis arm.",
    )
    eval_pair.add_argument(
        "--against", action="append", required=True, metavar="<run id>",
        help="comparand run id. Repeat for a synthesis arm.",
    )
    eval_pair.add_argument(
        "--assessed", metavar="<file>|-",
        help=("judgments only. Combine a model assessor's grades from a file or - for standard input "
              "with the attorneys' grades for a second verdict."),
    )
    eval_pair.set_defaults(handler=_run_pair, command_path="eval pair")
    eval_cross_judge = eval_sub.add_parser(
        "cross-judge",
        help="grade kept answers with the running judge",
        description="Grade kept answers as root and compare the two judges' grades. "
        "Without --kept, read the run's kept answers from the box's root-only home. "
        "Use a kept file from research-qa-synthesis, research-qa-trap or research-qa-poisoned-premise. "
        "Use --rehearsal to grade without recording or --close to remove the kept file after its pin is checked. "
        "For synthesis, use --self-agreement with --seed to measure how consistently the generator grades the answers it wrote.",
    )
    eval_cross_judge.add_argument("--run", required=True, metavar="<run id>", help="source run id in the kept file")
    eval_cross_judge.add_argument(
        "--kept", metavar="<file>",
        help="absolute path to the kept answers file. Omit --kept to read the run's kept answers from the box's root-only home",
    )
    eval_cross_judge.add_argument("--judge", metavar="<repository>", help="repository of the running judge")
    eval_cross_judge.add_argument("--rehearsal", action="store_true", help="allow a source without a recorded kept pin and skip recording")
    eval_cross_judge.add_argument("--force", action="store_true", help="allow a start outside the quiet window")
    eval_cross_judge.add_argument("--close", action="store_true", help="verify and remove the kept file")
    eval_cross_judge.add_argument(
        "--self-agreement", choices=("shipped", "sampled"),
        help="regrade with the generator that wrote the kept answers, at the shipped settings or sampling every grading",
    )
    eval_cross_judge.add_argument("--seed", type=int, metavar="<int>", help="seed for self-agreement, never 0")
    eval_cross_judge.set_defaults(handler=_run_cross_judge, command_path="eval cross-judge")

    proposals = commands.add_parser(
        "proposals",
        help="read the improvement proposals",
        description="read the improvement proposals; read-only report unless --record writes one count row as root",
    )
    proposals.add_argument(
        "--record",
        action="store_true",
        help="write the count as one row; needs root (bare form reads and writes nothing)",
    )
    proposals.set_defaults(handler=_run_proposals, command_path="proposals")

    feedback = commands.add_parser("feedback", help="review kept feedback")
    feedback_sub = feedback.add_subparsers(dest="subcommand", metavar="<subcommand>", required=True)
    review = feedback_sub.add_parser(
        "review",
        help="review kept rated turns one at a time",
        description=(
            "Review kept rated turns one at a time at a terminal and write adopted questions to the candidates file. "
            "Needs root."
        ),
    )
    review.add_argument("--reviewer", required=True, metavar="<role-id>", help="the reviewer's role ID")
    review.set_defaults(handler=_run_review, command_path="feedback review")

    status = commands.add_parser(
        "status",
        help="the box status: what needs attention now",
        description=(
            "the box status: needs attention, waiting on you, "
            "at a glance, developer (the build box); needs root; "
            "read-only unless --record writes the count of pages as root"
        ),
    )
    status.add_argument(
        "--record", action="store_true",
        help="write the count of firing, unsilenced pages as root for the textfile collector",
    )
    status.set_defaults(handler=_run_status, command_path="status")

    logs = commands.add_parser(
        "logs",
        help="print a service's or scheduled job's log lines",
        description=(
            "Print GIDEON's log lines from the system journal for services and scheduled jobs. "
            "Needs root and writes nothing."
        ),
    )
    logs.add_argument("names", nargs="+", metavar="<name>", help="service or scheduled job name")
    logs.add_argument("--since", metavar="<time>", help="show entries at or after this time")
    logs.add_argument("--follow", action="store_true", help="keep printing new entries as they arrive")
    logs.add_argument(
        "--grep", metavar="<pattern>",
        help="match a regular expression, case-insensitive when the pattern is all lowercase",
    )
    logs.add_argument(
        "--stack", choices=(CI_STACK, DRILL_STACK), help="select a stack (default: this box's own stack)",
    )
    logs.set_defaults(handler=host_cli.run_logs, command_path="logs")

    backup = commands.add_parser("backup", help="backup set, off-box push, drill")
    backup_sub = backup.add_subparsers(dest="subcommand", metavar="<subcommand>", required=True)
    backup_run = backup_sub.add_parser(
        "run", help="snapshot + pgBackRest + manifest"
    )
    backup_run.add_argument(
        "--full", action="store_true", help="force a full pgBackRest backup"
    )
    backup_run.add_argument(
        "--label", metavar="<label>", help="operator label for a safety backup"
    )
    backup_run.set_defaults(handler=host_cli.run_backup_run, command_path="backup run")
    push = backup_sub.add_parser(
        "push", help="one rsync-over-SSH to backup.target"
    )
    push.add_argument(
        "--verify-all", action="store_true", help="verify every inventoried file"
    )
    push.set_defaults(handler=host_cli.run_backup_push, command_path="backup push")
    drill = backup_sub.add_parser(
        "drill", help="restore drill into the gideon-drill project"
    )
    drill.add_argument(
        "--retry", action="store_true",
        help="start the scheduled drill if its last run was refused because another command held the engine, "
        "otherwise do nothing",
    )
    drill.set_defaults(handler=host_cli.run_backup_drill, command_path="backup drill")

    archive = commands.add_parser(
        "archive", help="the source archive: what the releases pin, copied off the box"
    )
    archive_sub = archive.add_subparsers(
        dest="subcommand", metavar="<subcommand>", required=True
    )
    archive_push_help = (
        "send every pinned snapshot file, the lockfiles directory, and every pinned "
        "model revision the box holds to the office's source archive; check each "
        "copy by hash and write one record row; the build box alone"
    )
    archive_push = archive_sub.add_parser(
        "push", help=archive_push_help, description=archive_push_help
    )
    archive_push.set_defaults(handler=host_cli.run_archive_push, command_path="archive push")

    restore = commands.add_parser(
        "restore", help="restore from a backup set"
    )
    restore.add_argument(
        "--from",
        dest="source",
        choices=["staging", "target"],
        required=True,
        help="restore from local staging or the off-box target",
    )
    restore_target = restore.add_mutually_exclusive_group()
    restore_target.add_argument("--at", metavar="<ts>", help="point in time to restore to")
    restore_target.add_argument(
        "--set",
        metavar="<label>",
        help="restore the named staging set to its archive boundary; rollback is a restore",
    )
    restore_target.add_argument(
        "--archive-end",
        action="store_true",
        help=(
            "replay the local archive to its end for a cluster that does not answer; "
            "Postgres alone, every other root left in place"
        ),
    )
    restore.set_defaults(handler=host_cli.run_restore, command_path="restore")

    audit = commands.add_parser("audit", help="the append-only audit log")
    audit_sub = audit.add_subparsers(dest="subcommand", metavar="<subcommand>", required=True)
    query = audit_sub.add_parser(
        "query",
        help="read audit rows by knowledge-base, user, or chat ID",
        description="Read audit rows that match all supplied selectors. Supply at least one of --kb, --user, or --chat.",
    )
    query.add_argument("--kb", metavar="<id>", help="knowledge-base id")
    query.add_argument("--user", metavar="<id>", help="Open WebUI user id")
    query.add_argument("--chat", metavar="<id>", help="chat id")
    query.add_argument(
        "--since", metavar="<date or minute>",
        help="inclusive start in office time (YYYY-MM-DD or YYYY-MM-DD HH:MM)",
    )
    query.add_argument(
        "--until", metavar="<date or minute>",
        help="exclusive end in office time (YYYY-MM-DD or YYYY-MM-DD HH:MM). A date includes its whole day.",
    )
    query.add_argument("--json", action="store_true", help="print the full rows as a JSON array")
    query.set_defaults(handler=host_cli.run_audit_query, command_path="audit query")

    tables = commands.add_parser("tables", help="read GIDEON's own tables")
    tables_sub = tables.add_subparsers(dest="subcommand", metavar="<subcommand>", required=True)
    tables_read = tables_sub.add_parser(
        "read",
        help="read tables using plain SQL on standard input",
        description=(
            "Read GIDEON's own tables as a read-only role. Supply plain SQL on standard input "
            "and receive CSV on standard output. The role has no access to the frontend database."
        ),
    )
    tables_read.add_argument(
        "--set", action="append", default=[], metavar="NAME=VALUE",
        help=(
            "set a SQL variable (repeatable). Start the name with a lowercase letter and use only "
            "lowercase letters, digits, and underscores. Values are visible in command arguments, "
            "so keep secrets out."
        ),
    )
    tables_read.set_defaults(handler=host_cli.run_tables_read, command_path="tables read")

    retention = commands.add_parser("retention", help="retention sweeps")
    retention_sub = retention.add_subparsers(dest="subcommand", metavar="<subcommand>", required=True)
    sweep = retention_sub.add_parser(
        "sweep",
        help="delete expired chats, their uploads, and feedback rows",
        description=(
            "Delete chats idle past the office's retention, the files their messages name, "
            "and feedback rows past that interval or left on a swept chat. "
            "The next sweep also deletes feedback rows from a chat its user deleted. "
            "Write one audit row per swept chat. "
            "The sweep also drops operational records older than a year and the frontend audit archives of that age. "
            "When a chat expires or its user deletes it, that night's sweep removes the chat's files "
            "from the search index."
        ),
    )
    sweep.set_defaults(handler=host_cli.run_retention_sweep, command_path="retention sweep")

    window = commands.add_parser("window", help="record and show the office's maintenance window")
    window_sub = window.add_subparsers(dest="subcommand", metavar="<subcommand>", required=True)
    window_set = window_sub.add_parser("set", help="record a maintenance window or move the standing window")
    window_set.add_argument(
        "--start", required=True, metavar="<YYYY-MM-DD HH:MM>", help="start in the office timezone",
    )
    window_set.add_argument(
        "--end", required=True, metavar="<YYYY-MM-DD HH:MM>", help="end in the office timezone",
    )
    window_set.add_argument(
        "--silence", action="append", default=[], metavar="<rule title>",
        help="silence the named alert rule for the window (repeatable)",
    )
    window_set.set_defaults(handler=host_cli.run_window_set, command_path="window set")
    window_withdraw = window_sub.add_parser("withdraw", help="withdraw the standing maintenance window")
    window_withdraw.set_defaults(handler=host_cli.run_window_withdraw, command_path="window withdraw")
    window_show = window_sub.add_parser("show", help="show the standing maintenance window")
    window_show.add_argument("--note", action="store_true", help="print only the release note sentence")
    window_show.set_defaults(handler=host_cli.run_window_show, command_path="window show")

    announcements = commands.add_parser("announcements", help="manage frontend announcements")
    announcements_sub = announcements.add_subparsers(dest="subcommand", metavar="<subcommand>", required=True)
    announcements_sync = announcements_sub.add_parser(
        "sync", help="synchronize frontend banners with the standing announcements",
    )
    announcements_sync.set_defaults(handler=host_cli.run_announcements_sync, command_path="announcements sync")

    alerts = commands.add_parser("alerts", help="alerting")
    alerts_sub = alerts.add_subparsers(dest="subcommand", metavar="<subcommand>", required=True)
    test = alerts_sub.add_parser(
        "test", help="send one test message through the relay"
    )
    test.set_defaults(handler=host_cli.run_alerts_test, command_path="alerts test")

    _label_stub_groups(commands)
    return parser


def _plain_requested(argv: Sequence[str]) -> bool:
    """Read the top-level plain option before argparse can colour its output."""

    for token in argv:
        if token in ("-", "--") or not token.startswith("-"):
            break
        # This flag's long-option prefixes are unambiguous among the top-level options.
        if token.startswith("--") and _PLAIN_FLAG.startswith(token):
            return True
    return False


def main(argv: Sequence[str] | None = None, *, host: Host | None = None) -> int:
    tokens = sys.argv[1:] if argv is None else argv
    plain = _plain_requested(tokens)
    previous = {key: os.environ.get(key) for key in _PLAIN_ENVIRONMENT} if plain else {}
    try:
        if plain:
            os.environ.update(_PLAIN_ENVIRONMENT)
        report.set_form_from_environment(os.environ)
        parser = build_parser()
        args = parser.parse_args(tokens)

        @cache
        def clear_unit() -> int:
            if not args.command_path:
                return 0
            return unitstate.clear_failed(RealHost() if host is None else host, args, parser.parse_silently)

        args.clear_unit = clear_unit
        with (
            sysio.plain_copy(os.environ) as copier,
            style.styled_output(
                plain=args.plain or not args.command_path,
                environment=os.environ,
                foreign_stdout=args.command_path in _FOREIGN_STDOUT_COMMANDS,
                bound=partial(menu.display_command_bound, parser=parser),
                copier=copier,
            ),
        ):
            result: int = args.handler(args)
            return clear_unit() if result == 0 else result
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
