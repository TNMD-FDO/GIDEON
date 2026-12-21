"""Copy a sample's canonical case-law texts into the sibling's store."""

import stat
import time
from collections.abc import Callable
from dataclasses import dataclass

from gideon.host import cas, report, staging
from gideon.host.index import record, sample
from gideon.host.index.generations import GenerationInputs
from gideon.host.render.ci import CI_CASELAW_CAS_ROOT
from gideon.host.report import Problem
from gideon.host.sysio import BytesHost, Host, PathLike


@dataclass(frozen=True, slots=True)
class TextCounts:
    """Selected documents, distinct texts, copy counts, and elapsed seconds."""

    documents: int
    texts: int
    copied: int
    present: int
    seconds: int


def _up_fix(command_path: str) -> str:
    return f"Run sudo python3 -m tools.cistack up, then run {report.command(command_path)} again."


def _rebuild_fix(name: str, command_path: str) -> str:
    return (
        "Run sudo python3 -m tools.cistack down --wipe, then sudo python3 -m tools.cistack up, "
        f"then {report.command(command_path)}, then {report.command(f'index promote {name}')}."
    )


def _present(host: Host, root: PathLike, name: str, command_path: str) -> bool | Problem:
    """Check an object's presence in the sibling by stat alone."""

    try:
        state = host.stat(cas.object_path(name, root))
    except FileNotFoundError:
        return False
    except OSError as error:
        return Problem(
            f"sibling case-law text stat failed ({type(error).__name__})",
            f"Repair the sibling's case-law store. {_up_fix(command_path)}",
        )
    if not stat.S_ISREG(state.st_mode):
        return Problem("sibling case-law text is not a file", f"Repair the sibling's case-law store. {_up_fix(command_path)}")
    return True


def copy_texts(
    host: BytesHost, corpus_dir: PathLike, rendered_dir: PathLike, inputs: GenerationInputs,
    command_path: str, *, production_root: PathLike = cas.ROOT,
    sibling_root: PathLike = CI_CASELAW_CAS_ROOT, monotonic: Callable[[], float] = time.monotonic,
) -> TextCounts | Problem:
    """Copy today's selection from production, then check the sibling's whole manifest."""

    assert inputs.sample is not None
    started_at = monotonic()
    try:
        root = host.stat(sibling_root)
    except OSError as error:
        return Problem(f"sibling case-law store root is unavailable ({type(error).__name__})", _up_fix(command_path))
    if not stat.S_ISDIR(root.st_mode):
        return Problem("sibling case-law store root is not a directory", _up_fix(command_path))

    source = inputs.snapshot[:-staging.DATE_SUFFIX_LENGTH]
    snapshot_date = inputs.snapshot[-10:]
    scope = record.read_scope(
        host, corpus_dir, inputs.collection, source, snapshot_date, tuple(sorted(inputs.courts)), command_path,
    )
    if isinstance(scope, Problem):
        return scope
    selection = inputs.sample
    source_ids = {document.source_id for document in selection.gold} | set(selection.cited_source_ids)
    documents = 0
    texts: set[str] = set()
    for doc_id, row_source, opinion_id, digest in scope:
        if sample.in_sample(inputs.label, source_ids, selection.fill_per_million, row_source, opinion_id, doc_id):
            documents += 1
            texts.add(digest)

    copied = 0
    for digest in sorted(texts):
        present = _present(host, sibling_root, digest, command_path)
        if isinstance(present, Problem):
            return present
        if present:
            continue
        data = cas.get(host, digest, root=production_root)
        if isinstance(data, Problem):
            return data
        stored = cas.put(host, data, root=sibling_root)
        if isinstance(stored, Problem):
            return stored
        copied += 1

    manifest = record.read_manifest_rows(host, rendered_dir, inputs.name, command_path)
    if isinstance(manifest, Problem):
        return manifest
    absent = 0
    for digest in sorted({digest for _, digest, _ in manifest}):
        present = _present(host, sibling_root, digest, command_path)
        if isinstance(present, Problem):
            return present
        if not present:
            absent += 1
    if absent:
        return Problem(f"sample manifest has {absent} absent texts", _rebuild_fix(inputs.name, command_path))
    return TextCounts(documents, len(texts), copied, len(texts) - copied, int(monotonic() - started_at))
