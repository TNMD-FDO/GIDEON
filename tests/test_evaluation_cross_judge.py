"""Exercise the cross-judge reading over fictitious, hand-scored answers."""

import json
from collections.abc import Sequence
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime
from unittest import TestCase
from uuid import UUID

from test_evaluation_record import READER_PSQL, RENDERED, FakeHost, read_psql_set
from test_judge import PREMISE_CORRECTION_PROMPT

from gideon.evaluation import (
    cross_judge,
    judge,
    kept_answers,
    record,
    research_qa_slice,
    self_agreement,
    slices,
    span_grounding,
)
from gideon.host import report
from gideon.host.render.ci import CI_STACK
from gideon.host.report import Problem

PROMPT = judge.PROMPT_REGISTRY["synthesis@2"].id
QUESTION = "Fictitious question about the moon court."
REFERENCE = "Fictitious reference from the moon court."
ANSWER = "Fictitious answer about lunar jurisdiction."
CAPTION = "Fictitious caption for a lunar opinion."
PASSAGE = "Fictitious passage about lunar jurisdiction."
REASON = "Fictitious reason about the moon court."
DETAIL = "Fictitious grading failure detail."
RUN = str(UUID(int=200))
SOURCE_START = datetime(2099, 1, 2, 17, tzinfo=UTC)


def _words() -> tuple[str, ...]:
    properties = PREMISE_CORRECTION_PROMPT.schema["properties"]
    assert isinstance(properties, dict)
    return tuple(properties["premise"]["enum"])


def _premise_grading(word: str | None) -> judge.Grading:
    prompt = PREMISE_CORRECTION_PROMPT.id
    if word is None:
        return judge.Grading(prompt, failure=judge.Failure("request-failed", DETAIL))
    return judge.Grading(prompt, verdict=judge.Verdict({"premise": word, "reason": REASON}))


def _premise_answer(case: int, repeat: int, word: str | None) -> kept_answers.KeptAnswer:
    return replace(
        _answer(case, repeat, None), case_id=f"{cross_judge.PREMISE_SLICES[0]}-{case:03d}",
        judge=judge.render_judge(_premise_grading(word)),
    )


def _grading(score: int | None) -> judge.Grading:
    if score is None:
        return judge.Grading(PROMPT, failure=judge.Failure("request-failed", DETAIL))
    return judge.Grading(PROMPT, verdict=judge.Verdict({"score": score, "reason": REASON, "failure_modes": []}))


def _answer(case: int, repeat: int, score: int | None) -> kept_answers.KeptAnswer:
    return kept_answers.KeptAnswer(
        case_id=f"research-qa-{case:03d}", repeat=repeat, message_id=f"fictional-message-{case}-{repeat}",
        question=QUESTION, reference=REFERENCE, answer=ANSWER,
        passages=(kept_answers.KeptPassage(1, "fictional-chunk", "fictional-doc", CAPTION, PASSAGE, CAPTION),),
        judge=judge.render_judge(_grading(score)),
        support=kept_answers.KeptSupport(
            span_grounding.DEFINITION_ID, span_grounding.PROMPT_ID,
            (kept_answers.KeptClaim(1, (1,), span_grounding.SUPPORTED, ANSWER),),
        ),
    )


def source_document(answers: Sequence[kept_answers.KeptAnswer], pin: kept_answers.KeptPin | None) -> dict[str, object]:
    """Build the metrics-role wire row for a fictitious source run."""

    return {
        "run_id": RUN, "slice": cross_judge.SLICE, "kind": "manual", "stack": CI_STACK, "partial": False,
        "eval_set_version": "eval-v1000", "set_digest": "c3" * 32, "generation_id": "fictional-generation",
        "corpus_lockfile": "corpus-2099-01-02", "repeats": 2, "started_at": SOURCE_START.isoformat(),
        "kept_lines": None if pin is None else pin.lines, "kept_sha256": None if pin is None else pin.sha256,
        "research_definition_id": research_qa_slice.DEFINITION_ID,
        "gradings": [
            {"case_id": answer.case_id, "repeat": answer.repeat, "prompt": answer.judge["prompt"],
             "score": answer.judge.get("score"), "premise": answer.judge.get("premise"), "failed": "failed" in answer.judge}
            for answer in answers
        ],
        "cross_judge_count": 3,
    }


class SourceRunRead(TestCase):
    def test_one_metrics_read_projects_only_the_source_facts_and_counts_cross_judges(self) -> None:
        answers = (_answer(901, 2, 0), _answer(901, 1, None))
        pin = kept_answers.pin(b"fictional header\nfictional answer lines\n")
        document = source_document(answers, pin)
        host = FakeHost(stdout=json.dumps(document) + "\n")

        source = cross_judge.read_source_run(host, RENDERED, RUN)

        assert isinstance(source, cross_judge.SourceRun), source
        self.assertEqual(source.run_id, RUN)
        self.assertEqual(source.started_at, SOURCE_START)
        self.assertEqual(source.kept_pin, pin)
        self.assertEqual(source.research_definition_id, document["research_definition_id"])
        self.assertEqual(source.cross_judge_count, document["cross_judge_count"])
        self.assertEqual(tuple((g.case_id, g.repeat, g.prompt, g.grade) for g in source.gradings), (
            (answers[0].case_id, 2, PROMPT, 0), (answers[1].case_id, 1, PROMPT, None),
        ))
        [(argv, sql)] = host.calls
        self.assertEqual(argv, READER_PSQL)
        assert sql is not None
        self.assertEqual(read_psql_set(sql.splitlines()[0], "source_run"), RUN)
        for fragment in (
            "WHERE run_id = :'source_run'::uuid", "result.run_started_at = run.started_at",
            "result.judge ->> 'prompt'", "result.judge -> 'score'", "result.judge ->> 'premise'",
            f"overrides -> '{research_qa_slice.RUN_KEY}' ->> '{slices.DEFINITION_KEY}' AS research_definition_id",
        ):
            self.assertIn(fragment, sql)
        self.assertIn(
            "(SELECT count(*) FROM public.eval_runs AS comparison "
            f"WHERE comparison.kind = '{cross_judge.KIND}' "
            f"AND comparison.overrides -> '{cross_judge.OVERRIDE_KEY}' ->> 'source_run' = run.run_id::text) AS cross_judge_count",
            " ".join(sql.split()),
        )
        self.assertNotIn("reason", sql)
        self.assertNotIn("detail", sql)
        with self.assertRaises(FrozenInstanceError):
            source.partial = True  # type: ignore[misc]

    def test_malformed_rows_and_reader_errors_refuse_without_values(self) -> None:
        pin = kept_answers.pin(b"fictional kept file\n")
        document = source_document((_answer(901, 1, 0),), pin)
        invalid_grading = {
            "case_id": "research-qa-901", "repeat": 1, "prompt": PROMPT, "score": True, "premise": None, "failed": False,
        }
        invalid_definitions: tuple[object, ...] = (False, 1, 1.5, [], {})
        for row in (
            {**document, "kept_lines": None}, {**document, "kept_sha256": DETAIL}, {**document, "partial": 0},
            {**document, "repeats": 0}, {**document, "cross_judge_count": -1}, {**document, "stack": DETAIL},
            {**document, "set_digest": DETAIL}, {**document, "started_at": "2099-01-02T17:00:00"},
            {**document, "gradings": [invalid_grading]}, {**document, "gradings": [{**invalid_grading, "score": None}]},
            {**document, "gradings": [{**invalid_grading, "score": None, "failed": True, "reason": REASON}]},
            {**document, "run_id": str(UUID(int=201))},
            {key: value for key, value in document.items() if key != "research_definition_id"},
            *({**document, "research_definition_id": value} for value in invalid_definitions),
        ):
            with self.subTest(row=row):
                host = FakeHost(stdout=json.dumps(row) + "\n")
                self.assertEqual(cross_judge.read_source_run(host, RENDERED, RUN), Problem(
                    "cross-judge source run row is invalid", record.reader_logs_fix(RENDERED),
                ))
        self.assertEqual(cross_judge.read_source_run(FakeHost(rc=17, stdout=json.dumps(document)), RENDERED, RUN), Problem(
            "cross-judge source run read failed (exit 17)", record.reader_logs_fix(RENDERED),
        ))
        self.assertIsNone(cross_judge.read_source_run(FakeHost(), RENDERED, RUN))

    def test_grading_requires_one_valid_grade_or_a_failure_with_neither(self) -> None:
        document = source_document((), None)
        word = _words()[0]
        properties = judge.VERDICT_SCHEMA["properties"]
        assert isinstance(properties, dict)
        scores = properties["score"]["enum"]
        score = scores[0]
        base = {"case_id": "fictional-case", "repeat": 1, "prompt": PREMISE_CORRECTION_PROMPT.id}
        for number, premise, failed in (
            (score, word, False), (None, None, False), (score, None, True), (None, word, True),
            (score, word, True), (None, DETAIL, False), (None, [], False), (None, True, False),
            (None, "", False), (None, DETAIL, True), (None, word, 0), (None, None, 1),
            (max(scores) + 1, None, False), (False, word, False), (score, DETAIL, False), (None, word, None),
        ):
            with self.subTest(score=number, premise=premise, failed=failed):
                grading = {**base, "score": number, "premise": premise, "failed": failed}
                host = FakeHost(stdout=json.dumps({**document, "gradings": [grading]}) + "\n")
                self.assertEqual(cross_judge.read_source_run(host, RENDERED, RUN), Problem(
                    "cross-judge source run row is invalid", record.reader_logs_fix(RENDERED),
                ))

    def test_premise_source_holds_words_failures_and_retries_on_the_original_slice(self) -> None:
        words = _words()
        answers = tuple(_premise_answer(i, 1, word) for i, word in enumerate((*words, None), 901))
        pin = kept_answers.pin(b"fictional premise file\n")
        prompt = PREMISE_CORRECTION_PROMPT.id
        for name in cross_judge.PREMISE_SLICES:
            with self.subTest(slice=name):
                header = kept_answers.KeptHeader(
                    kept_answers.FORMAT, RUN, name, prompt, "0.0.0-fictional", "example/fictional-generator", "a1" * 20,
                )
                document = {**source_document(answers, pin), "slice": name}
                source = cross_judge.read_source_run(FakeHost(stdout=json.dumps(document) + "\n"), RENDERED, RUN)
                assert isinstance(source, cross_judge.SourceRun), source
                self.assertEqual(tuple(g.grade for g in source.gradings), (*words, None))
                self.assertIsNone(cross_judge.hold_source_run(source, header, answers, pin, rehearsal=False, grading=True))
                for changed in (
                    _premise_answer(901, 1, words[1]), _premise_answer(901, 1, None),
                    replace(answers[0], judge={**answers[0].judge, "prompt": DETAIL}),
                ):
                    problem = cross_judge.hold_source_run(
                        source, header, (changed, *answers[1:]), pin, rehearsal=False, grading=True,
                    )
                    assert isinstance(problem, Problem), problem
                    self.assertEqual(problem.problem, "the kept grading prompts or premise words differ from the recorded run")
                    self.assertNotIn(DETAIL, repr(problem))
                for refused in (replace(source, partial=True), replace(source, research_definition_id=None)):
                    problem = cross_judge.hold_source_run(refused, header, answers, pin, rehearsal=False, grading=True)
                    assert isinstance(problem, Problem), problem
                    self.assertIn(name, problem.fix)
                    self.assertNotIn(cross_judge.SLICE, problem.fix)

    def test_overrides_change_only_the_requested_definition(self) -> None:
        header = kept_answers.KeptHeader(
            kept_answers.FORMAT, RUN, cross_judge.PREMISE_SLICES[0], PREMISE_CORRECTION_PROMPT.id,
            "0.0.0-fictional", "example/fictional-generator", "a1" * 20,
        )
        pin = kept_answers.pin(b"fictional premise file\n")
        judge_pin = ("example/fictional-judge", "b2" * 20)
        default = cross_judge.build_overrides(RUN, header, pin, judge_pin, 42)
        premise = cross_judge.build_overrides(
            RUN, header, pin, judge_pin, 42, definition=cross_judge.PREMISE_DEFINITION_ID,
        )
        inputs = default[cross_judge.OVERRIDE_KEY]
        assert isinstance(inputs, dict)
        self.assertEqual(inputs["definition"], cross_judge.DEFINITION_ID)
        self.assertEqual(premise, {cross_judge.OVERRIDE_KEY: {**inputs, "definition": cross_judge.PREMISE_DEFINITION_ID}})

    def test_definition_hold_requires_the_first_stripped_id_or_later_only_for_grading(self) -> None:
        answers = (_answer(901, 1, 0),)
        header = kept_answers.KeptHeader(
            kept_answers.FORMAT, RUN, cross_judge.SLICE, PROMPT, "0.0.0-fictional",
            "example/fictional-answering-generator", "a1" * 20,
        )
        pin = kept_answers.pin(b"fictional kept file\n")
        first = research_qa_slice.FIRST_STRIPPED_DEFINITION_NUMBER
        key = research_qa_slice.RUN_KEY
        for definition, admitted in (
            (None, False), ("fictitious-definition", False), (f"fictitious@{first}", False),
            (f"{key}@", False), (f"{key}@{first}.0", False), (f"{key}@{first}\n", False),
            (f"{key}@{first - 1}", False), (f"{key}@{first}", True), (f"{key}@{first + 1}", True),
            (research_qa_slice.DEFINITION_ID, True),
        ):
            document = {**source_document(answers, pin), "research_definition_id": definition}
            source = cross_judge.read_source_run(FakeHost(stdout=json.dumps(document) + "\n"), RENDERED, RUN)
            assert isinstance(source, cross_judge.SourceRun), source
            self.assertEqual(source.research_definition_id, definition)
            for rehearsal in (False, True):
                with self.subTest(definition=definition, rehearsal=rehearsal):
                    problem = cross_judge.hold_source_run(source, header, answers, pin, rehearsal=rehearsal, grading=True)
                    if admitted:
                        self.assertIsNone(problem)
                    else:
                        if definition is None:
                            detail = f"the source run records no {key} definition"
                        elif definition == f"{key}@{first - 1}":
                            detail = f"the source run's {definition} does not grade answers without their closing paragraphs"
                        else:
                            detail = f"the source run's recorded {key} definition is unreadable"
                            self.assertNotIn(definition, detail)
                        repeat = report.command(f"eval run --slice {cross_judge.SLICE} --keep <file>")
                        self.assertEqual(problem, Problem(
                            detail,
                            f"Serve the generator that wrote these answers, repeat the source run with {repeat} under this release "
                            "on its stack and kind, then serve the judge and retry with the new run and file.",
                        ))
                    self.assertIsNone(cross_judge.hold_source_run(
                        source, header, answers, pin, rehearsal=rehearsal, grading=False,
                    ))

    def test_self_agreement_run_cannot_be_the_source_even_in_rehearsal(self) -> None:
        answers = (_answer(901, 1, 0),)
        header = kept_answers.KeptHeader(
            kept_answers.FORMAT, RUN, cross_judge.SLICE, PROMPT, "0.0.0-fictional",
            "example/fictional-answering-generator", "a1" * 20,
        )
        pin = kept_answers.pin(b"fictional kept file\n")
        document = {**source_document(answers, pin), "kind": self_agreement.KIND, "research_definition_id": None}
        host = FakeHost(stdout=json.dumps(document) + "\n")
        source = cross_judge.read_source_run(host, RENDERED, RUN)
        assert isinstance(source, cross_judge.SourceRun), source

        for rehearsal in (False, True):
            with self.subTest(rehearsal=rehearsal):
                problem = cross_judge.hold_source_run(source, header, answers, pin, rehearsal=rehearsal, grading=True)
                assert isinstance(problem, Problem), problem
                self.assertEqual(problem.problem, f"a {self_agreement.KIND} run cannot be used as the source")
                self.assertEqual(problem.fix, f"Use the id of a complete recorded {cross_judge.SLICE} source run, then retry.")


class ComparePremises(TestCase):
    def test_word_counts_and_table_pair_by_case_and_repeat_and_exclude_failures(self) -> None:
        words = _words()
        first, second = (word for word in words if word != "corrected")
        pairs = (
            ("corrected", "corrected"), ("corrected", first), ("corrected", first),
            (first, "corrected"), (second, second), (second, first),
            (None, "corrected"), ("corrected", None), (first, None), (None, None),
        )
        answers = tuple(_premise_answer(901 + i // 2, 1 + i % 2, source) for i, (source, _) in enumerate(pairs))
        gradings = {
            (answer.case_id, answer.repeat): _premise_grading(cross)
            for answer, (_, cross) in zip(answers, pairs, strict=True)
        }
        reading = cross_judge.compare_premises((*reversed(answers), _premise_answer(999, 1, first)), gradings)

        rows = {
            "corrected": {"corrected": 1, first: 2},
            first: {"corrected": 1},
            second: {first: 1, second: 1},
        }
        table = tuple(tuple(rows[source].get(cross, 0) for cross in words) for source in words)
        self.assertEqual(reading, cross_judge.PremiseReading(
            paired=6, source_failed_only=1, cross_failed_only=2, both_failed=1,
            same_word=2, source_corrected=3, cross_corrected=2, word_table=table,
        ))
        lines = cross_judge.premise_lines(reading)
        self.assertEqual(lines, (
            cross_judge.PREMISE_DEFINITION_ID,
            "paired 6",
            "grading failures (answering judge only 1, cross-judge only 2, both 1)",
            "same word 2",
            "corrected (answering judge 3, cross-judge 2)",
            "word table (answering judge rows, cross-judge columns)",
            "word | " + " | ".join(words),
            *(f"{word} | " + " | ".join(map(str, row)) for word, row in zip(words, table, strict=True)),
        ))
        for private in (QUESTION, REFERENCE, ANSWER, CAPTION, PASSAGE, REASON, DETAIL, answers[0].message_id, answers[0].case_id):
            self.assertNotIn(private, "\n".join(lines))
            self.assertNotIn(private, repr(reading))
        with self.assertRaises(FrozenInstanceError):
            reading.paired = 7  # type: ignore[misc]

    def test_all_failed_pairs_have_an_empty_word_table(self) -> None:
        answer = _premise_answer(901, 1, None)
        reading = cross_judge.compare_premises((answer,), {(answer.case_id, answer.repeat): _premise_grading(None)})
        words = _words()
        self.assertEqual(reading, cross_judge.PremiseReading(
            paired=0, source_failed_only=0, cross_failed_only=0, both_failed=1,
            same_word=0, source_corrected=0, cross_corrected=0, word_table=((0,) * len(words),) * len(words),
        ))


class CompareGrades(TestCase):
    def test_paired_figures_and_table_use_case_and_repeat(self) -> None:
        answers = (
            _answer(901, 1, 3), _answer(902, 1, 0), _answer(901, 2, 2), _answer(903, 1, 3), _answer(904, 1, 1),
        )
        gradings = {
            ("research-qa-904", 1): _grading(1),
            ("research-qa-903", 1): _grading(1),
            ("research-qa-901", 2): _grading(2),
            ("research-qa-902", 1): _grading(3),
            ("research-qa-901", 1): _grading(1),
        }

        reading = cross_judge.compare_grades(answers, gradings)

        # In file order the signed differences are +2, -3, 0, +2, 0.
        self.assertEqual(reading, cross_judge.Reading(
            paired=5, source_failed_only=0, cross_failed_only=0, both_failed=0,
            agree=2, higher=2, lower=1, mean_difference=0.2,
            grade_table=((0, 0, 0, 1), (0, 1, 0, 0), (0, 0, 1, 0), (0, 2, 0, 0)),
        ))
        self.assertEqual(cross_judge.lines(reading), (
            cross_judge.DEFINITION_ID,
            "paired 5",
            "grading failures (answering judge only 0, cross-judge only 0, both 0)",
            "answering judge agreed 2, graded higher 2, graded lower 1",
            "mean signed difference (answering judge minus cross-judge) 0.200000",
            "grade table (answering judge rows, cross-judge columns)",
            "grade | 0 | 1 | 2 | 3",
            "0 | 0 | 0 | 0 | 1",
            "1 | 0 | 1 | 0 | 0",
            "2 | 0 | 0 | 1 | 0",
            "3 | 0 | 2 | 0 | 0",
        ))
        with self.assertRaises(FrozenInstanceError):
            reading.paired = 6  # type: ignore[misc]

    def test_failures_count_apart_and_missing_gradings_are_outside_the_reading(self) -> None:
        answers = (
            _answer(911, 1, None), _answer(912, 1, 0), _answer(913, 1, None), _answer(914, 1, 3), _answer(915, 1, 2),
        )
        gradings = {
            ("research-qa-911", 1): _grading(3),
            ("research-qa-912", 1): _grading(None),
            ("research-qa-913", 1): _grading(None),
            ("research-qa-914", 1): _grading(None),
        }

        reading = cross_judge.compare_grades(answers, gradings)

        self.assertEqual(reading, cross_judge.Reading(
            paired=0, source_failed_only=1, cross_failed_only=2, both_failed=1,
            agree=0, higher=0, lower=0, mean_difference=None, grade_table=((0, 0, 0, 0),) * 4,
        ))
        lines = cross_judge.lines(reading)
        self.assertIn("grading failures (answering judge only 1, cross-judge only 2, both 1)", lines)
        self.assertIn("mean signed difference (answering judge minus cross-judge) null", lines)

    def test_lines_and_repr_expose_only_figures(self) -> None:
        graded = _answer(921, 1, 2)
        failed = _answer(922, 1, None)
        reading = cross_judge.compare_grades((graded, failed), {
            (graded.case_id, graded.repeat): _grading(0), (failed.case_id, failed.repeat): _grading(None),
        })

        for private in (QUESTION, REFERENCE, ANSWER, CAPTION, PASSAGE, REASON, DETAIL, graded.message_id, graded.case_id):
            self.assertNotIn(private, "\n".join(cross_judge.lines(reading)))
            self.assertNotIn(private, repr(reading))
