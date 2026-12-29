"""CLI surface for the clean-VM acceptance harness."""

import argparse
import base64
import re
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import cast

from gideon.host.sysio import LstatHost, PathLike, RealHost
from tools.acceptance import ldapstandin, pair, smtpsink
from tools.acceptance.context import (
    DEFAULT_COTENANT_VM_NAMES,
    DEFAULT_PAIR_VM_NAMES,
    DEFAULT_RESTORE_VM_NAME,
    DEFAULT_SITE_PATH,
    DEFAULT_VM_NAME,
    FULL_RESTORE_MEMORY_MIB,
    HARNESS_ROOT,
    RunSpec,
    SinkFactory,
    StandInFactory,
)
from tools.acceptance.run import (
    COTENANT_AFTER_IDENTIFIERS,
    COTENANT_BEFORE_IDENTIFIERS,
    FULL_RESTORE_IDENTIFIERS,
    PAIR_AFTER_IDENTIFIERS,
    PAIR_BEFORE_IDENTIFIERS,
    STAGE_IDENTIFIERS,
    form_stages,
    run,
)
from tools.pinwatch.fetch import Fetcher, UrllibFetcher


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m tools.acceptance",
        description="Build and drive the GIDEON clean-VM acceptance run.",
    )
    parser.add_argument("ref")
    form = parser.add_mutually_exclusive_group()
    form.add_argument(
        "--full-restore",
        action="store_true",
        help="restore the box's newest set into a clean VM",
    )
    form.add_argument(
        "--cotenant",
        choices=("before", "after"),
        help="run with a synthetic co-tenant arriving before or after GIDEON",
    )
    form.add_argument(
        "--pair",
        choices=("before", "after"),
        help="run with Gideon Transcribe arriving before or after GIDEON",
    )
    parser.add_argument(
        "--synthetic-site",
        action="store_true",
        help="give the VM a site built from harness values and a directory for this run",
    )
    parser.add_argument(
        "--source", metavar="DIR", type=Path, help="read the ref and clone the mirror from DIR"
    )
    parser.add_argument(
        "--session-key", metavar="KEY", help="authorize the ed25519 public key's base64 field on csa2"
    )
    parser.add_argument(
        "--hold", metavar="SECONDS", help="wait after successful stages before removing the VM"
    )
    parser.add_argument("--name", default=None, metavar="VM")
    parser.add_argument("--transcribe-tag", metavar="TAG")
    parser.add_argument("--out", metavar="DIR")
    parser.add_argument("--keep", action="store_true")
    parser.add_argument(
        "--until",
        choices=tuple(
            dict.fromkeys(
                (
                    *STAGE_IDENTIFIERS,
                    *FULL_RESTORE_IDENTIFIERS,
                    *COTENANT_BEFORE_IDENTIFIERS,
                    *COTENANT_AFTER_IDENTIFIERS,
                    *PAIR_BEFORE_IDENTIFIERS,
                    *PAIR_AFTER_IDENTIFIERS,
                )
            )
        ),
        help="stop after this stage (use provision-2 for the second provision)",
    )
    parser.add_argument("--dry-run", action="store_true")
    return parser


def _safe_ref(ref: str) -> str:
    """Make a ref suitable for the default output directory."""

    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", ref).strip("-.")
    return safe or "ref"


def default_out(ref: str, name: str) -> Path:
    """./acceptance-out/<ref>/, with the VM name appended for a non-default run."""

    leaf = _safe_ref(ref) if name == DEFAULT_VM_NAME else f"{_safe_ref(ref)}-{_safe_ref(name)}"
    return Path.cwd() / "acceptance-out" / leaf


def _valid_key(key: str) -> bool:
    # SSH encodes the algorithm and public key as two length-prefixed strings.
    if len(key) != 68:
        return False
    try:
        wire = base64.b64decode(key, validate=True)
    except ValueError:
        return False
    return len(wire) == 51 and wire.startswith(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20")


def _refuse(problem: str, fix: str) -> int:
    print(f"tools.acceptance: {problem}. Fix: {fix}.", file=sys.stderr)
    return 1


def _plan(spec: RunSpec, source: Path | None = None) -> None:
    stages = form_stages(spec)
    identifiers = ", ".join(stage.identifier for stage in stages)
    if spec.full_restore:
        form = " (full restore)"
    elif spec.cotenant:
        form = f" (co-tenant {spec.cotenant})"
    elif spec.pair:
        form = f" (pair {spec.pair})"
    elif spec.synthetic_site:
        form = " (synthetic site)"
    else:
        form = ""
    print(f"Acceptance dry run{form}:")
    print(f"stages: {identifiers}")
    if source is not None:
        print(f"source: {source}")
    if spec.hold_seconds is not None:
        print(f"hold: {spec.hold_seconds} seconds before teardown")
    print(f"run directory: {spec.run_dir}")
    print(f"output directory: {spec.out}")
    print(
        f"VM: {spec.vcpus} vCPUs, {spec.memory_mib / 1024:g} GiB RAM, machine pc, "
        "/usr/bin/qemu-system-x86_64, default libvirt network"
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    host: LstatHost | None = None,
    fetcher: Fetcher | None = None,
    root: Path | None = None,
    site_path: PathLike = DEFAULT_SITE_PATH,
    sleep: Callable[[float], None] = time.sleep,
    sink_factory: SinkFactory | None = None,
    standin_factory: StandInFactory | None = None,
) -> int:
    """Parse and run the acceptance harness over injectable box seams."""

    options = _parser().parse_args(argv)
    if options.synthetic_site:
        for form, given in (
            ("--full-restore", options.full_restore),
            ("--cotenant", options.cotenant),
            ("--pair", options.pair),
        ):
            if given:
                print(
                    f"tools.acceptance: --synthetic-site does not apply to {form}. "
                    f"Fix: omit {form}, or omit --synthetic-site.",
                    file=sys.stderr,
                )
                return 1
    if options.transcribe_tag is not None and options.pair is None:
        print(
            "tools.acceptance: --transcribe-tag requires --pair. "
            "Fix: pass --pair before or --pair after to use --transcribe-tag.",
            file=sys.stderr,
        )
        return 1
    if options.full_restore:
        selected_identifiers = FULL_RESTORE_IDENTIFIERS
    elif options.cotenant == "before":
        selected_identifiers = COTENANT_BEFORE_IDENTIFIERS
    elif options.cotenant == "after":
        selected_identifiers = COTENANT_AFTER_IDENTIFIERS
    elif options.pair == "before":
        selected_identifiers = PAIR_BEFORE_IDENTIFIERS
    elif options.pair == "after":
        selected_identifiers = PAIR_AFTER_IDENTIFIERS
    else:
        selected_identifiers = STAGE_IDENTIFIERS
    if options.until is not None and options.until not in selected_identifiers:
        if options.until in STAGE_IDENTIFIERS:
            if options.full_restore:
                other_flag = "omit --full-restore"
            elif options.cotenant:
                other_flag = "omit --cotenant"
            else:
                other_flag = "omit --pair"
        elif options.until in FULL_RESTORE_IDENTIFIERS:
            other_flag = "--full-restore"
        elif options.until in COTENANT_BEFORE_IDENTIFIERS:
            other_flag = "--cotenant before"
        elif options.until in COTENANT_AFTER_IDENTIFIERS:
            other_flag = "--cotenant after"
        elif options.until in PAIR_BEFORE_IDENTIFIERS:
            other_flag = "--pair before"
        else:
            other_flag = "--pair after"
        print(
            f"tools.acceptance: --until {options.until} is not valid for this form. "
            f"Fix: {other_flag} to use that stage.",
            file=sys.stderr,
        )
        return 1
    for flag, value in (("--source", options.source), ("--session-key", options.session_key)):
        if value is not None and not options.synthetic_site:
            return _refuse(f"{flag} requires --synthetic-site", f"add --synthetic-site or omit {flag}")
    if options.source is not None and not options.source.is_absolute():
        return _refuse("--source requires an absolute path", "pass the full repository path")
    if options.session_key is not None and not _valid_key(options.session_key):
        return _refuse("invalid --session-key", "pass only the base64 field of an ssh-ed25519 key")
    hold_seconds = None
    if options.hold is not None:
        if options.session_key is None:
            return _refuse("--hold requires --session-key", "supply --session-key or omit --hold")
        if options.keep:
            return _refuse("--hold conflicts with --keep", "omit --keep or --hold")
        if options.until in selected_identifiers[: selected_identifiers.index("boot")]:
            return _refuse("--hold requires a running VM", "use --until boot or a later stage")
        if not (options.hold.isascii() and options.hold.isdecimal()) or int(options.hold) == 0:
            return _refuse("invalid --hold", "pass a positive whole number of seconds")
        hold_seconds = int(options.hold)
    checkout = root or Path(__file__).resolve().parents[2]
    io = host or RealHost()
    if options.name is not None:
        vm_name = options.name
    elif options.full_restore:
        vm_name = DEFAULT_RESTORE_VM_NAME
    elif options.cotenant:
        vm_name = DEFAULT_COTENANT_VM_NAMES[options.cotenant]
    elif options.pair:
        vm_name = DEFAULT_PAIR_VM_NAMES[options.pair]
    else:
        vm_name = DEFAULT_VM_NAME
    # Absolute whatever the caller typed: libvirt opens the console log by path
    # from its own working directory, and the workflow names --out relative to
    # the runner's workspace (the v0.1.0 tag run refused at boot on it).
    # Resolved whichever way it was chosen, so a link in the default's path
    # cannot carry the transcripts into the harness root unseen.
    output = (
        Path(options.out) if options.out is not None else default_out(options.ref, vm_name)
    ).resolve()
    if output.is_relative_to(HARNESS_ROOT.resolve()):
        print(
            f"tools.acceptance: --out {output} is inside the acceptance harness root. "
            f"Fix: name a directory outside {HARNESS_ROOT} for the run's transcripts and retry acceptance.",
            file=sys.stderr,
        )
        return 1
    # --out is the harness's own directory: its ownership is handed to the sudo
    # caller at the end, so it must be new or empty, never a directory that
    # already holds someone's files.
    if io.exists(output):
        try:
            occupied = bool(io.listdir(output))
        except OSError as exc:
            print(
                f"tools.acceptance: --out {output} is not a usable directory ({exc}). "
                "Fix: name a new or empty directory for the run's transcripts.",
                file=sys.stderr,
            )
            return 1
        if occupied:
            print(
                f"tools.acceptance: --out {output} exists and is not empty. "
                "Fix: name a new or empty directory for the run's transcripts.",
                file=sys.stderr,
            )
            return 1
    spec = RunSpec(
        ref=options.ref,
        resolved_commit="",
        vm_name=vm_name,
        run_dir=HARNESS_ROOT / vm_name,
        out=output,
        keep=options.keep,
        until=options.until,
        full_restore=options.full_restore,
        cotenant=options.cotenant or "",
        pair=options.pair or "",
        transcribe_tag=options.transcribe_tag or "",
        synthetic_site=options.synthetic_site,
        session_key=options.session_key or "",
        hold_seconds=hold_seconds,
    )
    if options.pair:
        spec = replace(spec, vcpus=pair.PAIR_VCPUS, memory_mib=pair.PAIR_MEMORY_MIB)
    if options.full_restore:
        spec = replace(spec, memory_mib=FULL_RESTORE_MEMORY_MIB)
    if options.dry_run:
        _plan(spec, options.source)
        return 0
    chosen_sink_factory = cast(SinkFactory, sink_factory or smtpsink.SmtpSink)
    return run(
        spec,
        host=io,
        fetcher=fetcher or UrllibFetcher(),
        checkout=checkout,
        source=options.source,
        site_path=Path(site_path),
        template_path=checkout / "tools/acceptance/domain.xml.tmpl",
        sleep=sleep,
        sink_factory=chosen_sink_factory,
        standin_factory=standin_factory or ldapstandin.LdapStandIn,
        stages=form_stages(spec),
    )
