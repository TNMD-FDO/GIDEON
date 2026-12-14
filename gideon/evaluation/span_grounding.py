"""The ``span-grounding@1`` definition over a released answer and its passages.

This docstring is the definition's one home. A rule that changes takes the
next ``@N``.

A claim is a ``source_claim`` shown as ``sentence`` with a non-blank span in
the released text. A sentence with an unreadable field counts as unread.
Removed and placeholder sentences, user facts, and analysis are outside
the measure. Empty or blank released spans of otherwise eligible claims
count as citation-only and leave every denominator. The ordinal is the
one-based position among all sentences, including ones skipped.

Each claim names the distinct cited passage numbers the reply holds in number
order. A claim with none is passage-missing. A claim with any held passage
lacking attribution is attribution-missing. Neither is sent to the judge.
The slots give the released text of the claim and numbered passage blocks
with their attribution headings and bodies as supplied. The heading names
the case, court, year, authority tier, and section. The body's text supplies
any holding, fact, or treatment. The treatment signal is outside the slots.

The row document gives the definition and prompt ids, counts of unread and
citation-only sentences, and each claim's ordinal, passage numbers, chunk ids,
and verdict word or failure code. An unmeasured answer has no document.
The document carries no claim text, passage text, reason, or failure detail.

Only problem-free rows with a document contribute counts or shares. The report
pools supported over graded claims by summing counts and lists unsupported
claims by case id and ordinal. Failed gradings are counted by code alongside
passage-missing, attribution-missing, unread, citation-only, and answers with
no source claim. An answer holding an unread sentence is never counted as
having no source claim, since the unread sentence may have been one. The report
reads not yet measurable when no claim was graded.

For the paired report, each problem-free row with a graded claim contributes
its supported share to its case's repeats. The shared paired comparison uses
these values and the cases' cluster ids. If the comparand read fails or has
no support documents, the report reads not compared with a content-free
reason. The paired reading is report-only and never reaches the run's gate.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from itertools import pairwise
from typing import TYPE_CHECKING, Final

from gideon.evaluation import decision

if TYPE_CHECKING:
    from gideon.evaluation.research_door import FullReply
    from gideon.evaluation.results import JSONValue

DEFINITION_ID: Final = "span-grounding@1"
PROMPT_ID: Final = "claim-support@1"

SUPPORTED: Final = "supported"
UNSUPPORTED: Final = "unsupported"
VERDICTS: Final = frozenset({SUPPORTED, UNSUPPORTED})
_PASSAGE_MISSING: Final = "passage-missing"
_ATTRIBUTION_MISSING: Final = "attribution-missing"
_GRADING_FAILURES: Final = frozenset({
    "request-failed", "http-status", "finish-reason", "no-content", "invalid-json", "schema-violation",
})


def valid_claim(ordinal: object, passages: object, result_key: str, result: object) -> bool:
    """Check a claim's ordinal, ordered passage numbers, and keyed result."""

    if (
        type(ordinal) is not int or ordinal < 1
        or not isinstance(passages, (list, tuple))
        or any(type(number) is not int or number < 1 for number in passages)
        or any(first >= second for first, second in pairwise(passages))
        or not isinstance(result, str)
        or (not passages) != (result == _PASSAGE_MISSING)
    ):
        return False
    if result_key == "verdict":
        return result in VERDICTS
    return result_key == "failed" and (
        result in _GRADING_FAILURES or result in {_PASSAGE_MISSING, _ATTRIBUTION_MISSING}
    )


@dataclass(frozen=True, slots=True)
class Claim:
    """An eligible released span and the numbers of its held passages."""

    ordinal: int
    start: int
    end: int
    passages: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class Claims:
    """The claims in answer order and the two skipped sentence counts."""

    claims: tuple[Claim, ...]
    unread: int
    citation_only: int


@dataclass(frozen=True, slots=True)
class ClaimOutcome:
    """One claim's source ids and its verdict word or failure code."""

    ordinal: int
    passages: tuple[int, ...]
    chunk_ids: tuple[str, ...]
    result: str

    def __post_init__(self) -> None:
        key = "verdict" if self.result in VERDICTS else "failed"
        if not valid_claim(self.ordinal, self.passages, key, self.result):
            raise ValueError("invalid span grounding outcome")


@dataclass(frozen=True, slots=True)
class ClaimRequest(Mapping[str, str]):
    """The two judge slots and the ids used to record their verdict."""

    claim: Claim
    chunk_ids: tuple[str, ...]
    claim_text: str = field(repr=False)
    passages_text: str = field(repr=False)

    def __getitem__(self, key: str) -> str:
        if key == "claim":
            return self.claim_text
        if key == "passages":
            return self.passages_text
        raise KeyError(key)

    def __iter__(self) -> Iterator[str]:
        return iter(("claim", "passages"))

    def __len__(self) -> int:
        return 2

    def outcome(self, result: str) -> ClaimOutcome:
        """Keep a verdict word or judge failure code with the claim's ids."""

        return ClaimOutcome(self.claim.ordinal, self.claim.passages, self.chunk_ids, result)


@dataclass(frozen=True, slots=True)
class Reading:
    """The content-free reading of one answer."""

    claims: tuple[ClaimOutcome, ...]
    unread: int
    citation_only: int


@dataclass(frozen=True, slots=True)
class Row:
    """A case repeat's support reading and whether its metrics hold a problem."""

    case_id: str
    repeat: int
    problem: bool
    support: Reading | None


@dataclass(frozen=True, slots=True)
class Counts:
    """Tallies across the measured, problem-free answers."""

    graded: int
    supported: int
    failed: tuple[tuple[str, int], ...]
    passage_missing: int
    attribution_missing: int
    unread: int
    citation_only: int
    no_source_claim: int

    @property
    def share(self) -> float | None:
        """The supported share of graded claims."""

        return self.supported / self.graded if self.graded else None


@dataclass(frozen=True, slots=True)
class _SupportMetric:
    name: str = DEFINITION_ID
    higher_is_better: bool = True


def find_claims(reply: FullReply) -> Claims:
    """Read eligible spans from the terminal answer in sentence order."""

    numbers = {passage.number for passage in reply.passages}
    claims: list[Claim] = []
    unread = citation_only = 0
    for ordinal, span in enumerate(reply.sentences, start=1):
        start, end, kind, shown, passages = span.start, span.end, span.kind, span.shown, span.passages
        if start is None or end is None or kind is None or shown is None or passages is None:
            unread += 1
        elif kind == "source_claim" and shown == "sentence":
            if reply.released[start:end].strip():
                claims.append(Claim(ordinal, start, end, tuple(sorted(numbers.intersection(passages)))))
            else:
                citation_only += 1
    return Claims(tuple(claims), unread, citation_only)


def prepare_claim(reply: FullReply, claim: Claim) -> ClaimRequest | ClaimOutcome:
    """Build the slots or return the outcome for unavailable evidence."""

    if not claim.passages:
        return ClaimOutcome(claim.ordinal, (), (), _PASSAGE_MISSING)
    by_number = {passage.number: passage for passage in reply.passages}
    passages = tuple(by_number[number] for number in claim.passages)
    chunk_ids = tuple(passage.chunk_id for passage in passages)
    if any(not passage.attribution for passage in passages):
        return ClaimOutcome(claim.ordinal, claim.passages, chunk_ids, _ATTRIBUTION_MISSING)
    return ClaimRequest(
        claim, chunk_ids, reply.released[claim.start:claim.end],
        "\n\n".join(f"{passage.number}. {passage.attribution}\n{passage.text}" for passage in passages),
    )


def row_mapping(reading: Reading) -> dict[str, JSONValue]:
    """Render the closed content-free document for a measured answer."""

    claims: list[JSONValue] = []
    for claim in reading.claims:
        key = "verdict" if claim.result in VERDICTS else "failed"
        claims.append({
            "ordinal": claim.ordinal,
            "passages": list(claim.passages),
            "chunk_ids": list(claim.chunk_ids),
            key: claim.result,
        })
    return {
        "definition": DEFINITION_ID,
        "prompt": PROMPT_ID,
        "unread": reading.unread,
        "citation-only": reading.citation_only,
        "claims": claims,
    }


def _read_claim(value: object) -> ClaimOutcome | None:
    if not isinstance(value, Mapping):
        return None
    keys = {"ordinal", "passages", "chunk_ids"}
    result_keys = value.keys() - keys
    if len(result_keys) != 1 or not keys <= value.keys():
        return None
    key, = result_keys
    ordinal, passages, chunk_ids, result = value["ordinal"], value["passages"], value["chunk_ids"], value[key]
    if (
        not isinstance(passages, list)
        or not isinstance(chunk_ids, list) or len(chunk_ids) != len(passages)
        or any(not isinstance(chunk, str) or not chunk for chunk in chunk_ids)
        or not valid_claim(ordinal, passages, key, result)
    ):
        return None
    return ClaimOutcome(ordinal, tuple(passages), tuple(chunk_ids), result)


def read_document(value: object) -> Reading | None:
    """Read a recorded answer whose document follows this definition."""

    if not isinstance(value, Mapping) or value.keys() != {"definition", "prompt", "unread", "citation-only", "claims"}:
        return None
    if value["definition"] != DEFINITION_ID or value["prompt"] != PROMPT_ID:
        return None
    unread, citation_only, raw_claims = value["unread"], value["citation-only"], value["claims"]
    if (
        type(unread) is not int or unread < 0 or type(citation_only) is not int or citation_only < 0
        or not isinstance(raw_claims, list)
    ):
        return None
    claims: list[ClaimOutcome] = []
    for raw_claim in raw_claims:
        claim = _read_claim(raw_claim)
        if claim is None or (claims and claim.ordinal <= claims[-1].ordinal):
            return None
        claims.append(claim)
    return Reading(tuple(claims), unread, citation_only)


def _measured(rows: Iterable[Row]) -> Iterator[tuple[Row, Reading]]:
    for row in rows:
        if not row.problem and row.support is not None:
            yield row, row.support


def count(rows: Iterable[Row]) -> Counts:
    """Pool the counts across problem-free rows with a support document."""

    tallies: Counter[str] = Counter()
    unread = citation_only = no_source_claim = 0
    for _, reading in _measured(rows):
        unread += reading.unread
        citation_only += reading.citation_only
        no_source_claim += not reading.claims and not reading.unread
        tallies.update(claim.result for claim in reading.claims)
    return Counts(
        graded=tallies[SUPPORTED] + tallies[UNSUPPORTED],
        supported=tallies[SUPPORTED],
        failed=tuple(sorted((code, number) for code, number in tallies.items() if code in _GRADING_FAILURES)),
        passage_missing=tallies[_PASSAGE_MISSING],
        attribution_missing=tallies[_ATTRIBUTION_MISSING],
        unread=unread,
        citation_only=citation_only,
        no_source_claim=no_source_claim,
    )


def report_lines(rows: Iterable[Row]) -> tuple[str, ...]:
    """Render pooled counts and list unsupported claims by case and ordinal."""

    rows = tuple(rows)
    counts = count(rows)
    share = counts.share
    summary = (
        "span grounding: not yet measurable" if share is None else
        f"span grounding: {counts.supported}/{counts.graded} supported ({share:.6f})"
    )
    failed = ", ".join(f"{code} {number}" for code, number in counts.failed) or "none"
    unsupported = ", ".join(
        f"{row.case_id}#{claim.ordinal}"
        for row, reading in _measured(rows)
        for claim in reading.claims
        if claim.result == UNSUPPORTED
    ) or "none"
    return (
        summary,
        f"span grounding failed gradings: {failed}",
        f"span grounding: passage-missing {counts.passage_missing}, attribution-missing {counts.attribution_missing}, "
        f"unread {counts.unread}, citation-only {counts.citation_only}, answers with no source claim {counts.no_source_claim}",
        f"span grounding unsupported claims: {unsupported}",
    )


def row_value(row: Row) -> float | None:
    """Read the supported share of a single problem-free answer."""

    return count((row,)).share


def per_case_values(rows: Iterable[Row]) -> dict[str, tuple[float, ...]]:
    """Collect the defined supported shares across each case's repeats."""

    values: dict[str, list[float]] = {}
    for row in rows:
        value = row_value(row)
        if value is not None:
            values.setdefault(row.case_id, []).append(value)
    return {case_id: tuple(repeats) for case_id, repeats in values.items()}


def paired_line(
    candidate: Iterable[Row],
    comparand: Iterable[Row] | None,
    clusters: Mapping[str, str],
    *,
    against: str,
    requested_repeats: int,
    completed_repeats: int,
    digest_equal: bool,
) -> str:
    """Describe the paired report or give a fixed reason it could not compare."""

    if comparand is None:
        return "span grounding: not compared (comparand support read failed)"
    comparand_rows = tuple(comparand)
    if next(_measured(comparand_rows), None) is None:
        return "span grounding: not compared (comparand has no support documents)"
    paired = decision.paired_decision(
        per_case_values(candidate), per_case_values(comparand_rows), clusters, _SupportMetric(),
        against=against, requested_repeats=requested_repeats, completed_repeats=completed_repeats,
        digest_equal=digest_equal,
    )
    return decision.describe(paired)
