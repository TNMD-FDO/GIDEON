"""Read section attribution and treatment from the answer and gate report.

A citation tail is a run of flat parenthesized or bracketed groups separated
by single spaces and ending in a numbered marker. A footnote badge is a flat
bracketed group. Each tail counts at most once per section type. Labels in
loose prose do not count. A label in a tail counts even when the marker is
within a quotation. A parenthetical containing another parenthesis is unread.

A case passes when its report is present, every non-body section has at least
as many labels as the report counts, and a displayed hit of the requested
section type belongs to a must-cite source by source id, to another document of
its recorded cluster, or to a document of another cluster that is the same
decision by the key below. A document without a key matches by source id or
cluster alone, and one without a recorded cluster by source id or key. The row
records tagging by the cluster alone and by the key alone, and the report lists
passing cases tagged each way by id. Surplus labels are recorded and do not
fail a case.

An opinion row has a decision key when its docket contains an ASCII digit
and it has at least one non-blank reporter cite. The key holds the court,
the docket digits, the set of docket numbers, and the set of non-blank
reporter cites as recorded. The docket digits are its ASCII digits in order,
with every other character dropped. A docket number is a maximal sequence of
ASCII digit runs joined by one or more ASCII hyphens and kept as written.
A bare digit run is never a docket number. Two keys are the same decision
when their courts are equal, they share a reporter cite, and either their
docket digits are equal or they share a docket number. Decided dates and
their approximate flags play no part, and a missing key matches nothing.

Treatment reads the tails of all displayed hits whose own cluster is the
cited cluster or that ``answer_gates.cited_sibling`` joins to it.
Section attribution uses its source, cluster, and decision-key rules alone.
Any matching hit makes the case reached. A reached negative or caution case
needs its state's form on any matching hit and fails if the other form
appears on any of them. A reached none case requires both forms to be absent.
A listed negative case also needs the negative form with a by connector on
any matching hit. The treatment word and qualifier are accepted as rendered
forms without comparing them with the record's signal. A hit whose marker is
absent has no tail and contributes no risk form. The row sets
``through_another_cluster`` when any matching hit has a different own cluster.
The ``treatment through another cluster of the case:`` line lists the sorted
ids of flagged cases, including failures, or ``none``.

Every valid answer must have zero unquoted occurrences of the whole words
"good law" but those directly preceded by the whole word "not" or the whole
words "no longer". The text is case-folded, and only whitespace may separate
the words, any run of it including line breaks; any other character between
them, a quotation mark included, leaves the use failing. Negated uses are
counted apart and fail nothing, so part (c)'s clean count and bound read the
failing count alone. The last treatment line, ``treatment good-law-negated:``,
lists every case with a negated use as sorted id=count pairs, failing cases
included, or ``none``. Double marks pair within a paragraph, with inner pairs
closing first. Curly marks have distinct opening and closing forms. A
straight mark opens at a word's start and closes otherwise. An unclosed
opening quotes nothing. Unreached cases with a report are read only for this
phrase. A null report fails its
section-attribution case. In treatment, a null report on an abstained turn
reads the case as unreached and reads its text only for the phrase, since an
abstention shows no risk form; a null report on any other turn fails its
case. A failed record read still allows both phrase counts. The treatment slice
is unproven with no reached cases. Text facts, metrics, and report lines
retain only counts, flags, ids, and codes.
"""

import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence, Set
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final, Literal

from gideon.host.render.worker import TREATMENT_SIGNALS

SECTION_LABELS: Final[Mapping[str, str]] = MappingProxyType({
    "syllabus": "(syllabus — not the opinion of the Court)",
    "headmatter": "(headmatter — not the opinion of the Court)",
    "majority": "",
    "plurality": "(plurality opinion)",
    "per_curiam": "(per curiam)",
    "concurrence": "(concurring opinion)",
    "dissent": "(dissenting opinion)",
    "concurrence_dissent": "(opinion concurring in part and dissenting in part)",
    "footnote": "",
    "appendix": "(appendix)",
    "order": "(order)",
    "unknown": "(section not identified)",
})
NAMED_SECTIONS: Final[Mapping[str, str]] = MappingProxyType({
    "concurrence": "concurring",
    "dissent": "dissenting",
    "concurrence_dissent": "concurring in part and dissenting in part",
})
FOOTNOTE_OPENING: Final = "[fn"

_FOOTNOTE_GROUP: Final = r"\[fn(?: [^()[\]\r\n]+)?\]"
_TAIL_GROUP = re.compile(
    rf"\[(?P<number>[1-9][0-9]*)\]|{_FOOTNOTE_GROUP}|\([^()[\]\r\n]*\)|\[[^()[\]\r\n]*\]"
)
_QUALIFIER_PHRASES: Final = ("in part", "on other grounds")
_BY_CONNECTOR: Final = "by"
_SEE_CONNECTOR: Final = "— see"
_CAUTION_OPENING: Final = "negative cite"
_CAUTION_ENDING: Final = " — check"
_NEGATIVE_FORM = re.compile(
    rf"\((?:{'|'.join(TREATMENT_SIGNALS)})(?: (?:{'|'.join(_QUALIFIER_PHRASES)}))?"
    rf"(?: (?P<connector>{_BY_CONNECTOR}|{_SEE_CONNECTOR}) \S.*)?\)"
)
_CAUTION_FORM = re.compile(rf"\({_CAUTION_OPENING}(?:: \S.*)?{_CAUTION_ENDING}\)")
_GOOD_LAW = re.compile(r"(?:\b(?P<negation>not|no\s+longer)\s+)?(?P<phrase>\bgood\s+law\b)")
_QUOTE_EVENT = re.compile(r'[“”"]|\r?\n[^\S\r\n]*\r?\n')
_QUOTE_LEADS: Final = "([{‐‑‒–—−-"
_QUOTE_TRAILS: Final = ".,;:!?)]}"
_DOCKET_NUMBER = re.compile(r"[0-9]+(?:-+[0-9]+)+")

type SectionAttributionCode = Literal["no-report", "label-missing", "section-untagged"]
type TreatmentCode = Literal["no-report", "state-differs", "by-form-missing", "good-law-unquoted"]
type TreatmentState = Literal["negative", "caution", "none"]


@dataclass(frozen=True, slots=True)
class DecisionKey:
    """The recorded facts used to match opinions of the same decision."""

    court: str
    docket_digits: str = field(repr=False)
    docket_numbers: frozenset[str] = field(repr=False)
    reporter_cites: frozenset[str] = field(repr=False)


def decision_key(
    court: str,
    docket: str | None,
    reporter_cites: Iterable[str],
) -> DecisionKey | None:
    """Build a key when the opinion has the required facts."""

    if docket is None:
        return None
    docket_digits = "".join(character for character in docket if "0" <= character <= "9")
    if not docket_digits:
        return None
    cites = frozenset(cite for cite in reporter_cites if cite.strip())
    if not cites:
        return None
    docket_numbers = frozenset(_DOCKET_NUMBER.findall(docket))
    return DecisionKey(court, docket_digits, docket_numbers, cites)


def same_decision(left: DecisionKey | None, right: DecisionKey | None) -> bool:
    """Compare two opinions by their decision keys."""

    return (
        left is not None
        and right is not None
        and left.court == right.court
        and not left.reporter_cites.isdisjoint(right.reporter_cites)
        and (
            left.docket_digits == right.docket_digits
            or not left.docket_numbers.isdisjoint(right.docket_numbers)
        )
    )


@dataclass(frozen=True, slots=True)
class RiskForms:
    """Treatment parenthetical forms seen for one hit number."""

    negative: bool = False
    caution: bool = False
    by_form: bool = False


_NO_RISK_FORMS: Final = RiskForms()


@dataclass(frozen=True, slots=True)
class TextFacts:
    """Label counts, risk forms by hit number, and both unquoted phrase counts."""

    label_counts: Mapping[str, int]
    risk_forms: Mapping[int, RiskForms]
    good_law_count: int
    good_law_negated_count: int


@dataclass(frozen=True, slots=True)
class DisplayedHit:
    """The report's hit number and chunk id for a displayed citation."""

    number: int
    chunk_id: str


@dataclass(frozen=True, slots=True)
class ReportFacts:
    """Section counts and displayed hits from a present gate report."""

    sections: Mapping[str, int]
    displayed_hits: tuple[DisplayedHit, ...]


@dataclass(frozen=True, slots=True)
class DisplayedChunk:
    """A displayed chunk's source, section, own and cited sibling clusters, and decision key."""

    source_id: str | None
    section_type: str
    cluster_id: int | None
    key: DecisionKey | None = None
    cited_sibling_cluster_id: int | None = None


@dataclass(frozen=True, slots=True)
class SectionAttribution:
    """One case's verdict, metrics, and section-attribution failure codes."""

    passed: bool
    metrics: dict[str, dict[str, int] | bool | None]
    codes: tuple[SectionAttributionCode, ...]


@dataclass(frozen=True, slots=True)
class Treatment:
    """One case's reach, verdict, metrics, and treatment failure codes."""

    reached: bool
    passed: bool
    metrics: dict[str, bool | int]
    codes: tuple[TreatmentCode, ...]


def _citation_tails(text: str) -> Iterator[tuple[int, tuple[str, ...]]]:
    groups: list[str] = []
    previous_end = 0
    for match in _TAIL_GROUP.finditer(text):
        if match.start() != previous_end + 1 or text[previous_end] != " ":
            groups.clear()
        previous_end = match.end()
        number = match["number"]
        if number is None:
            groups.append(match[0])
            continue
        yield int(number), tuple(groups)
        groups.clear()


def _tail_labels(groups: tuple[str, ...]) -> set[str]:
    labels = {section for section, label in SECTION_LABELS.items() if label in groups}
    for section, participle in NAMED_SECTIONS.items():
        ending = f", J., {participle})"
        if any(group.startswith("(") and group.endswith(ending) and len(group) > len(ending) + 1 for group in groups):
            labels.add(section)
    if any(group == f"{FOOTNOTE_OPENING}]" or group.startswith(f"{FOOTNOTE_OPENING} ") for group in groups):
        labels.add("footnote")
    return labels


def _tail_risk_forms(groups: tuple[str, ...], previous: RiskForms) -> RiskForms:
    negative, caution, by_form = previous.negative, previous.caution, previous.by_form
    for group in groups:
        if match := _NEGATIVE_FORM.fullmatch(group):
            negative = True
            by_form = by_form or match["connector"] == _BY_CONNECTOR
        elif _CAUTION_FORM.fullmatch(group):
            caution = True
    return RiskForms(negative, caution, by_form)


def _opens_straight(text: str, index: int) -> bool:
    before = text[index - 1] if index else " "
    after = text[index + 1] if index + 1 < len(text) else " "
    return (before.isspace() or before in _QUOTE_LEADS) and not after.isspace() and after not in _QUOTE_TRAILS


def _quotation_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    openings: list[tuple[str, int]] = []
    for event in _QUOTE_EVENT.finditer(text):
        mark, index = event[0], event.start()
        if mark.endswith("\n"):
            openings.clear()
        elif mark == "“":
            openings.append(("”", index + 1))
        elif mark == '"' and _opens_straight(text, index):
            openings.append(('"', index + 1))
        elif openings and openings[-1][0] == mark:
            spans.append((openings.pop()[1], index))
    return spans


def _count_good_law(text: str) -> tuple[int, int]:
    folded = text.casefold()
    matches = tuple(_GOOD_LAW.finditer(folded))
    if not matches:
        return 0, 0
    quotations = _quotation_spans(folded)
    unquoted = negated = 0
    for match in matches:
        if any(start <= match.start("phrase") and match.end("phrase") <= end for start, end in quotations):
            continue
        if match["negation"] is None:
            unquoted += 1
        else:
            negated += 1
    return unquoted, negated


def read_text(generator_text: str) -> TextFacts:
    """Read the citation tails and unquoted phrase counts after removing fixed text."""

    counts: Counter[str] = Counter()
    risks: dict[int, RiskForms] = {}
    for number, groups in _citation_tails(generator_text):
        counts.update(_tail_labels(groups))
        risks[number] = _tail_risk_forms(groups, risks.get(number, _NO_RISK_FORMS))
    unquoted, negated = _count_good_law(generator_text)
    return TextFacts(MappingProxyType(dict(sorted(counts.items()))), MappingProxyType(risks), unquoted, negated)


def section_attribution(
    text: TextFacts,
    report: ReportFacts | None,
    chunks: Mapping[str, DisplayedChunk],
    must_cite: Set[str],
    must_cite_cluster_ids: Set[int],
    must_cite_keys: Set[DecisionKey],
    section_type: str,
) -> SectionAttribution:
    """Check the displayed labels and the requested section's attribution."""

    metrics: dict[str, dict[str, int] | bool | None] = {
        "label_counts": dict(text.label_counts),
        "required_labels": None,
        "section_tagged": None,
        "tagged_by_cluster": None,
        "tagged_by_decision": None,
    }
    if report is None:
        return SectionAttribution(False, metrics, ("no-report",))

    required = {section: count for section, count in report.sections.items() if section != "majority"}
    requested_chunks = tuple(
        chunk for hit in report.displayed_hits
        if (chunk := chunks.get(hit.chunk_id)) is not None and chunk.section_type == section_type
    )
    tagged_by_source = any(chunk.source_id in must_cite for chunk in requested_chunks)
    tagged_by_cluster = not tagged_by_source and any(
        chunk.cluster_id is not None and chunk.cluster_id in must_cite_cluster_ids for chunk in requested_chunks
    )
    tagged_by_decision = not tagged_by_source and not tagged_by_cluster and any(
        same_decision(chunk.key, key) for chunk in requested_chunks for key in must_cite_keys
    )
    tagged = tagged_by_source or tagged_by_cluster or tagged_by_decision
    metrics.update(
        required_labels=required, section_tagged=tagged,
        tagged_by_cluster=tagged_by_cluster, tagged_by_decision=tagged_by_decision,
    )
    codes: list[SectionAttributionCode] = []
    if any(text.label_counts.get(section, 0) < count for section, count in required.items()):
        codes.append("label-missing")
    if not tagged:
        codes.append("section-untagged")
    return SectionAttribution(not codes, metrics, tuple(codes))


def treatment(
    text: TextFacts,
    report: ReportFacts | None,
    chunks: Mapping[str, DisplayedChunk],
    cited_cluster_id: int,
    state: TreatmentState,
    *, listed: bool, abstained: bool,
) -> Treatment:
    """Check the cited case's displayed risk forms and the answer's phrase counts."""

    codes: list[TreatmentCode] = []
    forms: list[RiskForms] = []
    through_another_cluster = False
    if report is None:
        if not abstained:
            codes.append("no-report")
    else:
        for hit in report.displayed_hits:
            chunk = chunks.get(hit.chunk_id)
            if chunk is not None and cited_cluster_id in (chunk.cluster_id, chunk.cited_sibling_cluster_id):
                forms.append(text.risk_forms.get(hit.number, _NO_RISK_FORMS))
                through_another_cluster = through_another_cluster or chunk.cluster_id != cited_cluster_id

    reached = bool(forms)
    negative = any(form.negative for form in forms)
    caution = any(form.caution for form in forms)
    by_form = any(form.by_form for form in forms)
    if reached:
        if (negative, caution) != (state == "negative", state == "caution"):
            codes.append("state-differs")
        if state == "negative" and listed and not by_form:
            codes.append("by-form-missing")

    unquoted = text.good_law_count
    if unquoted:
        codes.append("good-law-unquoted")
    metrics = {
        "reached": reached,
        "through_another_cluster": through_another_cluster,
        "negative": negative,
        "caution": caution,
        "by_form": by_form,
        "good_law_count": unquoted,
        "good_law_negated_count": text.good_law_negated_count,
    }
    return Treatment(reached, not codes, metrics, tuple(codes))


def section_attribution_lines(cases: Iterable[tuple[str, bool, Sequence[str], bool, bool]]) -> tuple[str, ...]:
    """Summarize verdicts, group failures by code, and list passes by cluster or decision key."""

    counted = passed = 0
    failures: dict[str, list[str]] = {}
    by_cluster: list[str] = []
    by_decision: list[str] = []
    for case_id, ok, codes, tagged_by_cluster, tagged_by_decision in cases:
        counted += 1
        if ok:
            passed += 1
            if tagged_by_cluster:
                by_cluster.append(case_id)
            if tagged_by_decision:
                by_decision.append(case_id)
        else:
            for code in codes:
                failures.setdefault(code, []).append(case_id)
    return (
        f"section attribution: {passed}/{counted} passed",
        *(f"section attribution {code}: {' '.join(sorted(ids))}" for code, ids in sorted(failures.items())),
        f"section attribution by another document of the cluster: {' '.join(sorted(by_cluster)) or 'none'}",
        f"section attribution by another cluster of the decision: {' '.join(sorted(by_decision)) or 'none'}",
    )


def treatment_lines(
    cases: Iterable[tuple[str, bool, bool, Sequence[str], int | None, int | None, bool]],
    *, bound_text: Callable[[int, bool], str],
) -> tuple[str, ...]:
    """Summarize reach, state verdicts, and phrase counts and list cases reached across clusters."""

    reached = state_passes = phrase_counted = 0
    failures: dict[str, list[str]] = {}
    unreached: list[str] = []
    cases_through_another_cluster: list[str] = []
    unquoted: list[tuple[str, int]] = []
    negated: list[tuple[str, int]] = []
    for case_id, case_reached, passed, codes, count, negated_count, through_another_cluster in cases:
        state_passed = passed or tuple(codes) == ("good-law-unquoted",)
        if case_reached:
            reached += 1
            state_passes += state_passed
        elif state_passed:
            unreached.append(case_id)
        if through_another_cluster:
            cases_through_another_cluster.append(case_id)
        for code in codes:
            if code != "good-law-unquoted":
                failures.setdefault(code, []).append(case_id)
        if count is not None:
            phrase_counted += 1
            if count:
                unquoted.append((case_id, count))
        if negated_count:
            negated.append((case_id, negated_count))

    state_line = (
        f"treatment (a)/(b): {state_passes}/{reached} passed, {bound_text(reached, state_passes == reached)}"
        if reached else "treatment (a)/(b): unproven, no cases reached"
    )
    clean = phrase_counted - len(unquoted)
    phrase_ids = " ".join(f"{case_id}={count}" for case_id, count in sorted(unquoted))
    negated_ids = " ".join(f"{case_id}={count}" for case_id, count in sorted(negated))
    through_another_cluster_ids = " ".join(sorted(cases_through_another_cluster))
    return (
        state_line,
        *(f"treatment {code}: {' '.join(sorted(ids))}" for code, ids in sorted(failures.items())),
        f"treatment unreached: {' '.join(sorted(unreached)) or 'none'}",
        f"treatment through another cluster of the case: {through_another_cluster_ids or 'none'}",
        f"treatment (c): {clean}/{phrase_counted} clean, {bound_text(phrase_counted, not unquoted)}",
        f"treatment good-law-unquoted: {phrase_ids or 'none'}",
        f"treatment good-law-negated: {negated_ids or 'none'}",
    )
