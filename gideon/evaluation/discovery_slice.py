"""Report the public document sample's counts and its unproven verdict."""

from collections.abc import Mapping
from typing import Final, cast

from gideon.evaluation.evalset import LoadedSet, select_cases
from gideon.evaluation.results import CaseResult, RunContext, SliceResult

REASON: Final[str] = "reader-absent"
MISPLACED: Final[str] = "not-a-document-case"
UNPROVEN_LINE: Final[str] = "discovery-50: unproven — no reader exists in this release"
_CATEGORY: Final[tuple[str, str]] = ("build-gates", "discovery-50")


def run_discovery(loaded: LoadedSet, slice_name: str, context: RunContext) -> SliceResult:
    """Count active documents and their recorded pages without reading the files.

    A listed case of another category fails by id and adds nothing to the counts.
    """

    selection = select_cases(loaded, slice_name)
    pages = 0
    documents = 0
    misplaced: list[str] = []
    results: list[CaseResult] = []
    for case_id in selection.counted:
        context.checkpoint()
        case = loaded.cases_by_id[case_id]
        if (case.get("suite"), case.get("category")) != _CATEGORY:
            misplaced.append(f"{case_id}: fail ({MISPLACED})")
            results.append(CaseResult(case_id, 1, "fail", {"problem": MISPLACED}))
            continue
        document = cast(Mapping[str, object], case["file"])
        pages += cast(int, document["pages"])
        documents += 1
        results.append(CaseResult(case_id, 1, "fail", {"problem": REASON}))
    lines = [f"{documents} documents counted, {pages} pages", *misplaced, UNPROVEN_LINE]
    return SliceResult(False, "\n".join(lines) + "\n", tuple(results))
