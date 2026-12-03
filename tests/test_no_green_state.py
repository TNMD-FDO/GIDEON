"""Check that fixed and rendered Legal text carries no green state."""

import ast
import re
import unittest
from collections.abc import Mapping
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

import test_turn_citation
import test_turn_prompt
from test_corpus_coverage import coverage_fixtures
from test_host_import_boundary import REPO_ROOT
from test_render_owui import inputs
from test_turn_answer import event_data
from test_turn_chip import recorded_names
from test_turn_history import fixture_findings
from test_turn_hold import citation_inputs
from test_turn_legs import FIXTURES, turn_fixture
from test_turn_notice import assert_no_green_state
from test_turn_panel import panel_inputs

from gideon import guardrail
from gideon.guardrail.families import FAMILIES
from gideon.host.corpus.coverage import build_coverage
from gideon.host.render.owui import legal_preset_record
from gideon.turn import chip, citation, notice, panel, prompt, statusline
from gideon.turn.answer import AnswerMechanics, stream_state
from gideon.turn.history import prior_turn_messages
from gideon.turn.scope import SearchedCorpus, read_court_file
from gideon.turn.states import State, TurnFailure

COVERAGE_SOURCE = Path("gideon/host/corpus/coverage.py")
ROOTS = [Path("gideon/turn"), Path("compose/open-webui/functions"), COVERAGE_SOURCE]
PLAN_SOURCE = Path("gideon/turn/plan.py")
PLAN_EXCLUSION_VERSION = "query-plan@2"
PLAN_EXCLUSIONS = ("PLAN_SYSTEM", "_CURRENT_MESSAGE_LABEL")
PLAN_REWORD = 'Ticket 76 rewords "current message" as "latest message" in query-plan@3.'
# Words read from the record's case captions and matched against a party, never written into a turn.
VOCABULARY_SOURCE = Path("gideon/turn/partynames.py")
VOCABULARY_EXCLUSIONS = frozenset({"GIVEN_NAMES", "ORGANIZATION_FIRST"})


def _excluded_vocabulary_constants(case: unittest.TestCase, tree: ast.Module) -> set[ast.expr]:
    excluded: set[ast.expr] = set()
    found = set()
    for statement in tree.body:
        if isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name) and statement.value:
            name, value = statement.target.id, statement.value
        else:
            continue
        if name in VOCABULARY_EXCLUSIONS:
            found.add(name)
            excluded.update(node for node in ast.walk(value) if isinstance(node, ast.Constant))
    case.assertEqual(found, VOCABULARY_EXCLUSIONS, "a vocabulary exclusion names no list in the module")
    return excluded


def _excluded_plan_constants(case: unittest.TestCase, tree: ast.Module) -> set[ast.Constant]:
    constants: dict[str, ast.Constant] = {}
    target: ast.expr
    for statement in tree.body:
        if isinstance(statement, ast.AnnAssign):
            target = statement.target
        elif isinstance(statement, ast.Assign) and len(statement.targets) == 1:
            target, = statement.targets
        else:
            continue
        value = statement.value
        if isinstance(target, ast.Name) and isinstance(value, ast.Constant) and isinstance(value.value, str):
            constants[target.id] = value

    version = constants.get("PLAN_VERSION")
    case.assertEqual(
        version.value if version is not None else None,
        PLAN_EXCLUSION_VERSION,
        f"{PLAN_REWORD} Delete {', '.join(PLAN_EXCLUSIONS)} from PLAN_EXCLUSIONS.",
    )
    excluded = set()
    for name in PLAN_EXCLUSIONS:
        fix = f"{PLAN_REWORD} Delete {name} from PLAN_EXCLUSIONS."
        constant = constants.get(name)
        if constant is None or not isinstance(constant.value, str):
            case.fail(fix)
        with case.assertRaises(AssertionError, msg=fix):
            assert_no_green_state(case, constant.value)
        excluded.add(constant)
    return excluded


def _assert_fixed_text(case: unittest.TestCase, root: Path) -> None:
    for source_root in ROOTS:
        source = root / source_root
        paths = [source] if source.is_file() else sorted(source.rglob("*.py"))
        for path in paths:
            relative = path.relative_to(root)
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(relative))
            nodes = list(ast.walk(tree))
            skipped = set()
            for node in nodes:
                if (
                    isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.body
                    and isinstance(first := node.body[0], ast.Expr)
                    and ast.get_docstring(node, clean=False) is not None
                ):
                    skipped.add(first.value)
            if relative == PLAN_SOURCE and PLAN_EXCLUSIONS:
                skipped.update(_excluded_plan_constants(case, tree))
            if relative == VOCABULARY_SOURCE:
                skipped.update(_excluded_vocabulary_constants(case, tree))
            for node in nodes:
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and node not in skipped:
                    try:
                        assert_no_green_state(case, node.value)
                    except AssertionError as error:
                        raise AssertionError(f"{relative}:{node.lineno}: {error}") from error


class FixedTurnText(unittest.TestCase):
    def test_all_fixed_turn_text(self) -> None:
        _assert_fixed_text(self, REPO_ROOT)

    def test_new_modules_are_scanned_for_each_forbidden_form(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            relative = ROOTS[0] / "fictitious" / "new_module.py"
            path = root / relative
            path.parent.mkdir(parents=True)
            source = (
                '"""This fictitious docstring says good law."""\n'
                'class Fictitious:\n'
                '    """This fictitious class docstring says valid."""\n'
                '    async def method(self):\n'
                '        """This fictitious method docstring says still good."""\n'
            )
            path.write_text(source, encoding="utf-8")
            _assert_fixed_text(self, root)
            constant_line = source.count("\n") + 1
            for forbidden in ("✓", "✔", "☑", "✅", "GREEN", "Good Law", "valid", "current", "Still good"):
                with self.subTest(forbidden=forbidden):
                    path.write_text(f"{source}        TEXT = {f'Fictitious notice with {forbidden}.'!r}\n", encoding="utf-8")
                    with self.assertRaisesRegex(AssertionError, re.escape(f"{relative}:{constant_line}:")):
                        _assert_fixed_text(self, root)

    def test_a_file_root_is_scanned(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / COVERAGE_SOURCE
            path.parent.mkdir(parents=True)
            path.write_text("TEXT = 'Fictitious coverage with good law.'\n", encoding="utf-8")
            with self.assertRaisesRegex(AssertionError, re.escape(f"{COVERAGE_SOURCE}:1:")):
                _assert_fixed_text(self, root)

    def test_plan_exclusions_expire_with_the_version_or_the_words(self) -> None:
        wording = "Fictitious current message"
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / PLAN_SOURCE
            path.parent.mkdir(parents=True)
            source = "".join(f"{name} = {wording!r}\n" for name in PLAN_EXCLUSIONS)
            version = f"PLAN_VERSION = {PLAN_EXCLUSION_VERSION!r}\n"
            path.write_text(version + source, encoding="utf-8")
            _assert_fixed_text(self, root)

            path.write_text(f"PLAN_VERSION = 'fictitious new version'\n{source}", encoding="utf-8")
            with self.assertRaisesRegex(AssertionError, re.escape(
                f"{PLAN_REWORD} Delete {', '.join(PLAN_EXCLUSIONS)} from PLAN_EXCLUSIONS."
            )):
                _assert_fixed_text(self, root)

            for name in PLAN_EXCLUSIONS:
                with self.subTest(name=name):
                    rewritten = source.replace(f"{name} = {wording!r}", f"{name} = 'Fictitious latest message'")
                    path.write_text(version + rewritten, encoding="utf-8")
                    with self.assertRaisesRegex(AssertionError, re.escape(
                        f"{PLAN_REWORD} Delete {name} from PLAN_EXCLUSIONS."
                    )):
                        _assert_fixed_text(self, root)

            path.write_text(version + source + f"UNRELATED = {wording!r}\n", encoding="utf-8")
            unrelated_line = (version + source).count("\n") + 1
            with self.assertRaisesRegex(AssertionError, re.escape(f"{PLAN_SOURCE}:{unrelated_line}:")):
                _assert_fixed_text(self, root)


class RenderedTurnText(unittest.TestCase):
    def test_legal_record_texts(self) -> None:
        legal = legal_preset_record(inputs())
        meta = legal["meta"]
        assert isinstance(meta, Mapping)
        for text in (legal["name"], meta["description"]):
            assert isinstance(text, str)
            assert_no_green_state(self, text)

    def test_legal_coverage_texts(self) -> None:
        sources, court_map = coverage_fixtures()
        for source in sources:
            with self.subTest(label=source.label):
                text = build_coverage(source, court_map)
                assert_no_green_state(self, text)
                self.assertNotIn(source.label, text)
                self.assertNotIn("tranche", text.casefold())

    def test_each_recorded_citation(self) -> None:
        fixture = test_turn_citation.RenderedCitation()
        fixture.setUp()
        for form, example in fixture.fixture["examples"].items():
            with self.subTest(form=form):
                text = citation.render_citation(
                    fixture.hit(form), short=example.get("short", False), pincite=fixture.mention(form),
                )
                assert_no_green_state(self, text)

    def test_each_recorded_source_name(self) -> None:
        for form, hit, _ in recorded_names():
            with self.subTest(form=form):
                assert_no_green_state(self, chip.render_name(hit))

    def test_rendered_citations_with_flagged_hits(self) -> None:
        fixture = test_turn_citation.RenderedCitation()
        fixture.setUp()
        forms = ("negative list without a qualifier", "caution pattern", "short flagged case")
        hits = tuple(fixture.hit(form) for form in forms)
        reader = citation.TagReader(hits)
        text = "Fictitious authorities include " + " ".join(f"[SRC:{hit.number}]" for hit in hits) + "."
        rendered = citation.CitationRenderer().render(reader.feed(text) + reader.finish()).inline()
        for form in forms:
            self.assertIn(fixture.fixture["examples"][form]["expected"], rendered)
        assert_no_green_state(self, rendered)

    def test_each_rendered_treatment_panel(self) -> None:
        fixture = turn_fixture("treatment-panel.json")
        opinions = {
            doc_id: panel.CitingOpinion(doc_id, **opinion) for doc_id, opinion in fixture["opinions"].items()
        }
        for form, case in fixture["cases"].items():
            with self.subTest(form=form):
                rendered = panel.build_panel(panel_inputs(case, opinions), fixture["case_law_date"])
                assert_no_green_state(self, "\n\n".join((rendered.heading, *rendered.paragraphs)))

    def test_closing_and_notice_forms_over_the_pinned_corpus(self) -> None:
        path = FIXTURES / "courts.json"
        court_file = read_court_file(path)
        labels = tuple(turn_fixture(path.name)["lockfiles"])
        corpus = court_file.searched_corpus(labels, None)
        choices: tuple[Literal["scope", "every_instance"] | None, ...] = (None, "scope", "every_instance")
        for checked in (False, True):
            for support in ("ok", "thin"):
                for choice in choices:
                    with self.subTest(checked=checked, support=support, choice=choice):
                        text = notice.closing_block(
                            corpus, labels, checked_text=checked, support_level=support, closing_sentence=choice,
                        )
                        assert_no_green_state(self, text)

        outside = ("Western Court of Example", "Eastern Court of Example")
        for render in (notice.abstention_notice, notice.empty_result):
            for searched in (corpus, SearchedCorpus((), corpus.case_law_date)):
                for named_courts in ((), outside):
                    with self.subTest(render=render.__name__, searched=bool(searched.court_names), named_courts=named_courts):
                        assert_no_green_state(self, render(searched, named_courts))

    def test_each_recorded_status_line(self) -> None:
        fixture = turn_fixture("status-line.json")
        for form, entry in fixture["retrieve"].items():
            with self.subTest(stage="retrieve", form=form):
                assert_no_green_state(self, statusline.retrieve(**(fixture["retrieve_defaults"] | entry["facts"])))
        for render in (statusline.generate, statusline.repair):
            for form, entry in fixture[render.__name__].items():
                with self.subTest(stage=render.__name__, form=form):
                    assert_no_green_state(self, render(entry["count"]))

    def test_legal_prompt_messages(self) -> None:
        fixture = test_turn_prompt.LegalPrompt()
        fixture.setUp()
        earlier = prior_turn_messages(fixture.history, {1: fixture_findings(fixture.history[1].text)})
        for support_level in ("ok", "thin"):
            messages = prompt.legal_messages(
                fixture.question, fixture.hits, fixture.provenance, support_level=support_level, prior_messages=earlier,
            )
            for index, message in enumerate(messages):
                with self.subTest(support_level=support_level, index=index, role=message["role"]):
                    assert_no_green_state(self, message["content"])

    def test_each_state_message(self) -> None:
        for state in State:
            with self.subTest(state=state):
                message = TurnFailure(state).to_body()["error"]["message"]
                assert isinstance(message, str)
                assert_no_green_state(self, message)

    def test_each_guardrail_refusal_in_a_tripped_answer(self) -> None:
        for family in FAMILIES:
            with self.subTest(family=family.name):
                state = stream_state("What happened in the fictitious harbor?", guardrail.EVAL_SOURCE)
                state.trip = guardrail.Trip(family.name, "fictitious-pattern")
                step = AnswerMechanics(state, (), **citation_inputs()).fail_closed()
                refusal, = step.events
                text = event_data(refusal, "text")["text"]
                assert step.refusal is not None
                final = step.answer_event({}, parts=(notice.ClosingPart("refusal", step.refusal),))
                assert final is not None
                answer = event_data(final, "answer")
                (part,) = answer["parts"]
                self.assertEqual(answer["text"], "")
                self.assertEqual(part, {"kind": "refusal", "text": family.refusal})
                self.assertEqual(text, family.refusal)
                assert_no_green_state(self, text)
                assert_no_green_state(self, part["text"])
