"""Read section attribution and treatment from the answer and gate report.

A citation tail is a run of flat parenthesized or bracketed groups separated
by single spaces and ending in a numbered marker. A footnote badge is a flat
bracketed group. Each tail counts at most once per section type, with the three
separate opinion types counted together. The ``label_counts`` and
``required_labels`` mappings use ``separate_opinion`` for their combined count.
A tail with a footnote badge counts as a footnote alone, so its parent writing's label
cannot stand in for one missing from another citation. Labels in loose prose
do not count. A label in a tail counts even when the marker is
within a quotation. A parenthetical containing another parenthesis is unread.

A case passes when its report is present, every non-body section has at least
as many labels as the report counts (summed across the three separate opinion
types), and a displayed hit of the requested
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

Treatment groups displayed hits by the case's rendered cluster. Hits without
a chunk or case cluster count as unread. All forms in a group are checked
together against the strongest generation state among the case's clusters.
Negative outranks caution. Ties favor the rendered cluster, then the lowest
cluster id. The winning cluster supplies the case's risk signal. A flagged
case requires the winning state's form and fails if the other form appears.
An unflagged case has no state row in any cluster and requires both forms
to be absent. Each shown case counts once per answer. The report gives each
kind its own passed count and bound, lists failures by eval id and rendered
cluster id, and lists unread hit counts by eval id.

Every measured case compares its committed state with the generation's
state for the cited cluster itself, using ``none`` for an absent row. This
comparison gates on production and is reported on a sample generation.
A hit reaches the cited case when its case includes the cited cluster.
The row sets ``through_another_cluster`` when any matching hit has a
different own cluster. A listed, negative cited cluster requires a negative
form with a by connector on a matching hit only when that cluster supplies
the reached case's risk signal. The treatment word and qualifier are accepted
as rendered forms without comparing them with the record's signal. A hit
whose marker is absent has no tail and contributes no risk form.
The report lists the reached eval ids and the sorted ids with that flag,
including failures, or ``none``. After cited-case reach, it lists the eval
ids whose final set seated the opinion asked about by source id, over all
measured cases, with problem cases named as unread. Seating gates nothing.
The gated count is the flagged cases shown.
A full production run is unproven below the flagged-case floor, a production
tuning run has no floor, and a sample run is unproven with no cited case
reached, including when tuning.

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
opening quotes nothing. A null report fails its section-attribution case.
In treatment, a null report on an abstained turn reads the case as unreached,
with no shown cases, and still takes the record comparison and phrase counts.
A null report on any other turn fails its case. A failed record read still
allows both phrase counts. Text facts, metrics, and report lines retain only
counts, flags, ids, state words, and codes.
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
SECTION_FORMS: Final = (
    "dissenting",
    "concurring",
    "concurring in the judgment",
    "concurring in part and dissenting in part",
    "concurring in part and concurring in the judgment",
    "concurring in the result",
    "dissenting in part",
    "concurring in part",
    "concurring in the judgment in part and dissenting in part",
    "concurring and dissenting",
    "dissenting in part and concurring in part",
    "concurring specially",
    "concurring in part, concurring in the judgment in part, and dissenting in part",
    "concurring in part and concurring in the result",
)
_SEPARATE_OPINION: Final = "separate_opinion"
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
type TreatmentCode = Literal["no-report", "shown-state-differs", "record-differs", "by-form-missing", "good-law-unquoted"]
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
    """A displayed chunk's source, section, own cluster, decision key and case membership."""

    source_id: str | None
    section_type: str
    cluster_id: int | None
    key: DecisionKey | None = None
    rendered_cluster_id: int | None = field(kw_only=True)
    cluster_ids: tuple[int, ...] = field(kw_only=True)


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
    metrics: dict[str, bool | int | list[int] | str]
    codes: tuple[TreatmentCode, ...]


@dataclass(frozen=True, slots=True)
class TreatmentCase:
    """One eval case's content-free treatment report facts."""

    case_id: str
    reached: bool
    codes: tuple[str, ...]
    good_law_count: int | None
    good_law_negated_count: int | None
    citing_seated: bool | None
    through_another_cluster: bool = False
    flagged_shown: int = 0
    flagged_passed: int = 0
    unflagged_shown: int = 0
    unflagged_passed: int = 0
    shown_unread: int = 0
    failing_cluster_ids: tuple[int, ...] = ()
    record_equal: bool | None = None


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
    if any(group == f"{FOOTNOTE_OPENING}]" or group.startswith(f"{FOOTNOTE_OPENING} ") for group in groups):
        return {"footnote"}
    labels = {
        _SEPARATE_OPINION if section in NAMED_SECTIONS else section
        for section, label in SECTION_LABELS.items() if label in groups
    }
    for form in SECTION_FORMS:
        ending = f", J., {form})"
        if f"(opinion {form})" in groups or any(
            group.startswith("(") and group.endswith(ending) and len(group) > len(ending) + 1 for group in groups
        ):
            labels.add(_SEPARATE_OPINION)
            break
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

    required: Counter[str] = Counter()
    for section, count in report.sections.items():
        if section != "majority":
            required[_SEPARATE_OPINION if section in NAMED_SECTIONS else section] += count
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
        required_labels=dict(required), section_tagged=tagged,
        tagged_by_cluster=tagged_by_cluster, tagged_by_decision=tagged_by_decision,
    )
    codes: list[SectionAttributionCode] = []
    if any(text.label_counts.get(section, 0) < count for section, count in required.items()):
        codes.append("label-missing")
    if not tagged:
        codes.append("section-untagged")
    return SectionAttribution(not codes, metrics, tuple(codes))


def case_cluster_id(chunk: DisplayedChunk) -> int | None:
    """Return the cluster that renders the displayed case."""

    return chunk.rendered_cluster_id


def _risk_cluster(rendered: int, members: set[int], states: Mapping[int, str]) -> int:
    """Choose the strongest recorded signal, breaking ties by renderer and then id."""

    return min(
        (key for key in members if key in states),
        key=lambda key: (states[key] != "negative", key != rendered, key),
        default=rendered,
    )


def treatment(
    text: TextFacts,
    report: ReportFacts | None,
    chunks: Mapping[str, DisplayedChunk],
    cited_cluster_id: int,
    state: TreatmentState,
    cluster_states: Mapping[int, str],
    *, listed: bool, abstained: bool, record_gates: bool,
) -> Treatment:
    """Check shown states, the cited case's record and by form, and phrase counts."""

    codes: list[TreatmentCode] = []
    forms: list[RiskForms] = []
    shown: dict[int, list[tuple[DisplayedChunk, RiskForms]]] = {}
    cited_sets_risk = False
    shown_unread = 0
    through_another_cluster = False
    if report is None:
        if not abstained:
            codes.append("no-report")
    else:
        for hit in report.displayed_hits:
            chunk = chunks.get(hit.chunk_id)
            if chunk is None or (cluster := case_cluster_id(chunk)) is None:
                shown_unread += 1
                continue
            form = text.risk_forms.get(hit.number, _NO_RISK_FORMS)
            shown.setdefault(cluster, []).append((chunk, form))
            if cited_cluster_id in chunk.cluster_ids:
                forms.append(form)
                through_another_cluster = through_another_cluster or chunk.cluster_id != cited_cluster_id

    flagged_shown = flagged_passed = unflagged_shown = unflagged_passed = 0
    failing_cluster_ids: list[int] = []
    for cluster, hits in shown.items():
        members = {member for chunk, _ in hits for member in chunk.cluster_ids}
        risk_cluster = _risk_cluster(cluster, members, cluster_states)
        cited_sets_risk = cited_sets_risk or risk_cluster == cited_cluster_id
        recorded = cluster_states.get(risk_cluster)
        matches = (any(form.negative for _, form in hits), any(form.caution for _, form in hits)) == (
            recorded == "negative", recorded == "caution",
        )
        if recorded is None:
            unflagged_shown += 1
            unflagged_passed += matches
        else:
            flagged_shown += 1
            flagged_passed += matches
        if not matches:
            failing_cluster_ids.append(cluster)
    if failing_cluster_ids:
        codes.append("shown-state-differs")

    generation_state = cluster_states.get(cited_cluster_id, "none")
    record_equal = generation_state == state
    if record_gates and not record_equal:
        codes.append("record-differs")

    reached = bool(forms)
    negative = any(form.negative for form in forms)
    caution = any(form.caution for form in forms)
    by_form = any(form.by_form for form in forms)
    if reached and cited_sets_risk and generation_state == "negative" and listed and not by_form:
        codes.append("by-form-missing")

    unquoted = text.good_law_count
    if unquoted:
        codes.append("good-law-unquoted")
    metrics: dict[str, bool | int | list[int] | str] = {
        "reached": reached,
        "through_another_cluster": through_another_cluster,
        "negative": negative,
        "caution": caution,
        "by_form": by_form,
        "good_law_count": unquoted,
        "good_law_negated_count": text.good_law_negated_count,
        "flagged_shown": flagged_shown,
        "flagged_passed": flagged_passed,
        "unflagged_shown": unflagged_shown,
        "unflagged_passed": unflagged_passed,
        "shown_unread": shown_unread,
        "failing_cluster_ids": failing_cluster_ids,
        "generation_state": generation_state,
        "record_equal": record_equal,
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
    cases: Iterable[TreatmentCase],
    *, bound_text: Callable[[int, bool], str], floor: int | None, sample: bool,
) -> tuple[str, ...]:
    """Summarize shown and recorded states, cited reach, opinion seating, and phrase counts."""

    counted = record_read = record_equal = phrase_counted = 0
    flagged_shown = flagged_passed = unflagged_shown = unflagged_passed = 0
    failures: dict[str, list[str]] = {}
    reached: list[str] = []
    seated: list[str] = []
    seating_unread: list[str] = []
    cases_through_another_cluster: list[str] = []
    unquoted: list[tuple[str, int]] = []
    negated: list[tuple[str, int]] = []
    unread: list[tuple[str, int]] = []
    for case in cases:
        counted += 1
        case_id = case.case_id
        flagged_shown += case.flagged_shown
        flagged_passed += case.flagged_passed
        unflagged_shown += case.unflagged_shown
        unflagged_passed += case.unflagged_passed
        if case.shown_unread:
            unread.append((case_id, case.shown_unread))
        if case.reached:
            reached.append(case_id)
        if case.citing_seated is None:
            seating_unread.append(case_id)
        elif case.citing_seated:
            seated.append(case_id)
        if case.record_equal is not None:
            record_read += 1
            record_equal += case.record_equal
        if case.through_another_cluster:
            cases_through_another_cluster.append(case_id)
        for code in case.codes:
            if code != "good-law-unquoted":
                label = case_id
                if code == "shown-state-differs":
                    label = f"{case_id}={','.join(map(str, case.failing_cluster_ids))}"
                failures.setdefault(code, []).append(label)
        if case.good_law_count is not None:
            phrase_counted += 1
            if case.good_law_count:
                unquoted.append((case_id, case.good_law_count))
        if case.good_law_negated_count:
            negated.append((case_id, case.good_law_negated_count))

    clean = phrase_counted - len(unquoted)
    phrase_ids = " ".join(f"{case_id}={count}" for case_id, count in sorted(unquoted))
    negated_ids = " ".join(f"{case_id}={count}" for case_id, count in sorted(negated))
    through_another_cluster_ids = " ".join(sorted(cases_through_another_cluster))
    unread_ids = " ".join(f"{case_id}={count}" for case_id, count in sorted(unread))
    below_floor = floor is not None and flagged_shown < floor
    floor_detail = ""
    if floor is not None:
        floor_detail = f", unproven, {flagged_shown} shown below floor {floor}" if below_floor else f", floor {floor}"
    record_detail = " (reported, never gated)" if sample else ""
    reach_detail = ", unproven, no cited case reached" if sample and not reached else ""
    seating_detail = f", unread {' '.join(sorted(seating_unread))}" if seating_unread else ""
    return (
        f"treatment flagged: {flagged_passed}/{flagged_shown} passed, "
        f"{bound_text(flagged_shown, flagged_passed == flagged_shown and not below_floor)}"
        f"{floor_detail}",
        f"treatment unflagged: {unflagged_passed}/{unflagged_shown} passed, "
        f"{bound_text(unflagged_shown, unflagged_passed == unflagged_shown)}",
        f"treatment record: {record_equal}/{record_read} equal{record_detail}",
        *(f"treatment {code}: {' '.join(sorted(ids))}" for code, ids in sorted(failures.items())),
        f"treatment shown-unread: {unread_ids or 'none'}",
        f"treatment cited cases: {len(reached)}/{counted} reached, ids {' '.join(sorted(reached)) or 'none'}{reach_detail}",
        f"treatment opinion asked about: {len(seated)}/{counted - len(seating_unread)} seated, "
        f"ids {' '.join(sorted(seated)) or 'none'}{seating_detail}",
        f"treatment through another cluster of the case: {through_another_cluster_ids or 'none'}",
        f"treatment (c): {clean}/{phrase_counted} clean, {bound_text(phrase_counted, not unquoted)}",
        f"treatment good-law-unquoted: {phrase_ids or 'none'}",
        f"treatment good-law-negated: {negated_ids or 'none'}",
    )
