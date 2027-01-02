"""Fixed text a user reads is short, has no em dash, and names no product or chat."""

import ast
import json
import re
import unittest
from collections.abc import Iterator, Mapping
from dataclasses import replace
from importlib import import_module
from pathlib import Path
from types import ModuleType
from typing import TypedDict

import yaml  # type: ignore[import-untyped]
from legal_pipe_loader import load_action, load_pipe
from test_corpus_coverage import _with_courts, coverage_fixtures
from test_host_import_boundary import REPO_ROOT
from test_render_owui import inputs
from test_turn_states import sample_failure

from gideon.api import contextwindow
from gideon.host.corpus import coverage
from gideon.host.render import owui
from gideon.parse import allowlist, docwire
from gideon.turn import attachments, citation, notice, readycount
from gideon.turn.states import State
from gideon.worker import listing, worddocs

PIPE_PATH = "compose/open-webui/functions/legal_pipe.py"
ACTION_PATH = "compose/open-webui/functions/legal_copy.py"
PIPE = load_pipe(REPO_ROOT / PIPE_PATH)
ACTION = load_action(REPO_ROOT / ACTION_PATH)
FIXTURE = Path(__file__).parent / "fixtures" / "user-text.json"
NOTICE = "gideon/turn/notice.py:"
STATES = "gideon/turn/states.py:"
# exempt: the voice's word budget, a rule and no measured figure
BUDGET = {"message": 20, "why": 30, "label": 6}
NAME = re.compile(r"\b(?:GIDEON|Legal|General)\b")


class Registry(TypedDict):
    texts: dict[str, str]
    over_budget: dict[str, int]
    dashed: list[str]
    named: list[str]
    pending: list[str]
    classified: dict[str, str]
    names_only: list[str]


def _notice_renderings() -> dict[str, tuple[str, ...]]:
    """Keep variants together. A list or phrase with its own row occupies one word."""
    texts: dict[str, tuple[str, ...]] = {}
    texts["message_too_long[window]"] = (notice.message_too_long(1),)
    for count in (1, 2):
        for branch, counts in (
            ("preparing", attachments.Counts(named=count, preparing=count)),
            ("unreadable", attachments.Counts(named=count, failed=count)),
            ("no_room", attachments.Counts(named=count, no_room=count)),
        ):
            part = notice.attachment_part(counts)
            assert part is not None
            key = f"attachment_part[{branch}]"
            texts[key] = (*texts.get(key, ()), part.text)

    failed = readycount.FailedEntry("Example", False, {"damaged": 1})
    archive = readycount.FailedEntry("Archive", True, {"damaged": 2})
    for branch, group in (
        ("empty", readycount.Group(readycount.Counts(0, 0, 0), (), {})),
        ("none_ready", readycount.Group(readycount.Counts(0, 1, 0), (), {})),
        ("ready", readycount.Group(readycount.Counts(1, 0, 0), (), {})),
        ("processing_one", readycount.Group(readycount.Counts(1, 1, 0), (), {})),
        ("processing_many", readycount.Group(readycount.Counts(1, 2, 0), (), {})),
        ("failed", readycount.Group(readycount.Counts(1, 0, 1), (failed,), {})),
        ("archive", readycount.Group(readycount.Counts(1, 0, 1), (archive,), {})),
        ("more", readycount.Group(readycount.Counts(1, 0, 2), (), {"damaged": 2})),
    ):
        part = notice.matter_documents_part(group)
        assert part is not None
        texts[f"matter_documents_part[{branch}]"] = (part.text,)

    first, second, *_ = notice._REMOVAL_PHRASES
    for branch, reasons in (("one", (first,)), ("many", (first, first)), ("mixed", (first, second))):
        text = notice._removals_part(reasons).text
        for reason in reasons:
            text = text.replace(notice._REMOVAL_PHRASES[reason], "{phrase}")
        texts[f"_removals_part[{branch}]"] = (text,)
    return texts


def _module(path: str) -> ModuleType:
    if path == PIPE_PATH:
        return PIPE
    if path == ACTION_PATH:
        return ACTION
    return import_module(path.removesuffix(".py").replace("/", "."))


def _constant(module: ModuleType, key: str) -> tuple[str, ...]:
    name, _, member = key.partition("[")
    value = vars(module).get(name)
    if name == "_UNAUTHORIZED_BODY" and isinstance(value, bytes):
        value = json.loads(value)["error"]["message"]
    elif name.endswith("_ERROR") and isinstance(value, dict):
        value = value["error"]["message"]
    elif member:
        index = member.removesuffix("]")
        if name == "ACCEPTED_TYPES":
            if index not in allowlist.ACCEPTED_TYPES:
                return ()
            value = allowlist.ACCEPTED_TYPES[index].words
        elif isinstance(value, Mapping):
            value = value.get(index)
        elif isinstance(value, tuple) and index.isdigit() and int(index) < len(value):
            value = value[int(index)]
        else:
            return ()
    if isinstance(value, tuple) and all(isinstance(form, str) for form in value):
        return value
    return (value,) if isinstance(value, str) else ()


def _risk_renderings() -> dict[str, str]:
    caution = citation.RiskSignal("caution", "pattern", "overruled", "none", None, None, None)
    negative = replace(caution, state="negative")
    return {
        f"render_risk[{branch}]": citation.render_risk(signal)
        for branch, signal in (
            ("caution", caution),
            ("caution_source", replace(caution, name="Example")),
            ("negative", negative),
            ("pattern", replace(negative, name="Example")),
            ("actor", replace(negative, name="Example", actor=True)),
            ("list", replace(negative, name="Example", source="list")),
        )
    }


def _citation_renderings() -> dict[str, str]:
    hit = citation.CitationHit(
        1, "chunk", "document", None, (), None, None, None, "footnote", None, "persuasive", "unknown",
    )
    matter = replace(hit, section_type="body", authority_tier="matter")
    return {
        **_risk_renderings(),
        "build_citation_parts[matter]": citation.build_citation_parts(matter).section,
        "_section_label[numbered]": citation._section_label(replace(hit, footnote_label="Mark")),
        "_section_label[unnumbered]": citation._section_label(hit),
        "_writing_section_label[author]": citation._writing_section_label("dissent", "Example", None),
        "_writing_section_label[opinion]": citation._writing_section_label("dissent", None, "dissenting"),
        "_writing_section_label[form]": citation._writing_section_label("concurrence", None, "concurring in part"),
    }


def _listing_renderings() -> dict[str, str]:
    archive = listing.Outcome(0, None, "ready", None, files=2, unread=1)
    failed = listing.Outcome(1, "damaged", None, None)
    hidden = listing.Outcome(2, "path", None, None)
    opening, nested, unread, unnamed = listing.build("Example\nFile\n\n", (archive, failed, hidden)).text.splitlines()
    return {
        "build[opening]": opening,
        "_line[archive]": nested,
        "_line[unread]": unread.replace(listing.WORDS["damaged"], "{words}"),
        "build[path]": unnamed,
    }


def _mark_renderings() -> dict[str, str]:
    texts = {}
    for kind, label in worddocs._MARK_LABELS.items():
        mark = docwire.Mark(kind, "Example", 0, "Author", "Date")
        line, = worddocs.mark_lines(mark, len(f"[{label} by Author, Date: Example]"), len)
        texts[f"mark_lines[{kind}]"] = line
    mark = docwire.Mark("comment", "FirstExample SecondWord", 0)
    label = worddocs._MARK_LABELS[mark.kind]
    _, continued = worddocs.mark_lines(mark, len(f"[{label} continued: SecondWord]"), len)
    texts["mark_lines[continued]"] = continued
    return texts


def _coverage_renderings() -> dict[str, str]:
    sources, court_map = coverage_fixtures()
    courts = {key: replace(court, name="Example") for key, court in court_map.courts.items()}
    fixed = replace(court_map, courts=courts)
    named, large = sources
    counted = _with_courts(large, fixed.ids_at_level("circuit"))
    return {
        "build_coverage[names]": coverage.build_coverage(named, fixed),
        "build_coverage[counts]": coverage.build_coverage(counted, fixed),
    }


def _template_texts(root: Path) -> dict[str, str]:
    texts = {}
    for chat in ("general", "legal"):
        path = f"compose/open-webui/{chat}.yaml"
        record = yaml.safe_load((root / path).read_text(encoding="utf-8"))
        for field in ("name", "description"):
            texts[f"{path}:{field}"] = record[field]

    cards = "compose/open-webui/legal-starters.yaml"
    prompts = yaml.safe_load((root / cards).read_text(encoding="utf-8"))["suggestion_prompts"]
    for index, prompt in enumerate(prompts):
        key = f"{cards}:suggestion_prompts[{index}]"
        for line, title in enumerate(prompt["title"]):
            texts[f"{key}.title[{line}]"] = title
        texts[f"{key}.content"] = prompt["content"]

    ingress = "compose/caddy/Caddyfile.tmpl"
    template = (root / ingress).read_text(encoding="utf-8")
    block = template.split("handle @caller_url_fetch {", 1)[1].split("respond `", 1)[1]
    texts[f"{ingress}:@caller_url_fetch"] = json.loads(block.split("`", 1)[0])["detail"]
    return texts


def _built_texts() -> dict[str, tuple[str, ...]]:
    texts = {NOTICE + name: forms for name, forms in _notice_renderings().items()}
    for state in State:
        message = sample_failure(state).to_body()["error"]["message"]
        assert isinstance(message, str)
        texts[f"{STATES}_ERRORS[{state.value}]"] = (message,)
    for path, rendered in (
        ("gideon/turn/citation.py", _citation_renderings()),
        ("gideon/worker/listing.py", _listing_renderings()),
        ("gideon/worker/worddocs.py", _mark_renderings()),
        ("gideon/host/corpus/coverage.py", _coverage_renderings()),
    ):
        texts.update({f"{path}:{name}": (value,) for name, value in rendered.items()})
    for levels, forms in coverage._COURT_GROUPS.items():
        key = f"gideon/host/corpus/coverage.py:_COURT_GROUPS[{','.join(levels)}]"
        texts[key] = tuple(form for form in forms if form)
    texts["gideon/parse/allowlist.py:accepted_sentence"] = (allowlist.accepted_sentence(),)
    texts["gideon/host/render/owui.py:WEBUI_NAME"] = (owui.owui_environment(inputs())["WEBUI_NAME"],)
    texts[ACTION_PATH + ":_plain_table[heading]"] = (ACTION._plain_table(ACTION._Table(())).splitlines()[0],)
    texts.update({name: (value,) for name, value in _template_texts(REPO_ROOT).items()})
    return texts


def _texts(registry: Registry) -> dict[str, tuple[str, ...]]:
    texts = _built_texts()
    for identifier in registry["texts"].keys() | set(registry["pending"]):
        if identifier in texts:
            continue
        path, key = identifier.split(":", 1)
        if path.endswith(".py") and (forms := _constant(_module(path), key)):
            texts[identifier] = forms
    return texts


def _assignments(tree: ast.Module) -> Iterator[tuple[str, ast.expr]]:
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    yield target.id, node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            yield node.target.id, node.value


def _entry_key(node: ast.expr) -> str:
    if isinstance(node, ast.Constant):
        return str(node.value)
    if isinstance(node, ast.Name):
        return node.id.lower()
    return ast.unparse(node)


def _entries(name: str, value: ast.expr) -> Iterator[tuple[str, ast.expr]]:
    """Check individual rows too, so adding a key to a registered mapping still needs an entry."""
    if isinstance(value, ast.Call) and value.args and isinstance(value.args[0], ast.Dict):
        value = value.args[0]
    if isinstance(value, ast.Tuple):
        for index, element in enumerate(value.elts):
            yield f"{name}[{index}]", element
        return
    if not isinstance(value, ast.Dict):
        yield name, value
        return
    for key, item in zip(value.keys, value.values, strict=True):
        if name == "_ERRORS" and isinstance(key, ast.Attribute) and isinstance(item, ast.Tuple):
            row = f"{name}[{key.attr.lower()}]"
            yield row, item.elts[1]
            yield row + ".detail", item.elts[2]
        elif isinstance(key, ast.Tuple):
            levels = ",".join(_entry_key(level) for level in key.elts)
            yield f"{name}[{levels}]", item
        elif key is None and isinstance(item, ast.Call) and isinstance(item.func, ast.Attribute) and (
            item.func.attr == "fromkeys" and len(item.args) == 2 and isinstance(item.args[0], ast.Tuple)
        ):
            for member in item.args[0].elts:
                yield f"{name}[{_entry_key(member)}]", item.args[1]
        elif key is not None:
            yield f"{name}[{_entry_key(key)}]", item
        else:
            yield name, item


def _has_words(node: ast.expr) -> bool:
    if isinstance(node, ast.JoinedStr):
        template = "".join(str(part.value) if isinstance(part, ast.Constant) else "{input}" for part in node.values)
        return len(template.split()) >= 2
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and len(node.value.split()) >= 2


def _unclassified(path: str, source: str, known: set[str]) -> list[str]:
    problems = []
    for name, value in _assignments(ast.parse(source, filename=path)):
        if isinstance(value, ast.Tuple) and f"{path}:{name}" in known:
            continue
        for key, expression in _entries(name, value):
            identifier = f"{path}:{key}"
            if identifier in known:
                continue
            for node in ast.walk(expression):
                if isinstance(node, ast.expr) and _has_words(node):
                    problems.append(
                        f"{identifier} (line {node.lineno}): register the text or classify it as log, model, "
                        "program, pattern or data in user-text.json."
                    )
                    break
    return problems


def _completeness(registry: Registry, root: Path) -> list[str]:
    problems = []
    if set(registry["names_only"]) != {"gideon/host/render/owui.py", "gideon/host/render/api.py"}:
        problems.append("Use names_only for the two render settings modules alone in user-text.json.")
    classified = registry["classified"]
    for identifier, reason in classified.items():
        if reason not in {"log", "model", "program", "pattern", "data"}:
            problems.append(f"{identifier}: replace {reason!r} with log, model, program, pattern or data.")
        if identifier in registry["texts"]:
            problems.append(f"{identifier}: remove the classification or the user-text row.")
    known = registry["texts"].keys() | classified.keys()
    modules = {key.split(":", 1)[0] for key in known}
    for path in sorted(modules - set(registry["names_only"])):
        if path.endswith(".py"):
            problems.extend(_unclassified(path, (root / path).read_text(encoding="utf-8"), known))
    return problems


# Landing-day exceptions. Shortening or retiring text only changes the fixture.
LANDING_OVER_BUDGET = {
    "compose/open-webui/general.yaml:description": 25,
    "compose/open-webui/legal-starters.yaml:suggestion_prompts[0].content": 24,
    "compose/open-webui/legal-starters.yaml:suggestion_prompts[1].content": 20,
    "compose/open-webui/legal-starters.yaml:suggestion_prompts[1].title[1]": 7,
    "compose/open-webui/legal-starters.yaml:suggestion_prompts[2].content": 17,
    "compose/open-webui/legal.yaml:description": 21,
    "gideon/api/contextwindow.py:NEARING_SENTENCE": 31,
    "gideon/api/process.py:ROOM_TEXT": 24,
    "gideon/api/process.py:SPLIT_TEXT": 27,
    "gideon/api/process.py:TYPE_REFUSAL_TEXTS[case-file]": 41,
    "gideon/api/process.py:TYPE_REFUSAL_TEXTS[database]": 37,
    "gideon/api/process.py:TYPE_REFUSAL_TEXTS[disk-image]": 37,
    "gideon/api/process.py:TYPE_REFUSAL_TEXTS[encrypted]": 36,
    "gideon/api/process.py:TYPE_REFUSAL_TEXTS[media]": 53,
    "gideon/api/process.py:TYPE_REFUSAL_TEXTS[program]": 40,
    "gideon/api/process.py:TYPE_REFUSAL_TEXTS[unlisted]": 38,
    "gideon/api/process.py:TYPE_REFUSAL_TEXTS[zeros]": 23,
    "gideon/guardrail/families.py:DEADLINE_REFUSAL": 82,
    "gideon/guardrail/families.py:GUIDELINES_REFUSAL": 94,
    "gideon/guardrail/families.py:SENTENCE_CREDIT_REFUSAL": 116,
    "gideon/host/announcements.py:_KEPT_TURNS": 42,
    "gideon/host/render/owui.py:WEB_SEARCH_CONFIRMATION_TEXT": 30,
    "gideon/parse/allowlist.py:accepted_sentence": 27,
    "gideon/turn/citation.py:NAMED_SECTIONS[concurrence_dissent]": 7,
    "gideon/turn/citation.py:SECTION_FORMS[10]": 7,
    "gideon/turn/citation.py:SECTION_FORMS[12]": 13,
    "gideon/turn/citation.py:SECTION_FORMS[13]": 8,
    "gideon/turn/citation.py:SECTION_FORMS[3]": 7,
    "gideon/turn/citation.py:SECTION_FORMS[4]": 8,
    "gideon/turn/citation.py:SECTION_FORMS[8]": 10,
    "gideon/turn/citation.py:SECTION_LABELS[concurrence_dissent]": 8,
    "gideon/turn/citation.py:SECTION_LABELS[headmatter]": 8,
    "gideon/turn/citation.py:SECTION_LABELS[syllabus]": 8,
    NOTICE + "MATTER_FAILURE_PHRASES[archive-nesting]": 8,
    NOTICE + "MATTER_FAILURE_PHRASES[cpu]": 7,
    NOTICE + "MATTER_FAILURE_PHRASES[deadline]": 7,
    NOTICE + "MATTER_FAILURE_PHRASES[members]": 7,
    NOTICE + "MATTER_FAILURE_PHRASES[memory]": 7,
    NOTICE + "MATTER_FAILURE_PHRASES[nesting]": 7,
    NOTICE + "MATTER_FAILURE_PHRASES[pages]": 7,
    NOTICE + "MATTER_FAILURE_PHRASES[path]": 8,
    NOTICE + "MATTER_FAILURE_PHRASES[processes]": 7,
    NOTICE + "MATTER_FAILURE_PHRASES[ratio]": 7,
    NOTICE + "MATTER_FAILURE_PHRASES[room]": 7,
    NOTICE + "MATTER_FAILURE_PHRASES[scratch]": 7,
    NOTICE + "MATTER_FAILURE_PHRASES[unlisted]": 9,
    NOTICE + "MATTER_FAILURE_PHRASES[unsupported]": 8,
    NOTICE + "MATTER_FAILURE_PHRASES[wall]": 7,
    NOTICE + "MATTER_FAILURE_PHRASES[written]": 7,
    NOTICE + "NOTHING_SURVIVES_NOTICE": 32,
    NOTICE + "REFERENCE_FORMS[2254]": 9,
    NOTICE + "REFERENCE_FORMS[2255]": 9,
    NOTICE + "UNPINCITEABLE_LINE": 9,
    NOTICE + "_FOOTER": 81,
    NOTICE + "_KIND_PHRASES[bare_rule]": 7,
    NOTICE + "_REMOVAL_PHRASES[case_only_mentioned]": 9,
    NOTICE + "_REMOVAL_PHRASES[case_without_passage]": 10,
    NOTICE + "_REMOVAL_PHRASES[citation_written_out]": 11,
    NOTICE + "_REMOVAL_PHRASES[cited_without_passage]": 10,
    NOTICE + "_REMOVAL_PHRASES[detail_not_in_question]": 9,
    NOTICE + "_REMOVAL_PHRASES[figure_not_in_passage]": 13,
    NOTICE + "_REMOVAL_PHRASES[figure_without_passage]": 12,
    NOTICE + "_REMOVAL_PHRASES[quote_not_in_passage]": 10,
    NOTICE + "_REMOVAL_PHRASES[quote_without_passage]": 10,
    NOTICE + "_REMOVAL_PHRASES[source_not_found]": 8,
    NOTICE + "_REMOVAL_PHRASES[web_address_written]": 16,
    NOTICE + "_SUGGEST_NAMED_COURT": 25,
    NOTICE + "_SUGGEST_NONE_RECOGNIZED": 30,
    NOTICE + "_SUGGEST_NOT_FOUND": 24,
    NOTICE + "_SUGGEST_NOT_FOUND_ALL": 26,
    NOTICE + "_SUGGEST_NOT_FOUND_MANY": 24,
    NOTICE + "attachment_part[no_room]": 22,
    NOTICE + "matter_documents_part[archive]": 25,
    NOTICE + "matter_documents_part[more]": 22,
    "gideon/turn/panel.py:_LINEAGE": 13,
    "gideon/turn/panel.py:_NON_HOLDING_SECTIONS[appendix]": 7,
    "gideon/turn/panel.py:_NON_HOLDING_SECTIONS[concurrence]": 7,
    "gideon/turn/panel.py:_NON_HOLDING_SECTIONS[concurrence_dissent]": 14,
    "gideon/turn/panel.py:_NON_HOLDING_SECTIONS[dissent]": 7,
    "gideon/turn/panel.py:_NON_HOLDING_SECTIONS[footnote]": 16,
    "gideon/turn/panel.py:_NON_HOLDING_SECTIONS[headmatter]": 9,
    "gideon/turn/panel.py:_NON_HOLDING_SECTIONS[order]": 7,
    "gideon/turn/panel.py:_NON_HOLDING_SECTIONS[plurality]": 8,
    "gideon/turn/panel.py:_NON_HOLDING_SECTIONS[syllabus]": 9,
    "gideon/turn/panel.py:_NON_HOLDING_SECTIONS[unknown]": 12,
    "gideon/turn/panel.py:_UNCHECKED_HOLDING[0]": 22,
    "gideon/turn/panel.py:_UNCHECKED_HOLDING[1]": 22,
    "gideon/turn/panel.py:_UNCHECKED_LINEAGE[0]": 30,
    "gideon/turn/panel.py:_UNCHECKED_LINEAGE[1]": 30,
    "gideon/worker/listing.py:WORDS[cpu]": 7,
    "gideon/worker/listing.py:WORDS[members]": 7,
    "gideon/worker/listing.py:WORDS[memory]": 7,
    "gideon/worker/listing.py:WORDS[nesting]": 8,
    "gideon/worker/listing.py:WORDS[pages]": 7,
    "gideon/worker/listing.py:WORDS[path]": 8,
    "gideon/worker/listing.py:WORDS[processes]": 7,
    "gideon/worker/listing.py:WORDS[ratio]": 7,
    "gideon/worker/listing.py:WORDS[scratch]": 7,
    "gideon/worker/listing.py:WORDS[unlisted]": 11,
    "gideon/worker/listing.py:WORDS[unsupported]": 8,
    "gideon/worker/listing.py:WORDS[wall]": 7,
    "gideon/worker/listing.py:WORDS[written]": 7,
    "gideon/worker/listing.py:_BOUND": 7,
    "gideon/worker/listing.py:_line[archive]": 10,
    "gideon/worker/listing.py:build[opening]": 15,
    "gideon/worker/listing.py:build[path]": 14,
    "gideon/worker/worddocs.py:mark_lines[moved]": 7,
}
LANDING_DASHED = frozenset({
    "gideon/guardrail/families.py:DEADLINE_REFUSAL",
    "gideon/guardrail/families.py:GUIDELINES_REFUSAL",
    "gideon/guardrail/families.py:SENTENCE_CREDIT_REFUSAL",
    "gideon/host/render/owui.py:WEB_SEARCH_CONFIRMATION_TEXT",
    "gideon/turn/citation.py:SECTION_LABELS[headmatter]",
    "gideon/turn/citation.py:SECTION_LABELS[syllabus]",
    "gideon/turn/citation.py:render_risk[caution]",
    "gideon/turn/citation.py:render_risk[caution_source]",
    "gideon/turn/citation.py:render_risk[pattern]",
    NOTICE + "UNPINCITEABLE_LINE",
    NOTICE + "_FOOTER",
    "gideon/turn/panel.py:_PATTERN_LINES[caution]",
    "gideon/turn/panel.py:_PATTERN_LINES[negative]",
})
LANDING_NAMED = frozenset({
    "compose/open-webui/general.yaml:description",
    "compose/open-webui/general.yaml:name",
    "compose/open-webui/legal.yaml:description",
    "compose/open-webui/legal.yaml:name",
    "gideon/api/contextwindow.py:LEFT_OUT_SENTENCE",
    "gideon/api/contextwindow.py:NEARING_SENTENCE",
    "gideon/api/process.py:BOUND_TEXT",
    "gideon/api/process.py:DAMAGED_TEXT",
    "gideon/api/process.py:DEADLINE_TEXT",
    "gideon/api/process.py:INTERRUPTED_TEXT",
    "gideon/api/process.py:MEMBERS_TEXT",
    "gideon/api/process.py:PAGES_TEXT",
    "gideon/api/process.py:ROOM_TEXT",
    "gideon/api/process.py:TOO_LARGE_TEXT",
    "gideon/api/process.py:TYPE_REFUSAL_TEXTS[case-file]",
    "gideon/api/process.py:TYPE_REFUSAL_TEXTS[database]",
    "gideon/api/process.py:TYPE_REFUSAL_TEXTS[disk-image]",
    "gideon/api/process.py:TYPE_REFUSAL_TEXTS[encrypted]",
    "gideon/api/process.py:TYPE_REFUSAL_TEXTS[media]",
    "gideon/api/process.py:TYPE_REFUSAL_TEXTS[program]",
    "gideon/api/process.py:TYPE_REFUSAL_TEXTS[unlisted]",
    "gideon/api/process.py:UNAVAILABLE_TEXT",
    "gideon/api/process.py:UNDECODABLE_TEXT",
    "gideon/api/process.py:UNPARSEABLE_TEXT",
    "gideon/api/stamp.py:CITATION_STAMP",
    "gideon/guardrail/families.py:DEADLINE_REFUSAL",
    "gideon/guardrail/families.py:GUIDELINES_REFUSAL",
    "gideon/guardrail/families.py:SENTENCE_CREDIT_REFUSAL",
    "gideon/host/announcements.py:_KEPT_TURNS",
    "gideon/host/render/owui.py:WEBUI_NAME",
    "gideon/parse/allowlist.py:accepted_sentence",
    NOTICE + "ASSERTED_NOT_HELD",
    NOTICE + "ASSERTED_NO_COORDINATE",
    NOTICE + "ASSERTED_SEVERAL_HELD",
    NOTICE + "NOTHING_SURVIVES_NOTICE",
    NOTICE + "REMOVAL_NOTICE",
    NOTICE + "_CUT_SHORT",
    NOTICE + "_EMPTY_RESULT_OPENING",
    NOTICE + "_FOOTER",
    NOTICE + "_KEPT_SENTENCE",
    NOTICE + "_NONE_RECOGNIZED",
    NOTICE + "_NOT_FOUND",
    NOTICE + "_OPENING",
    NOTICE + "_OUT_OF_CORPUS_COURT",
    NOTICE + "_OUT_OF_CORPUS_COURTS",
    NOTICE + "_PAST_CAP_MANY_SEARCHED",
    NOTICE + "_PAST_CAP_ONE_SEARCHED",
    NOTICE + "_REMOVAL_PHRASES[leaned_on_removed]",
    NOTICE + "_REMOVAL_PHRASES[source_not_found]",
    NOTICE + "_SCOPE_CLOSING",
    NOTICE + "_SCOPE_HOLDINGS",
    NOTICE + "_SCOPE_REASON_MANY",
    NOTICE + "_SCOPE_REASON_ONE",
    NOTICE + "_STATUTES_OPENING",
    NOTICE + "_SUGGEST_NAMED_COURT",
    NOTICE + "_SUGGEST_NONE_RECOGNIZED",
    NOTICE + "_SUGGEST_NOT_FOUND",
    NOTICE + "_SUGGEST_NOT_FOUND_ALL",
    NOTICE + "_SUGGEST_NOT_FOUND_MANY",
    NOTICE + "_SUGGEST_PAST_CAP",
    NOTICE + "_THIN_SUPPORT",
    NOTICE + "_UNSEATED",
    NOTICE + "_removals_part[many]",
    NOTICE + "_removals_part[mixed]",
    NOTICE + "_removals_part[one]",
    NOTICE + "attachment_part[no_room]",
    "gideon/turn/panel.py:_FLAGGED[0]",
    "gideon/turn/panel.py:_FLAGGED[1]",
    "gideon/turn/panel.py:_LINEAGE",
    "gideon/turn/panel.py:_UNCHECKED[0]",
    "gideon/turn/panel.py:_UNCHECKED[1]",
    "gideon/turn/panel.py:_UNCHECKED_HOLDING[0]",
    "gideon/turn/panel.py:_UNCHECKED_HOLDING[1]",
    "gideon/turn/panel.py:_UNCHECKED_LINEAGE[0]",
    "gideon/turn/panel.py:_UNCHECKED_LINEAGE[1]",
    "gideon/turn/panel.py:_UNCITED_FLAGGED",
    "gideon/turn/panel.py:_UNCITED_UNCHECKED",
    "gideon/turn/statusline.py:_REWRITE_SENTENCE",
    "gideon/turn/statusline.py:_REWRITE_SENTENCES",
    "gideon/worker/listing.py:WORDS[too-large]",
    "gideon/worker/listing.py:WORDS[unlisted]",
    "gideon/worker/listing.py:WORDS[unparseable]",
    "gideon/worker/listing.py:WORDS[unsupported]",
    "gideon/worker/listing.py:build[opening]",
})


def _findings(registry: Registry, texts: dict[str, tuple[str, ...]]) -> list[str]:
    problems = []
    kinds = registry["texts"]
    counts = registry["over_budget"]
    dashed = set(registry["dashed"])
    named = set(registry["named"])
    pending = set(registry["pending"])
    listed = counts.keys() | dashed | named

    for identifier in sorted(pending - listed):
        problems.append(f"{identifier}: remove the pending mark from user-text.json, it has no listed rule.")
    for identifier in sorted(listed - kinds.keys() - pending):
        problems.append(f"{identifier}: stale exception, remove the entry from user-text.json.")
    for identifier in sorted(texts.keys() - kinds.keys() - pending):
        problems.append(f"{identifier}: register the text and its kind in user-text.json.")
    for identifier in sorted(kinds.keys() - texts.keys() - pending):
        problems.append(f"{identifier}: missing text, correct the id or remove the entry from user-text.json.")

    for identifier in sorted((kinds.keys() | pending) & texts.keys()):
        kind = kinds.get(identifier, "message")
        if kind not in BUDGET:
            problems.append(f"{identifier}: use message, why or label in user-text.json.")
            continue
        forms = texts[identifier]
        words = max(len(form.split()) for form in forms)
        limit = BUDGET[kind]
        if words > counts.get(identifier, limit):
            problems.append(f"{identifier}: {words} words, shorten it to {counts.get(identifier, limit)} or fewer.")
        elif identifier in counts and words <= limit:
            problems.append(f"{identifier}: within {limit} words, remove the entry from over_budget.")
        for rule, exceptions, found, fix in (
            ("dashed", dashed, any("—" in form for form in forms), "remove the em dash"),
            ("named", named, any(NAME.search(form) for form in forms), "remove the product or chat name"),
        ):
            if found and identifier not in exceptions:
                problems.append(f"{identifier}: {fix}.")
            elif not found and identifier in exceptions:
                problems.append(f"{identifier}: remove the entry from {rule}, the text now passes.")
    return problems


def _growth(registry: Registry) -> list[str]:
    problems = []
    for identifier, count in registry["over_budget"].items():
        original = LANDING_OVER_BUDGET.get(identifier)
        if original is None:
            problems.append(f"{identifier}: shorten the text and remove the new over_budget entry.")
        elif count > original:
            problems.append(f"{identifier}: shorten the text and restore the landing count of {original}.")
    for rule, entries, frozen in (
        ("dashed", registry["dashed"], LANDING_DASHED),
        ("named", registry["named"], LANDING_NAMED),
    ):
        for identifier in sorted(set(entries) - frozen):
            problems.append(f"{identifier}: reword the text and remove the new {rule} entry.")
    return problems


class UserText(unittest.TestCase):
    """The voice holds every text a user sees, each turn failure's message included."""

    def setUp(self) -> None:
        self.registry: Registry = json.loads(FIXTURE.read_text(encoding="utf-8"))

    def test_pipe_copies_the_failed_turn_and_sign_in_sentences(self) -> None:
        self.assertEqual(PIPE._FAILED_TURN, notice.FAILED_TURN)
        self.assertEqual(PIPE._USER_ERROR, notice.SIGN_IN)

    def test_pipe_copies_the_window_refusal(self) -> None:
        self.assertEqual(PIPE._SIZE_ERROR, contextwindow.REFUSAL_TEXT)

    def test_registered_texts_follow_the_voice(self) -> None:
        problems = _findings(self.registry, _texts(self.registry))
        self.assertFalse(problems, "\n".join(problems))

    def test_lists_only_shrink_from_landing_day(self) -> None:
        problems = _growth(self.registry)
        self.assertFalse(problems, "\n".join(problems))

    def test_module_assignments_are_accounted_for(self) -> None:
        problems = _completeness(self.registry, REPO_ROOT)
        self.assertFalse(problems, "\n".join(problems))


class PlantedText(unittest.TestCase):
    """Each rule's failure points the writer to the offending row and its fix."""

    def setUp(self) -> None:
        self.key = "example.py:PLANTED"
        self.registry: Registry = {
            "texts": {self.key: "message"}, "over_budget": {}, "dashed": [], "named": [],
            "pending": [], "classified": {}, "names_only": [],
        }

    def assert_problem(self, problems: list[str], fix: str) -> None:
        self.assertTrue(any(self.key in line and fix in line for line in problems), problems)

    def check(self, *forms: str) -> list[str]:
        return _findings(self.registry, {self.key: forms})

    def test_each_budget_at_the_limit_and_one_word_past(self) -> None:
        for kind, limit in BUDGET.items():
            with self.subTest(kind=kind):
                self.registry["texts"][self.key] = kind
                fitting = "Example " * (limit - 1) + "{placeholder}"
                self.assertEqual(self.check(fitting), [])
                self.assert_problem(self.check("Short", fitting + " excess"), "shorten")

    def test_dash(self) -> None:
        self.assert_problem(self.check("Fictitious — example"), "remove the em dash")

    def test_names_are_whole_and_case_sensitive(self) -> None:
        self.assertEqual(self.check("Legally general gideon"), [])
        for name in ("Legal", "General", "GIDEON"):
            with self.subTest(name=name):
                self.assert_problem(self.check(f"{name}'s example"), "remove the product")

    def test_listed_count_is_a_ceiling(self) -> None:
        count = BUDGET["label"] + 1
        self.registry["texts"][self.key] = "label"
        self.registry["over_budget"][self.key] = count
        self.assertEqual(self.check("Example " * count), [])
        self.assert_problem(self.check("Example " * (count + 1)), "shorten")

    def test_each_passed_rule_loses_its_exception(self) -> None:
        self.registry["over_budget"][self.key] = BUDGET["message"] + 1
        self.registry["dashed"].append(self.key)
        self.registry["named"].append(self.key)
        problems = self.check("Fictitious example.")
        for rule in ("over_budget", "dashed", "named"):
            self.assert_problem(problems, f"remove the entry from {rule}")

    def test_stale_listed_id(self) -> None:
        self.registry["texts"].clear()
        self.registry["named"].append(self.key)
        self.assert_problem(_findings(self.registry, {}), "stale exception")

    def test_frozen_lists_reject_growth_and_higher_counts(self) -> None:
        self.registry["over_budget"][self.key] = BUDGET["message"] + 1
        self.registry["dashed"].append(self.key)
        self.registry["named"].append(self.key)
        problems = _growth(self.registry)
        for rule in ("over_budget", "dashed", "named"):
            self.assert_problem(problems, f"remove the new {rule}")
        self.key, count = next(iter(LANDING_OVER_BUDGET.items()))
        self.registry["over_budget"][self.key] = count + 1
        self.assert_problem(_growth(self.registry), "restore the landing count")

    def test_pending_text_owes_the_rule_as_soon_as_it_appears(self) -> None:
        self.registry["pending"].append(self.key)
        self.registry["named"].append(self.key)
        self.assertEqual(_findings(self.registry, {}), [])
        self.assertEqual(self.check("Legal example"), [])
        self.assert_problem(self.check("Fictitious example"), "remove the entry from named")
        self.assert_problem(self.check("Legal — example"), "remove the em dash")

    def test_pending_id_without_a_rule(self) -> None:
        self.registry["pending"].append(self.key)
        self.assert_problem(_findings(self.registry, {}), "remove the pending")

    def test_mapping_member_needs_its_own_entry(self) -> None:
        source = 'PLANTED = {"first": "Fictitious text.", "second": "Another example."}'
        self.key += "[second]"
        self.assert_problem(_unclassified("example.py", source, {"example.py:PLANTED[first]"}), "register")

    def test_new_assignment_needs_a_row_or_a_reason(self) -> None:
        source = 'PLANTED: str = "Fictitious example."\n'
        self.assert_problem(_unclassified("example.py", source, set()), "register")
        self.assertEqual(_unclassified("example.py", source, {self.key}), [])
        self.assertEqual(_unclassified("example.py", 'def build():\n    local = "Fictitious example."', set()), [])
