"""Collect eval gold and cited clusters for the sample build on the CI sibling."""

import argparse
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path

from gideon.evaluation import evalset
from gideon.host.index import build, sample
from gideon.host.index import header as context_header
from gideon.host.sysio import PathLike


def _gold_sources(loaded: evalset.LoadedSet) -> Iterator[tuple[str, str | None]]:
    """Walk judged and case-gold ids and hashes, then every sign-off's unversioned must-cite ids.

    A disputed case's gold is skipped, id and hash both: no runner reads the
    case, and its hash must not mark a document another case or a judgment
    names as changed.
    """

    for judgment in loaded.judgments:
        yield judgment.source_id, judgment.sha256
    for case_id in loaded.active_ids:
        if case_id in loaded.disputed_ids:
            continue
        gold = loaded.cases_by_id[case_id].get("gold", [])
        assert isinstance(gold, list)
        for entry in gold:
            assert isinstance(entry, dict)
            identifier, digest = entry["source_id"], entry["sha256"]
            assert isinstance(identifier, str) and isinstance(digest, str)
            yield identifier, digest
    for signoff in loaded.signoffs:
        for identifier in signoff.must_cite:
            yield identifier, None


def gold_documents(loaded: evalset.LoadedSet) -> tuple[sample.GoldDocument, ...]:
    """Collect sorted gold from judgments, sign-offs, and active cases.

    Judged and case-gold hashes take precedence over must-cite-only ids.
    """

    documents: dict[str, sample.GoldDocument] = {}
    for identifier, sha256 in _gold_sources(loaded):
        if sha256 is not None:
            documents[identifier] = sample.GoldDocument(identifier, sha256)
        else:
            documents.setdefault(identifier, sample.GoldDocument(identifier, None))
    return tuple(documents[identifier] for identifier in sorted(documents))


def cited_clusters(loaded: evalset.LoadedSet) -> tuple[int, ...]:
    """Collect sorted, distinct clusters cited by active, undisputed treatment cases."""

    clusters: set[int] = set()
    for case_id in loaded.active_ids:
        if case_id in loaded.disputed_ids:
            continue
        case = loaded.cases_by_id[case_id]
        if (case["suite"], case["category"]) != ("research-qa", "treatment"):
            continue
        expected = case["expected"]
        assert isinstance(expected, Mapping)
        relation = expected["relation"]
        assert isinstance(relation, Mapping)
        cited = relation["cited"]
        assert type(cited) is int
        clusters.add(cited)
    return tuple(sorted(clusters))


def gold_hashes(loaded: evalset.LoadedSet) -> Mapping[str, frozenset[str]]:
    """Collect sorted gold ids and every judged or case-gold hash, empty for must-cite-only ids.

    The gold-drop gate reads this gold alone. Treatment relations supply cited clusters separately.
    """

    hashes: dict[str, set[str]] = {}
    for identifier, sha256 in _gold_sources(loaded):
        values = hashes.setdefault(identifier, set())
        if sha256 is not None:
            values.add(sha256)
    return {identifier: frozenset(hashes[identifier]) for identifier in sorted(hashes)}


def run_sample_build(
    args: argparse.Namespace, *, checkout: PathLike | None = None,
    host: build.IndexHost | None = None, site_path: PathLike = "/etc/gideon/site.yaml",
    header: str | None = context_header.RELEASE_HEADER,
    report_generation: Callable[[str], None] | None = None,
) -> int:
    """Refuse eval-set findings before passing gold, cited clusters, and fill to the build."""

    root = Path(checkout) if checkout is not None else Path(__file__).parents[2]
    result = evalset.load_set(root / evalset.SET_ROOT)
    if result.findings:
        evalset.print_findings(result.findings)
        return 1
    assert result.loaded is not None
    selection = sample.SampleInputs(
        gold_documents(result.loaded), sample.SAMPLE_FILL_PER_MILLION, result.loaded.version,
        cited_clusters=cited_clusters(result.loaded),
    )
    return build.run_index_build(args, host=host, checkout=root, site_path=site_path, sample=selection,
                                 header=header, report_generation=report_generation)
