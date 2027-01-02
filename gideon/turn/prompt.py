"""Build the answer and repair prompts for a Legal research turn."""

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from types import MappingProxyType
from typing import Final, get_args

from gideon.turn import research
from gideon.turn.citation import RiskState
from gideon.turn.details import FigureType
from gideon.turn.history import ASSISTANT_ROLE, USER_ROLE
from gideon.turn.hold import CheckedSentence
from gideon.turn.kinds import DetailType
from gideon.turn.notice import MATTER_DOCUMENT
from gideon.turn.tier import AuthorityTier

CLOSED_BOOK: Final = (
    "You are Legal. Use the retrieved passages in this turn as your only sources. "
    "Use earlier messages to understand the conversation. Set aside what you recall from memory. "
    "If the passages cannot answer a legal question, say where the evidence falls short."
)
SOURCE_TAGS: Final = (
    "End each sentence supported by a passage with [SRC:n], where n is the number in that passage's heading. "
    "Cite with source tags alone. Leave citation strings, reporters, page numbers, and dockets out of your own prose. "
    "Copy quotations verbatim from the tagged passage. Attribute a passage to the opinion or section named "
    "in its heading."
)
SENTENCE_KINDS: Final = (
    "Write one continuous answer. A source claim states what its tagged passage supports. "
    "In a source claim, use dates, times, numbers, and amounts only as shown in the passage or its heading. "
    "A user fact repeats a detail from the user's own messages as given. "
    "Analysis is your own reasoning and names no case, citation, quotation, or figure, except a figure the user "
    "gave. Write no label or mark of a sentence's kind."
)
ANSWER_FIRST_INSTRUCTION: Final = (
    "Your readers are attorneys, investigators, paralegals, and support staff. Answer what was asked first, "
    "then support it in the order of your reasoning, apply it to their facts when they give some, and say what "
    "the passages leave open. A conclusion you draw from several passages is analysis, never tagged to one of them."
)
TREATMENT_INSTRUCTION: Final = (
    "A passage's heading may end with a treatment signal for its case, and the citation shown to the reader carries "
    "it. State how a case has been treated only by quoting, word for word, a passage whose own text states that "
    "treatment, and tag that passage. If no passage states it, leave the treatment out. Never state a case's treatment "
    "from a heading or an earlier message alone, and never assure the reader that a case still stands."
)
CANNOT_TELL_INSTRUCTION: Final = (
    "When asked whether a case still stands or can be relied on, open by saying that you cannot tell whether it does, "
    "and to check it in Westlaw or Lexis. Give only the treatment its passages state, quoted and tagged. "
    "Report a later opinion's use of the case only by quoting and tagging that opinion's passage, "
    "and never conclude that the case stands, governs, or can be relied on."
)
ARITHMETIC_REFUSAL: Final = (
    "Explain the governing rule or method, including its periods, triggers, tolling, counting rules, rates, "
    "caps, and eligibility requirements. You may explain how offense levels and criminal history categories "
    "are determined and how the sentencing table is read. Never calculate or confirm a filing deadline, "
    "calendar date, or day count from a matter's facts. Never calculate or confirm a Guidelines range, "
    "offense level, or criminal history category for a person or matter, or look up a months range for a level "
    "and category. Never calculate or confirm a release date, credit count, or time to serve. "
    "Use the user's figures with their original values and units when explaining a method. Leave calculations "
    "to a person, including sums, percentages, quantities, counts, intermediate results, and estimates. "
    "If asked to calculate or confirm a result, decline in one sentence and offer to explain the rule or method."
)
THIN_SUPPORT: Final = (
    "The available support is thin. Give a starting point, state what the passages support, "
    "and identify important gaps. Avoid implying that the search was comprehensive."
)
REPAIR_INSTRUCTION: Final = (
    "Rewrite only the numbered sentences below. "
    "When the reason for an entry asks for a source tag, write it as [SRC:n] with the number of a supplied passage. "
    "Leave citation strings, reporter names, page numbers, and dockets out of the rewrite. "
    "Return one entry per numbered sentence, using its number as the position. "
    "Use empty text if you cannot rewrite a sentence as requested."
)
_REPAIR_REASON_LINES: Final[Mapping[tuple[str, str], str]] = MappingProxyType({
    ("web_link", "address"): "Remove the web address and keep any source tag that supports the sentence.",
    ("web_link", "construct"): (
        "Remove the link and its address, keep the sentence's own words, and keep any source tag that supports the sentence."
    ),
    ("tag_resolution", "outside_final_set"): (
        "A source tag points to an unavailable passage. Include a tag for a supplied passage that supports the rewrite."
    ),
    ("tag_resolution", "malformed"): (
        "A source tag has the wrong form. Include a correctly formed tag for a supplied passage that supports the rewrite."
    ),
    # An analysis sentence held for a citation carries its detail failures into the repair too.
    **{
        (check, detail): (
            f"The sentence includes a {detail} absent from the user's messages. Keep only details the user gave, "
            "or support the rewrite with a supplied passage and include its tag."
        )
        for check in ("user_fact", "analysis_rule")
        for detail in get_args(DetailType)
    },
    ("quote_verbatim", "not_in_passage"): (
        "The quotation is absent from the passage its tag names. Quote that passage's exact words and keep its tag, "
        "or return empty text for the sentence."
    ),
    ("quote_verbatim", "in_other_passage"): (
        "The quotation comes from a different passage than its tag names. Tag the passage that contains the quotation."
    ),
    ("quote_verbatim", "bracket_too_wide"): (
        "A bracketed change replaces too much of the passage. Quote the words as written and keep the passage's tag."
    ),
    ("quote_verbatim", "unclosed"): (
        "A quotation mark has no partner. Close the quotation in the same sentence and keep the passage's tag."
    ),
    ("quote_verbatim", "tag_in_quotation"): (
        "A source tag appears inside the quotation marks. Put it after the closing mark."
    ),
    ("free_citation", "reporter_cite"): "Remove the reporter citation and keep any source tag that supports the sentence.",
    ("free_citation", "short_form"): "Remove the short-form citation and keep any source tag that supports the sentence.",
    ("free_citation", "exact_object"): "Remove the unsupported citation and keep any source tag that supports the sentence.",
    ("free_citation", "other_cite"): "Remove the law or journal citation and keep any source tag that supports the sentence.",
    ("free_citation", "bare_marker"): (
        "Drop the bracketed number or replace it with a source tag for a supplied passage that supports the sentence."
    ),
    ("free_citation", "rendered_line"): "Remove the pincite notice and keep any source tag that supports the sentence.",
    ("free_citation", "unread"): "Rewrite the sentence more briefly and keep any source tag that supports it.",
    ("nested_citation", "nested_case"): "Name the case only in the passage's quoted words and keep the passage's source tag.",
    **{
        ("details", detail): (
            f"The sentence states {'an' if detail == 'amount' else 'a'} {detail} absent from the passage "
            "its tag names and from that source's heading. State it as the passage does, without converting "
            "or computing it, and keep the tag, or return empty text for the sentence."
        )
        for detail in get_args(FigureType)
    },
})


TIER_LABELS: Final[Mapping[str, str]] = MappingProxyType({
    "scotus": "U.S. Supreme Court",
    "circuit_published": "Published home-circuit decision",
    "circuit_unpublished": "Unpublished home-circuit decision",
    "district_home": "Home district court",
    "state_home": "Home state court",
    "persuasive": "Persuasive authority",
    "authority": "Authority text",
    "matter": MATTER_DOCUMENT,
})
UPLOAD_SECTION_LABELS: Final[Mapping[str, str]] = MappingProxyType({
    "heading": "Heading",
    "body": "",
    "table": "Table",
    "caption": "Caption",
    "footnote": "Footnote",
    "unknown": "",
})
SECTION_LABELS: Final[Mapping[str, str]] = MappingProxyType({
    "syllabus": "Syllabus (separate from the opinion of the Court)",
    "headmatter": "Headmatter",
    "majority": "Majority opinion",
    "plurality": "Plurality opinion",
    "per_curiam": "Per curiam opinion",
    "concurrence": "Concurring opinion",
    "dissent": "Dissenting opinion",
    "concurrence_dissent": "Opinion concurring in part and dissenting in part",
    "footnote": "Footnote",
    "appendix": "Appendix",
    "order": "Order",
    "unknown": "Section not identified",
})
OBJECT_LABELS: Final[Mapping[str, str]] = MappingProxyType({
    "statute": "statute",
    "guideline": "sentencing guideline",
    "court_rule": "court rule",
    "bare_section": "section number",
    "bare_rule": "rule number",
    "regulation": "regulation",
    "appendix_statute": "appendix statute",
    "habeas_rule": "habeas rule",
    "scotus_rule": "Supreme Court rule",
    "docket": "docket number",
    "case_cite": "case citation",
    "state_code": "state code provision",
    "caption": "case caption",
})

_SCOPE_LINE: Final = "The GIDEON corpus snapshots searched were {lockfiles}."
_PLAN_LINES: Final[Mapping[str, str]] = MappingProxyType({
    "off": "Search plan mode was off. The question was searched as written.",
    "on": "A search plan was made. The question was searched as search queries written from it and the user's earlier messages.",
    "fallback": "The search plan failed. The question was searched as written.",
})
_OBJECT_STATUS: Final[Mapping[str, str]] = MappingProxyType({
    "unresolved": "is not in GIDEON's corpus",
    "unresolved_in_scope": "was not found in the courts searched",
})
_CITING_PASSAGE_LINE: Final = " At least one passage in the evidence cites it."
_OUT_OF_CORPUS_COURT_LINE: Final = "The court you named, {name}, is outside GIDEON's corpus."
_UNSEARCHED_OBJECT_LINE: Final = (
    "The {label} identified as object {number} in the question was not searched for by name, "
    "because the question names more references than Legal searches for by name."
)
_UNSEATED_OBJECT_LINE: Final = (
    "Passages were found for the {label} identified as object {number} in the question, but none fit in the evidence."
)
_STATED_SCOPE_LINE: Final = "The courts named in the question were {named}. {search}"
_SEARCHED_COURTS_LINE: Final = "The courts searched within that scope were {searched}."
_NO_NAMED_COURTS_LINE: Final = "No named court is in GIDEON's corpus."
_CITED_CASE_MARK: Final = " | From a case cited earlier in this conversation"
_CITED_CASE_PASSAGE_LINE: Final = (
    "Passage {number} is from a case cited earlier in this conversation, found by searching that case for this question. "
    "Use it only where the question concerns it."
)
_CITED_CASE_PASSAGES_LINE: Final = (
    "Passages {first} to {last} are from cases cited earlier in this conversation, found by searching those cases "
    "for this question. Use them only where the question concerns them."
)
_CARRIED_MARK: Final = " | Cited earlier in this conversation"
_CARRIED_PASSAGE_LINE: Final = (
    "Passage {number} was cited earlier in this conversation and is not among those selected for this question. "
    "Use it only where the question concerns it."
)
_CARRIED_PASSAGES_LINE: Final = (
    "Passages {first} to {last} were cited earlier in this conversation and are not among those selected for this question. "
    "Use them only where the question concerns them."
)


@dataclass(frozen=True, slots=True)
class EvidenceHit:
    """A numbered passage with the case's name and attribution."""

    number: int
    case_name: str | None = field(repr=False)
    court: str | None
    year: int | None
    authority_tier: AuthorityTier
    section_type: str
    text: str = field(repr=False)
    risk_state: RiskState | None = None
    risk_parenthetical: str | None = field(default=None, repr=False)
    carried: bool = False
    cited_case: bool = False


@dataclass(frozen=True, slots=True)
class ObjectReference:
    """An object identified by type and its position among the question's objects."""

    index: int
    object_type: str


@dataclass(frozen=True, slots=True)
class OutOfCorpusObject(ObjectReference):
    """An unresolved object and whether evidence cites it."""

    resolved: str
    has_citing_passage: bool


@dataclass(frozen=True, slots=True)
class OutOfCorpusCourt:
    """The id and display name of a requested court outside the corpus."""

    court_id: str
    name: str


@dataclass(frozen=True, slots=True)
class PromptProvenance:
    """The searched snapshots, filters, and reference outcomes for the prompt."""

    lockfiles: Sequence[str]
    plan_mode: str
    filter_lines: Sequence[str] = field(default=(), repr=False)
    out_of_corpus_objects: Sequence[OutOfCorpusObject] = ()
    out_of_corpus_courts: Sequence[OutOfCorpusCourt] = ()
    unsearched_objects: Sequence[ObjectReference] = ()
    unseated_objects: Sequence[ObjectReference] = ()
    carried_numbers: Sequence[int] = ()
    cited_case_numbers: Sequence[int] = ()


_EVIDENCE_LABEL: Final = "Evidence"
_HEADING: Final = "{name} | {tier} | {section}"
_COURT_YEAR: Final = " ({court_year})"
_FALLBACK_NAME: Final = "Case name unavailable"
_TREATMENT_SIGNAL: Final = " | Treatment signal: {treatment}"
_PROVENANCE_LABEL: Final = "Retrieval provenance"
_OUT_OF_CORPUS_OBJECT_LINE: Final = "The {label} identified as object {number} in the question {status}."
_QUESTION_LABEL: Final = "Question"
_REPAIR_ENTRY: Final = "{position}. {text}"


@dataclass(frozen=True, slots=True)
class Instruction:
    """Legal's model-facing texts for one version.

    Passage text and prior messages come from the turn. The gate's [SRC:n]
    grammar and the separators between parts and blocks stay in code.
    """

    id: str
    system_parts: tuple[str, ...]
    thin_support: str
    tier_labels: Mapping[str, str]
    section_labels: Mapping[str, str]
    upload_section_labels: Mapping[str, str]
    object_labels: Mapping[str, str]
    scope_line: str
    plan_lines: Mapping[str, str]
    object_status: Mapping[str, str]
    citing_passage_line: str
    out_of_corpus_court_line: str
    unsearched_object_line: str
    unseated_object_line: str
    stated_scope_line: str
    searched_courts_line: str
    no_named_courts_line: str
    cited_case_mark: str
    cited_case_passage_line: str
    cited_case_passages_line: str
    carried_mark: str
    carried_passage_line: str
    carried_passages_line: str
    evidence_label: str
    heading: str
    court_year: str
    fallback_name: str
    treatment_signal: str
    provenance_label: str
    out_of_corpus_object_line: str
    question_label: str
    repair_instruction: str
    repair_reason_lines: Mapping[tuple[str, str], str]
    repair_entry: str


LEGAL_INSTRUCTION_3: Final = Instruction(
    id="legal-instruction@3",
    system_parts=(CLOSED_BOOK, SOURCE_TAGS, SENTENCE_KINDS, TREATMENT_INSTRUCTION, ARITHMETIC_REFUSAL),
    thin_support=THIN_SUPPORT,
    tier_labels=TIER_LABELS,
    section_labels=SECTION_LABELS,
    upload_section_labels=UPLOAD_SECTION_LABELS,
    object_labels=OBJECT_LABELS,
    scope_line=_SCOPE_LINE,
    plan_lines=_PLAN_LINES,
    object_status=_OBJECT_STATUS,
    citing_passage_line=_CITING_PASSAGE_LINE,
    out_of_corpus_court_line=_OUT_OF_CORPUS_COURT_LINE,
    unsearched_object_line=_UNSEARCHED_OBJECT_LINE,
    unseated_object_line=_UNSEATED_OBJECT_LINE,
    stated_scope_line=_STATED_SCOPE_LINE,
    searched_courts_line=_SEARCHED_COURTS_LINE,
    no_named_courts_line=_NO_NAMED_COURTS_LINE,
    cited_case_mark=_CITED_CASE_MARK,
    cited_case_passage_line=_CITED_CASE_PASSAGE_LINE,
    cited_case_passages_line=_CITED_CASE_PASSAGES_LINE,
    carried_mark=_CARRIED_MARK,
    carried_passage_line=_CARRIED_PASSAGE_LINE,
    carried_passages_line=_CARRIED_PASSAGES_LINE,
    evidence_label=_EVIDENCE_LABEL,
    heading=_HEADING,
    court_year=_COURT_YEAR,
    fallback_name=_FALLBACK_NAME,
    treatment_signal=_TREATMENT_SIGNAL,
    provenance_label=_PROVENANCE_LABEL,
    out_of_corpus_object_line=_OUT_OF_CORPUS_OBJECT_LINE,
    question_label=_QUESTION_LABEL,
    repair_instruction=REPAIR_INSTRUCTION,
    repair_reason_lines=_REPAIR_REASON_LINES,
    repair_entry=_REPAIR_ENTRY,
)
_AFTER_TREATMENT: Final = LEGAL_INSTRUCTION_3.system_parts.index(TREATMENT_INSTRUCTION) + 1
LEGAL_INSTRUCTION_CANNOT_TELL_2: Final = replace(
    LEGAL_INSTRUCTION_3,
    id="legal-instruction-cannot-tell@2",
    system_parts=(
        *LEGAL_INSTRUCTION_3.system_parts[:_AFTER_TREATMENT],
        CANNOT_TELL_INSTRUCTION,
        *LEGAL_INSTRUCTION_3.system_parts[_AFTER_TREATMENT:],
    ),
)
_AFTER_SENTENCE_KINDS: Final = LEGAL_INSTRUCTION_CANNOT_TELL_2.system_parts.index(SENTENCE_KINDS) + 1
LEGAL_INSTRUCTION_ANSWER_FIRST_1: Final = replace(
    LEGAL_INSTRUCTION_CANNOT_TELL_2,
    id="legal-instruction-answer-first@1",
    system_parts=(
        *LEGAL_INSTRUCTION_CANNOT_TELL_2.system_parts[:_AFTER_SENTENCE_KINDS],
        ANSWER_FIRST_INSTRUCTION,
        *LEGAL_INSTRUCTION_CANNOT_TELL_2.system_parts[_AFTER_SENTENCE_KINDS:],
    ),
)
INSTRUCTIONS: Final[Mapping[str, Instruction]] = MappingProxyType({
    LEGAL_INSTRUCTION_3.id: LEGAL_INSTRUCTION_3,
    LEGAL_INSTRUCTION_CANNOT_TELL_2.id: LEGAL_INSTRUCTION_CANNOT_TELL_2,
    LEGAL_INSTRUCTION_ANSWER_FIRST_1.id: LEGAL_INSTRUCTION_ANSWER_FIRST_1,
})


def instruction_for(instruction_id: object) -> Instruction:
    """Resolve the turn's registered instruction."""

    if not isinstance(instruction_id, str) or instruction_id not in INSTRUCTIONS:
        raise ValueError("unsupported instruction")
    return INSTRUCTIONS[instruction_id]


def instruction_digest(version: Instruction) -> str:
    """Pin every field, including the id and the wording of each repair reason."""

    document = {item.name: getattr(version, item.name) for item in fields(version)}
    for name, value in document.items():
        if isinstance(value, Mapping):
            document[name] = {":".join(key) if isinstance(key, tuple) else key: text for key, text in value.items()}
    encoded = json.dumps(document, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()


# Changed or added text takes a new id and a new pinned digest.
INSTRUCTION_DIGESTS: Final[Mapping[str, str]] = MappingProxyType({
    "legal-instruction-answer-first@1": "fc5cd6d5f6d54210e4bf1878681bfbe0408a3f62beca6306cb70e302c67f6e73",
    "legal-instruction-cannot-tell@2": "afbe92905ee25b93c007f6cbe53060225663a14f47aa9dd520a809d7a0aac090",
    "legal-instruction@3": "f2b3730cc0de7ef4d53d861b86d9b975989cd60a34148ab89578c951ee634e74",
})


def legal_system(support_level: str, *, version: Instruction) -> str:
    """Build Legal's system instruction for a turn with usable support."""

    if support_level not in ("ok", "thin"):
        raise ValueError("unsupported support level for the Legal prompt")
    parts = version.system_parts
    if support_level == "thin":
        parts += (version.thin_support,)
    return "\n\n".join(parts)


def stated_scope_line(named_courts: Sequence[str], searched_courts: Sequence[str], *, version: Instruction) -> str:
    """Describe the named and searched courts in the prompt's retrieval provenance."""

    search = (
        version.searched_courts_line.format(searched=", ".join(searched_courts))
        if searched_courts else version.no_named_courts_line
    )
    return version.stated_scope_line.format(named=", ".join(named_courts), search=search)


def attribution_heading(hit: EvidenceHit, *, version: Instruction) -> str:
    """Build the source attribution shown for a passage."""

    tier = version.tier_labels.get(hit.authority_tier)
    if tier is None:
        raise ValueError(f"unsupported authority tier at evidence position {hit.number}")
    labels = version.upload_section_labels if hit.authority_tier == "matter" else version.section_labels
    section = labels.get(hit.section_type)
    if section is None:
        raise ValueError(f"unsupported section type at evidence position {hit.number}")
    if hit.authority_tier == "matter":
        return " | ".join(part for part in (hit.case_name, tier, section) if part)
    name = hit.case_name or version.fallback_name
    court_year = " ".join(part for part in (hit.court, str(hit.year) if hit.year is not None else None) if part)
    if court_year:
        name += version.court_year.format(court_year=court_year)
    return version.heading.format(name=name, tier=tier, section=section)


def _evidence_block(hits: Sequence[EvidenceHit], version: Instruction) -> str:
    if research.RESEARCH_CONFIG["evidence_order"] != "tier":
        raise ValueError("unsupported evidence_order")
    blocks: list[str] = []
    for position, hit in enumerate(hits, 1):
        if hit.number != position:
            raise ValueError(f"evidence number does not match position {position}")
        heading = f"[SRC:{hit.number}] {attribution_heading(hit, version=version)}"
        if hit.risk_state is not None:
            treatment = " ".join(part for part in (hit.risk_state, hit.risk_parenthetical) if part)
            heading += version.treatment_signal.format(treatment=treatment)
        if hit.cited_case:
            heading += version.cited_case_mark
        if hit.carried:
            heading += version.carried_mark
        blocks.append(f"{heading}\n{hit.text}")
    return "\n\n".join((version.evidence_label, *blocks)) if blocks else ""


def _object_label(entry: ObjectReference, kind: str, version: Instruction) -> str:
    label = version.object_labels.get(entry.object_type)
    if label is None:
        raise ValueError(f"unsupported {kind} object type at index {entry.index}")
    return label


def _provenance_block(provenance: PromptProvenance, version: Instruction) -> str:
    plan_line = version.plan_lines.get(provenance.plan_mode)
    if plan_line is None:
        raise ValueError("unsupported plan mode")
    lines = [
        version.provenance_label,
        version.scope_line.format(lockfiles=", ".join(provenance.lockfiles)),
        plan_line,
        *provenance.filter_lines,
    ]
    for entry in provenance.out_of_corpus_objects:
        label = _object_label(entry, "out-of-corpus", version)
        status = version.object_status.get(entry.resolved)
        if status is None:
            raise ValueError(f"unsupported resolved word at object index {entry.index}")
        line = version.out_of_corpus_object_line.format(label=label, number=entry.index + 1, status=status)
        if entry.has_citing_passage:
            line += version.citing_passage_line
        lines.append(line)
    lines.extend(version.out_of_corpus_court_line.format(name=court.name) for court in provenance.out_of_corpus_courts)
    for entries, kind, template in (
        (provenance.unsearched_objects, "unsearched", version.unsearched_object_line),
        (provenance.unseated_objects, "unseated", version.unseated_object_line),
    ):
        lines.extend(template.format(label=_object_label(entry, kind, version), number=entry.index + 1) for entry in entries)
    if len(provenance.cited_case_numbers) == 1:
        lines.append(version.cited_case_passage_line.format(number=provenance.cited_case_numbers[0]))
    elif provenance.cited_case_numbers:
        lines.append(version.cited_case_passages_line.format(
            first=provenance.cited_case_numbers[0], last=provenance.cited_case_numbers[-1],
        ))
    if len(provenance.carried_numbers) == 1:
        lines.append(version.carried_passage_line.format(number=provenance.carried_numbers[0]))
    elif provenance.carried_numbers:
        lines.append(version.carried_passages_line.format(
            first=provenance.carried_numbers[0], last=provenance.carried_numbers[-1],
        ))
    return "\n".join(lines)


def legal_messages(
    question: str, hits: Sequence[EvidenceHit], provenance: PromptProvenance, *, version: Instruction, support_level: str,
    prior_messages: Sequence[dict[str, str]] = (), form_request: str | None = None,
) -> list[dict[str, str]]:
    """Build the system instruction, prior messages, and the evidence and question."""

    system = legal_system(support_level, version=version)
    blocks = (
        _evidence_block(hits, version),
        _provenance_block(provenance, version),
        f"{version.question_label}\n{question}",
        form_request,
    )
    return [
        {"role": "system", "content": system},
        *prior_messages,
        {"role": "user", "content": "\n\n".join(block for block in blocks if block)},
    ]


def repair_messages(
    messages: Sequence[dict[str, str]], model_answer: str, held_sentences: Sequence[CheckedSentence], *, version: Instruction,
) -> list[dict[str, str]]:
    """Append the model's answer and the numbered repair instructions to its original messages."""

    entries = [version.repair_instruction]
    for position, held in enumerate(held_sentences, 1):
        reasons = dict.fromkeys((check, failure.reason) for check, failures in held.failures.items() for failure in failures)
        try:
            lines = [version.repair_reason_lines[reason] for reason in reasons]
        except KeyError:
            raise ValueError(f"unsupported repair reason at entry {position}") from None
        entries.append("\n".join((version.repair_entry.format(position=position, text=held.sentence.text), *lines)))
    return [
        *messages,
        {"role": ASSISTANT_ROLE, "content": model_answer},
        {"role": USER_ROLE, "content": "\n\n".join(entries)},
    ]
