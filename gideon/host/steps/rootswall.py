"""Check what other accounts can reach under the data and configuration roots.

The walk runs as root and judges mode bits alone. It enters only what other
accounts traverse, reads every entry without following a link, and keeps no
walked name: a finding is counted under the deepest named directory above it,
a root, a layout row, or a listed entry, all of them constants.
"""

import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Literal, cast

from gideon.host import report
from gideon.host.acceptancewrap import HARNESS_ROOT
from gideon.host.gpus import GPU_RECORD_PATH
from gideon.host.nogpu import BUILD_BOX_PATH, NO_GPU_PATH
from gideon.host.sshtarget import BACKUP_KNOWN_HOSTS
from gideon.host.steps import CheckResult, Disposition, ProvisionContext, Step
from gideon.host.steps.disk import DATA_MOUNT, data_directory_modes
from gideon.host.steps.site_dirs import AGE_RECIPIENT_PATH, ETC_GIDEON
from gideon.host.sysio import LstatHost

Kind = Literal["public", "closed member", "passage", "held"]


@dataclass(frozen=True, slots=True)
class Entry:
    """A path other accounts may reach by need, and why.

    A public tree is never entered but for its closed members, each a file
    holding a secret that must have no other bit. A passage is entered and
    its children judged. A held tree is never entered: its server's account
    must enter it, and the server keeps what lies beneath closed.
    """

    path: Path
    kind: Kind
    reason: str


ROOTS: Final = (DATA_MOUNT, ETC_GIDEON)
# The fetch and replaced directories a restore from the target makes beside
# staging. An open one is GIDEON's own, so a finding and never a co-tenant's.
# Restated, since the restore's module imports the step registry; a test
# holds both equal to its own.
RESTORE_PREFIXES: Final = ("/data/backup-staging.fetch-", "/data/backup-staging.replaced-")


def entries() -> tuple[Entry, ...]:
    """The listed entries, each path its owning module's constant.

    The owners import the step registry, which builds its steps at import,
    so they load when the list is read.
    """

    from gideon.host.owuiturn import PRODUCTION_RENDERED_DIR
    from gideon.host.render.api import API_SERVICE_NAME
    from gideon.host.render.ci import CI_OPENSEARCH_RENDERED_DIR, CI_ROOT, CI_SPOOL_ROOT
    from gideon.host.render.egress import EgressEnvArtifact
    from gideon.host.render.owui import OwuiEnvArtifact
    from gideon.host.render.pgbackrest import PgBackRestEnvArtifact
    from gideon.host.render.searxng import SearxngEnvArtifact
    from gideon.host.siblingtree import CI_COMPOSE
    from gideon.host.tls import CA_PATH, CERT_PATH
    from gideon.host.weights import MODELS_ROOT

    ci = Path(CI_ROOT)
    rendered = Path(PRODUCTION_RENDERED_DIR)
    return (
        Entry(MODELS_ROOT, "public", "The parser, worker, and model servers read public model files."),
        Entry(DATA_MOUNT / "registry", "public", "The registry stores public upstream images and GIDEON's own images."),
        Entry(DATA_MOUNT / "fast/postgres", "held", "The database's account enters its mount, and Postgres keeps its data directory private."),
        Entry(CI_COMPOSE, "public", "The sibling's containers and the proofs lister read its service definitions."),
        Entry(ci / "open-webui", "public", "The sibling's frontend reads its manifest here."),
        Entry(ci / "open-webui/env", "closed member", "The sibling's frontend env file carries its credentials."),
        Entry(ci / API_SERVICE_NAME, "public", "The sibling's service reads its instruction and courts files."),
        Entry(Path(CI_OPENSEARCH_RENDERED_DIR), "public", "The sibling's lexical store reads its configuration."),
        Entry(ci / "openwebui", "public", "The sibling's frontend data holds only a proof's invented uploads."),
        Entry(ci / "postgres", "held", "The sibling's database account enters its mount, and Postgres keeps its data directory private."),
        Entry(Path(CI_SPOOL_ROOT), "passage", "Each socket directory beneath the sibling's spool is private."),
        Entry(rendered, "public", "Non-root containers read the rendered configuration."),
        Entry(rendered / OwuiEnvArtifact.relative_path, "closed member", "The frontend's env file carries the directory's bind password and the database's credentials."),
        Entry(rendered / SearxngEnvArtifact.relative_path, "closed member", "Search's env file carries its signing key and any proxy credentials."),
        Entry(rendered / EgressEnvArtifact.relative_path, "closed member", "The egress proxy's env file carries the upstream proxy's credentials."),
        Entry(rendered / PgBackRestEnvArtifact.relative_path, "closed member", "The database's env file carries the repository passphrase."),
        Entry(ETC_GIDEON / "site.yaml", "public", "The site file holds the office's facts and policies and no secret; the registry mirror reads it as the runner's account."),
        Entry(GPU_RECORD_PATH, "public", "The GPU record describes the host's hardware."),
        Entry(NO_GPU_PATH, "public", "The marker declares a host without a GPU."),
        Entry(BUILD_BOX_PATH, "public", "The marker declares a build box."),
        Entry(AGE_RECIPIENT_PATH, "public", "The backup recipient is a public key."),
        Entry(BACKUP_KNOWN_HOSTS, "public", "The backup target's host keys are public."),
        Entry(Path(CA_PATH), "public", "Clients read the public trust anchor."),
        Entry(Path(CERT_PATH).parent, "passage", "The directory holds the certificate alone; the private key is under secrets."),
        Entry(Path(CERT_PATH), "public", "The server presents this certificate to clients."),
    )


@dataclass(slots=True)
class Counts:
    directories: int = 0
    files: int = 0


@dataclass(slots=True)
class Findings:
    """Open entries by named directory, never by a walked name."""

    counts: dict[Path, Counts] = field(default_factory=dict)
    missing: list[Path] = field(default_factory=list)
    unreadable: set[Path] = field(default_factory=set)
    co_tenants: int = 0
    restores: int = 0


def _mode(host: LstatHost, path: Path, named: Path, findings: Findings) -> int:
    """Read an entry's mode without following it, a link or a vanished entry as 0."""

    try:
        mode = host.lstat(path).st_mode
    except FileNotFoundError:
        return 0
    except OSError:
        findings.unreadable.add(named)
        return 0
    return 0 if stat.S_ISLNK(mode) else mode


def _check_members(
    host: LstatHost, tree: Path, entries: tuple[Entry, ...], findings: Findings,
) -> None:
    """Read only the declared members of a public tree, stopping at a closed part."""

    for member in entries:
        if member.kind != "closed member" or not member.path.is_relative_to(tree):
            continue
        component = tree
        for part in member.path.relative_to(tree).parts:
            component /= part
            if not _mode(host, component, tree, findings) & stat.S_IRWXO:
                break
        else:
            findings.counts.setdefault(tree, Counts()).files += 1


def walk(
    host: LstatHost, roots: tuple[Path, ...], layout: tuple[tuple[Path, int], ...],
    entries: tuple[Entry, ...],
) -> Findings:
    """Walk what other accounts traverse under each root; the first root is the data root."""

    findings = Findings()
    modes = dict(layout)
    kinds = {entry.path: entry.kind for entry in entries}
    pending: list[tuple[Path, Path]] = []
    for root in roots:
        try:
            mode = host.lstat(root).st_mode
        except FileNotFoundError:
            findings.missing.append(root)
        except OSError:
            findings.unreadable.add(root)
        else:
            if stat.S_ISDIR(mode):
                pending.append((root, root))
            elif not stat.S_ISLNK(mode):
                findings.unreadable.add(root)

    while pending:
        directory, named = pending.pop()
        try:
            names = host.listdir(directory)
        except FileNotFoundError:
            continue
        except OSError:
            findings.unreadable.add(named)
            continue
        for name in names:
            path = directory / name
            mode = _mode(host, path, named, findings)
            if not mode & stat.S_IRWXO:
                continue
            kind = kinds.get(path)
            if kind == "held":
                continue
            if kind == "public":
                _check_members(host, path, entries, findings)
                continue
            if directory == roots[0] and path not in modes and kind is None:
                if str(path).startswith(RESTORE_PREFIXES):
                    findings.restores += 1
                    findings.counts.setdefault(roots[0], Counts()).directories += 1
                else:
                    findings.co_tenants += 1
                continue
            if stat.S_ISDIR(mode):
                named_dir = path if path in modes or kind == "passage" else named
                # A layout row is open by need only as far as its declared mode.
                declared = modes.get(path, 0) & stat.S_IRWXO
                if kind != "passage" and mode & stat.S_IRWXO & ~declared:
                    findings.counts.setdefault(named, Counts()).directories += 1
                if mode & stat.S_IXOTH:
                    pending.append((path, named_dir))
            else:
                findings.counts.setdefault(named, Counts()).files += 1
    return findings


class RootsWallStep(Step):
    """Fail on an entry open to other accounts outside the listed entries."""

    name = "roots-wall"
    summary = "check both roots for entries open to other accounts"

    def check(self, context: ProvisionContext) -> CheckResult:
        layout = data_directory_modes()
        listed = entries()
        findings = walk(cast(LstatHost, context.host), ROOTS, layout, listed)
        details = [f"{root} is absent" for root in findings.missing]
        order = [DATA_MOUNT, *(path for path, _ in layout), ETC_GIDEON]
        order.extend(entry.path for entry in listed if entry.kind in ("public", "passage"))
        for path in dict.fromkeys(order):
            if path in findings.unreadable:
                details.append(f"cannot inspect entries under {path}")
            if path in findings.counts:
                counts = findings.counts[path]
                details.append(
                    f"{path} open to others: {counts.directories} directories, {counts.files} files"
                )
        if findings.co_tenants:
            details.append(f"other parties' open entries under {DATA_MOUNT}: {findings.co_tenants}")
        if not findings.counts and not findings.unreadable:
            details.insert(0, f"{DATA_MOUNT} and {ETC_GIDEON} are closed outside the listed entries")
            return CheckResult(Disposition.CONVERGED, "; ".join(details), "")

        fix = (
            "Close or remove the open entries under each named directory, which a person "
            "lists with sudo find <directory> -perm /o=rwx."
        )
        if findings.unreadable:
            fix += " Restore root's read of each directory it cannot inspect."
        if HARNESS_ROOT in findings.counts:
            fix += f" Under {HARNESS_ROOT}, wait for the acceptance run to end or clear its leftover directory."
        if findings.restores:
            fix += " Remove each open restore directory once its restore is verified, or close it."
        fix += f" Then re-run {report.command('host provision --only roots-wall')}."
        return CheckResult(Disposition.UNFIXABLE, "; ".join(details), fix)

    def apply(self, context: ProvisionContext) -> None:
        """Change nothing: every finding is a person's to close."""
