"""The public repository's export boundary (slice-1 tickets 56, 79, 87–89).

The public repository receives a ``git archive`` of each release tag; the
paths listed here are omitted from the archive. ``.gitattributes``
mirrors the list as ``export-ignore`` lines and ``tests/test_export_boundary.py``
holds the two equal; the tests also import ``is_file_prefix``,
``text_pattern``, and ``excluded_modules``, the last holding every kept
Python file's imports to the modules the list does not omit. A whole test that reads an excluded path skips in an
exported tree by ``in_export_tree``; a single read uses ``absent_from_export``.
A kept path's absence is never tolerated.
A directory whose every file leaves is omitted whole so the archive keeps no empty directory.
Release-note patterns have matching ``export-ignore`` and ``-export-ignore``
lines in ``.gitattributes``. A kept pattern re-includes notes an omitted
pattern names.
A case file's ``.held-out.ids`` sidecar leaves with its excluded file, its
boundary and attributes lines added by the same commit that writes it, as held
by ``tests/test_export_boundary.py``.
A version's candidate paths are listed here and in the attributes before its
first append. The intake refuses until every path is excluded.
A version's sign-offs file leaves the export whole because its harvest lines
name excluded cases, with its boundary and attributes lines added by the commit
that writes it.
"""

import re
from collections.abc import Iterable
from fnmatch import fnmatchcase, translate
from pathlib import Path

EXCLUDED_PREFIXES = (
    ".scratch",  # the development tracker and its evidence
    "docs/handoffs",  # pre-work handoffs
    "docs/teach",  # the teaching workspace
    "docs/1-plans",  # TRIP implementation plans
    "docs/3-code-review",  # TRIP code reviews
    "docs/5-tuto",  # TRIP tutorials
    "docs/6-memo",  # TRIP engineering memos
    ".claude",  # the agents, hooks, settings, and skills
    "CLAUDE.md",  # the agents' project instructions
    "AGENTS.md",  # another harness's pointer to the agents' instructions
    "opencode.json",  # OpenCode's instruction list, naming omitted paths
    "CONTEXT.md",  # the development vocabulary
    "docs/agents",  # the agents' workflow documents
    ".out-of-scope",  # rejected enhancements
    "docs/4-unit-tests",  # the testing guide and coverage ledger
    "docs/release-notes/TEMPLATE.md",  # the release-note template
    "docs/box-ledger.md",  # the shared server's ledger
    "tools/tracker.py",  # the tracker board
    "tools/cycles.py",  # the cycles record
    "tools/proofs.py",  # the proofs queue
    "tools/rendered.py",  # the rendered tree reader
    "tools/testchanges.py",  # the land check reads omitted plans
    "tools/references.py",  # import a checked reference into the development checkout
    "tools/replay",  # the implement-phase replay engine
    "tools/briefing.py",  # the morning brief's composer
    "tools/briefwaits.py",  # the morning brief's window waits
    "tools/awaits.py",  # the notes lines' awaited-run reader
    "tools/tracedreds",  # the traced-reds register and its reader
    "tools/personsteps",  # the person's-step register and its reader
    "tools/archi.py",  # the architecture index check
    "tools/settings.py",  # the settings board
    "tools/settings_registry.py",  # the settings board's registry
    "tools/upstream",  # the upstream registry tool and its artifacts
    "tools/hostedtoolchain",  # the release's local toolchain image
    "tests/test_tracker.py",  # the tracker board's tests
    "tests/test_cycles.py",  # the cycles record's tests
    "tests/test_proofs.py",  # the proofs queue's tests
    "tests/test_rendered.py",  # the rendered tree reader's tests
    "tests/test_testchanges.py",  # the land check's tests
    "tests/test_references_tool.py",  # the reference importer's tests
    "tests/test_replay.py",  # the replay engine's tests
    "tests/test_awaits.py",  # the awaited-run reader's tests
    "tests/test_tracedreds.py",  # the traced-reds register and reader's tests
    "tests/test_personsteps.py",  # the person's-step register and reader's tests
    "tests/test_archi.py",  # the architecture index check's tests
    "tests/test_settings.py",  # the settings board's tests
    "tests/test_upstream.py",  # the upstream registry tool's tests
    "tests/fixtures/upstream",  # the upstream registry tool's test fixtures
    "tests/fixtures/brief",  # the morning brief's test fixtures
    "tests/fixtures/replay",  # the replay engine's synthetic transcripts
    "tests/test_skills_tree.py",  # the skills tree and its upstream license notice
    "tests/test_harness_map.py",  # the harness map's test
    "tests/test_evidence_hygiene.py",  # the tracker assets' secret check
    "tests/test_release_git.py",  # bin/release-git's tests
    "tests/test_release_lock.py",  # bin/release-lock's tests
    "tests/test_release_hold.py",  # bin/release-hold's tests
    "tests/test_release_tag.py",  # bin/release-tag's tests
    "tests/test_release_sign.py",  # bin/release-sign's tests
    "tests/test_release_await.py",  # bin/release-await's tests
    "tests/test_export_tree_check.py",  # bin/export-tree-check's tests
    "tests/test_export_toolchain_check.py",  # bin/export-toolchain-check's tests
    "tests/test_hostedtoolchain.py",  # the local toolchain image's tests
    "tests/test_venv_build.py",  # bin/venv-build's tests
    "tests/test_worktree_claim.py",  # bin/worktree-claim's tests
    "tests/test_worktree_remove.py",  # bin/worktree-remove's tests
    "tests/test_trip.py",  # bin/trip's tests
    "tests/test_dispatch.py",  # bin/dispatch's tests
    "tests/test_brief.py",  # bin/brief's tests
    "tests/test_briefing.py",  # the morning brief composer's tests
    "tests/test_briefwaits.py",  # the morning brief's window waits tests
    "tests/test_release_export.py",  # bin/release-export's tests
    "tests/test_codex_rounds.py",  # the Codex rounds record's tests
    "tests/test_codex_detached.py",  # bin/codex-detached's tests
    "tests/test_wait_for.py",  # bin/wait-for's tests
    "eval/seed/prototype-qa",  # harvested QA data pending a CSA ruling
    "eval/sets/eval-v1/judgments/queries.jsonl",  # harvest-derived judgment queries pending a CSA ruling
    "eval/sets/eval-v1/judgments/followups.jsonl",  # follow-ups carry harvest messages and borrow the queries' grades
    "eval/sets/eval-v1/judgments/judgments.jsonl",  # grades leave with the queries they name
    "eval/sets/eval-v1/research-qa/harvest.jsonl",  # harvest-derived research questions pending the same ruling
    "eval/sets/eval-v1/research-qa/candidates.jsonl",  # reviewed candidate questions
    "eval/sets/eval-v1/research-qa/signoffs.jsonl",  # the sign-offs name the excluded harvest cases and leave whole
    "tools/judgments",  # judgment intake tooling that loads the excluded flagger
    "tools/signoffs",  # the sign-off kit tooling
    "tests/test_judgments_assess.py",  # model assessor kit tests
    "tests/test_judgments_assessed.py",  # grades frame reader tests
    "tests/test_judgments_holegrades.py",  # kept hole grading tests
    "tests/test_judgments_candidates.py",  # candidates intake tests
    "tests/test_judgments_cited.py",  # judgment cited pool writer tests
    "tests/test_judgments_followups.py",  # follow-up workbook tests using the frozen flagger
    "tests/test_judgments_holes.py",  # judgment hole writer tests
    "tests/test_judgments_intake.py",  # judgment intake's excluded tests
    "tests/test_judgments_kit.py",  # judgment packet and grades intake tests
    "tests/test_judgments_passages.py",  # judgment passage resolver tests
    "tests/test_judgments_pool.py",  # judgment pool builder tests
    "tests/test_judgments_topup.py",  # judgment pool top-up tests
    "tests/test_judgments_batch.py",  # grading batch selector tests
    "tests/test_signoffs_kit.py",  # the sign-off kit excluded tests
    "tests/test_signoffs_successors.py",  # the successor builder's tests, which import the kit
    "eval/sets/eval-v1/build-gates/extraction.jsonl",  # the labelled harvest questions pending the same ruling
    "eval/sets/eval-v1/build-gates/extraction-variants.jsonl",  # the harvest questions' variants, pending the same ruling
    "eval/sets/eval-v1/build-gates/discovery-50",  # third parties' pages held privately, the cases carrying each source and hash
    "eval/sets/eval-v1/build-gates/discovery-50.transcriptions.jsonl",  # third parties' words held privately, the page marks kept
    "eval/sets/eval-v1/slices/extraction/harvest.ids",  # the harvest slice ids must leave with their excluded cases
    "eval/sets/eval-v1/slices/smoke/harvest.ids",  # the smoke harvest ids must leave with their excluded cases
    "eval/sets/eval-v1/slices/build-gates/harvest.ids",  # the build-gates harvest ids must leave with their excluded cases
    "eval/sets/eval-v1/slices/judgments",  # the judgments slice ids must leave with their excluded queries
    "eval/sets/eval-v1/slices/gold-drop",  # the gold-drop slice ids must leave with their excluded research questions
    "eval/sets/eval-v1/slices/research-qa-retrieval/harvest.ids",  # leave with the excluded research questions
    "eval/sets/eval-v1/slices/research-qa-retrieval/candidates.ids",  # candidate ids leave with their cases
    "eval/sets/eval-v1/slices/research-qa-synthesis/harvest.ids",  # leave with the excluded research questions
    "eval/sets/eval-v1/slices/research-qa-synthesis/candidates.ids",  # candidate ids leave with their cases
    "eval/sets/eval-v1/slices/research-qa-lookup/harvest.ids",  # leave with the excluded research questions
    "eval/sets/eval-v1/slices/research-qa-lookup/candidates.ids",  # candidate ids leave with their cases
    "eval/reference/extraction/harvest.json",  # the harvest reference must leave with its id list
    "eval/reference/smoke/harvest.json",  # the smoke harvest reference must leave with its id list
    "eval/reference/judgments",  # the judgments reference directory leaves whole with its excluded query list
    "eval/reference/research-qa-retrieval/harvest.json",  # the retrieval reference leaves with its excluded harvest list
    "eval/reference/research-qa-retrieval/candidates.json",  # candidate references leave with their id lists
    "eval/reference/research-qa-synthesis/harvest.json",  # the synthesis reference leaves with its excluded harvest list
    "eval/reference/research-qa-synthesis/candidates.json",  # candidate references leave with their id lists
    "eval/reference/research-qa-lookup/harvest.json",  # the lookup reference leaves with its excluded harvest list
    "eval/reference/research-qa-lookup/candidates.json",  # candidate references leave with their id lists
    ".github/workflows/pin-watch.yml",  # the box pin-watch workflow
    ".github/dependabot.yml",  # Dependabot's development-repository trigger
    "bin",  # the development lifecycle launcher, naming excluded paths
    "docs/runbooks/pin-watch-app-setup.md",  # the pin-watch setup runbook
    "docs/runbooks/ci-runner.md",  # the self-hosted runner runbook
    "tests/test_export_names.py",  # the exported-text tripwire
    "README.dev.md",  # the private documentation index
    "docs/2-changelog",  # the engineering record, one file per release
    "docs/ARCHI.md",  # the architecture map
    "docs/ARCHI-rules.md",  # the map's rules and budgets
    "docs/archi",  # the architecture leaves
    "docs/adr",  # the decision records
    "docs/research",  # the research notes
    "tests/test_archi_budget.py",  # the map and leaves' contract
    "tests/test_research_notes.py",  # the research notes' contract
    "tests/test_spec_current.py",  # the build spec's in-place form, reading .scratch
    "tests/test_census.py",  # the matter census test, loading the script from .scratch
)

OMITTED_NOTE_PATTERNS = (
    "docs/release-notes/v0.[123].*.md",  # the early minors' patch notes stay private
)
KEPT_NOTE_PATTERNS = (
    "docs/release-notes/v0.[23].0.md",  # the public notes for the two earlier minors
)


def candidate_paths(version: str, slices: Iterable[str], references: Iterable[str]) -> tuple[str, ...]:
    """Return the repository paths for a candidate pair, its slice lists and their references."""

    root = f"eval/sets/{version}"
    return (
        f"{root}/research-qa/candidates.jsonl",
        f"{root}/judgments/queries.jsonl",
        *(f"{root}/slices/{name}/candidates.ids" for name in slices),
        *(f"eval/reference/{name}/candidates.json" for name in references),
    )


def is_excluded(relative_posix_path: str) -> bool:
    """Return whether a repository-relative path is an excluded path."""

    if any(
        relative_posix_path == prefix
        or relative_posix_path.startswith(prefix + "/")
        for prefix in EXCLUDED_PREFIXES
    ):
        return True
    return any(
        fnmatchcase(relative_posix_path, pattern) for pattern in OMITTED_NOTE_PATTERNS
    ) and not any(
        fnmatchcase(relative_posix_path, pattern) for pattern in KEPT_NOTE_PATTERNS
    )


def omitted_note_text_pattern() -> re.Pattern[str]:
    """Match omitted versioned release-note paths embedded in text."""

    def alternatives(patterns: tuple[str, ...]) -> str:
        # Drop the whole-string anchor and limit the patch wildcard to digits.
        return "|".join(
            translate(pattern).rpartition(")")[0].replace(".*", "[0-9]+") + ")"
            for pattern in patterns
        )

    end = r"(?![A-Za-z0-9_/-]|\.[A-Za-z0-9_./-])"
    omitted = alternatives(OMITTED_NOTE_PATTERNS)
    kept = alternatives(KEPT_NOTE_PATTERNS)
    return re.compile(rf"(?<![A-Za-z0-9_.-])(?!(?:{kept}){end})(?:{omitted}){end}")


def excluded_modules() -> tuple[str, ...]:
    """Return the dotted module names the excluded prefixes spell.

    A trailing ``.py`` is dropped from the last segment, and a prefix with a
    segment that is no Python identifier (``CLAUDE.md``, ``docs/1-plans``)
    names no module. The names come from the spelling alone, so they read the
    same in an exported tree, where none of the omitted files exist.
    """

    names: list[str] = []
    for prefix in EXCLUDED_PREFIXES:
        parts = prefix.removesuffix(".py").split("/")
        if all(part.isidentifier() for part in parts):
            names.append(".".join(parts))
    return tuple(names)


def is_file_prefix(root: Path, prefix: str) -> bool:
    """Return whether an existing prefix is a file; absent prefixes are directories."""

    return (root / prefix).is_file()


def text_pattern(root: Path, prefix: str) -> re.Pattern[str]:
    """Build a text matcher for a path prefix using its shape under ``root``."""

    if "/" not in prefix and not prefix.startswith("."):
        # A bare top-level name (`bin`, `CLAUDE.md`) is a path only at a path's
        # start: not after a path character, so `/usr/bin` and `.venv/bin` are not it.
        return re.compile(
            r"(?<![A-Za-z0-9_.\\/'\"-])"
            + re.escape(prefix)
            + r"(?:/|(?![A-Za-z0-9_.-]))"
        )
    if is_file_prefix(root, prefix):
        return re.compile(re.escape(prefix) + r"(?![A-Za-z0-9_./-])")
    return re.compile(re.escape(prefix) + r"(?:/|(?![A-Za-z0-9_.-]))")


def absent_from_export(path: str | Path, root: Path) -> bool:
    """Return whether an excluded repository-relative path is absent under ``root``."""

    relative_posix_path = Path(path).as_posix()
    return is_excluded(relative_posix_path) and not (root / relative_posix_path).exists()


def in_export_tree(root: Path) -> bool:
    """Return whether ``root`` has none of the repository's excluded paths."""

    return not any((root / prefix).exists() for prefix in EXCLUDED_PREFIXES)
