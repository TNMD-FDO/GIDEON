"""Run cross-judge through the CLI over fictitious kept answers and engine replies."""

import argparse
import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock, call, patch
from uuid import UUID

import test_evaluation_cross_judge as fixture
from forms_harness import assert_logs_fix, command_form, host_without_units
from test_engine_verify import completed, models_text, ps_output, site_text
from test_evaluation_record import read_psql_set
from test_judge import (
    PREMISE_CORRECTION_PROMPT,
    engine_output,
    premise_correction_content,
    valid_content,
)
from test_preflight import FakeHost
from test_turn_notice import STATUTES_FORMS

from gideon import __version__
from gideon.cli import main
from gideon.evaluation import (
    cross_judge,
    cross_judge_command,
    judge,
    kept_answers,
    kepthome,
    panel_claims,
    panel_record,
    record,
    research_qa_slice,
    sampling,
    self_agreement,
    window,
)
from gideon.evaluation.command import git_argv
from gideon.evaluation.conditions import ConditionsReader, EngineConditions
from gideon.host import (
    backuplock,
    backupset,
    engine,
    models,
    nogpu,
    report,
    site,
    stack,
    weights,
)
from gideon.host.render.engine import GENERATOR
from gideon.host.render.stackroots import PRODUCTION_STACK
from gideon.host.sysio import Command, Host, PathLike
from gideon.turn import notice
from gideon.turn.scope import SearchedCorpus

RENDERED = Path("/fictional-cross-judge/rendered")
SITE_PATH = Path("/fictional-cross-judge/site.yaml")
MODELS_PATH = Path("/fictional-cross-judge/models.lock")
MODELS_ROOT = Path("/fictional-cross-judge/weights")
START = datetime(2099, 1, 3, 12, tzinfo=UTC)
CONTAINER = "fictional-cross-judge-container"
PS = tuple(stack.compose_argv(RENDERED, "ps", "--all", "--format", "json"))
LOCATE = tuple(stack.compose_argv(RENDERED, "ps", "--status", "running", "--quiet", GENERATOR.service_name))
INSPECT = ("docker", "container", "inspect", "--format", "{{json .Config.Cmd}}", "--", CONTAINER)
REQUEST = tuple(stack.exec_argv(
    RENDERED, GENERATOR.service_name, "sh", "-c", engine.ENGINE_CURL_SCRIPT, "gideon-engine-verify",
    f"/run/secrets/{GENERATOR.secret_name}", f"http://{GENERATOR.service_name}:{GENERATOR.port}/v1/chat/completions",
    str(judge.JUDGE_TIMEOUT_SECONDS), GENERATOR.key_file_words,
))
READER = tuple(record.reader_argv(RENDERED))
WRITER = tuple(stack.exec_argv(
    RENDERED, record.POSTGRES_SERVICE, "psql", "-U", record.EVAL_ROLE, "-d", record.EVAL_DATABASE,
    "-v", "ON_ERROR_STOP=1", "--single-transaction", "-f", "-",
))
SNAPSHOT = {"temperature": 0.43, "top_p": 0.71, "top_k": 11}
CLAIM = "FICTIONAL_CLAIM_SENTINEL"
DIAGNOSTIC = "Fictitious private engine diagnostic."


class EngineHost(FakeHost):
    """Serve the fictitious engine and the metrics and eval roles' statements."""

    def __init__(self, *, snapshot: Mapping[str, int | float] = SNAPSHOT) -> None:
        lock_text = models_text()
        lock = models.load_models_lock_text(lock_text).lock
        assert lock is not None
        profile = lock.profile(lock.reference)
        assert profile is not None
        pin = profile.model(GENERATOR.role)
        assert pin is not None
        self.pin = pin
        self.profile_name = profile.name
        self.snapshot = weights.snapshot_path(pin.repo, pin.revision, "generation_config.json", root=MODELS_ROOT)
        site_document = site_text(profile.name)
        config = site.load_site_text(site_document).config
        assert config is not None
        self.zone = config.office.timezone
        super().__init__(files={
            str(SITE_PATH): site_document, str(MODELS_PATH): lock_text,
            str(RENDERED / "compose.yaml"): f"services:\n  {GENERATOR.service_name}: {{}}\n",
            str(self.snapshot): json.dumps(dict(snapshot)),
        }, commands={
            PS: completed(PS, stdout=ps_output()), LOCATE: completed(LOCATE, stdout=f"{CONTAINER}\n"),
            INSPECT: completed(INSPECT, stdout=json.dumps([pin.repo, "--revision", pin.revision])),
        })
        self.instant = START
        self.finish_at: dict[int, datetime] = {}
        self.requests: list[dict[str, object]] = []
        self.replies: deque[subprocess.CompletedProcess[str]] = deque()
        self.lock_events: list[tuple[str, str]] = []
        self.lock_held = False
        self.lock_holder: str | None = None
        self.lock_error: OSError | None = None
        self.source_reply = completed(READER)
        self.statements: list[tuple[tuple[str, ...], str]] = []
        self.probe_exit = 0
        self.write_exit = 0

    def now(self) -> datetime:
        return self.instant

    def take_lock(self, path: PathLike, record: str) -> str | None:
        assert not self.lock_held and backuplock.parse(record) is not None
        self.lock_events.append(("take", os.fspath(path)))
        if self.lock_error is not None:
            raise self.lock_error
        self.lock_held = self.lock_holder is None
        return self.lock_holder

    def release_lock(self, path: PathLike) -> None:
        assert self.lock_held
        self.lock_held = False
        self.lock_events.append(("release", os.fspath(path)))

    def unlink(self, path: PathLike, *, missing_ok: bool = False) -> None:
        Path(path).unlink(missing_ok=missing_ok)

    def run(
        self, argv: Command, *, check: bool = False, input: str | None = None, cwd: PathLike | None = None,
        env: Mapping[str, str] | None = None, timeout: float | None = None, passthrough: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        key = tuple(argv)
        if key in (READER, WRITER):
            assert input is not None
            assert self.lock_held == (key == WRITER)
            self.calls.append(key)
            self.statements.append((key, input))
            if key == READER:
                return self.source_reply
            returncode = self.probe_exit if input == "SELECT 1;\n" else self.write_exit
            return completed(key, returncode=returncode, stderr=DIAGNOSTIC)
        if key == REQUEST:
            assert self.lock_held and input is not None and self.replies, "unexpected completion request"
            self.calls.append(key)
            self.requests.append(json.loads(input))
            self.instant = self.finish_at.get(len(self.requests), self.instant)
            return self.replies.popleft()
        assert key in self.commands, "unexpected subprocess"
        if key in (LOCATE, INSPECT) or key[0] == "git":
            assert self.lock_held, "preconditions checked without the engine lock"
        return super().run(argv, check=check, input=input, cwd=cwd, env=env, timeout=timeout, passthrough=passthrough)


def _reply(score: int) -> subprocess.CompletedProcess[str]:
    return completed(REQUEST, stdout=engine_output(valid_content(score=score, reason=fixture.REASON)))


def _premise_reply(word: str) -> subprocess.CompletedProcess[str]:
    return completed(REQUEST, stdout=engine_output(premise_correction_content(premise=word, reason=fixture.REASON)))


def _psql_values(sql: str) -> dict[str, str]:
    values = {}
    for line in sql.splitlines():
        if line.startswith("\\set "):
            _, name, _ = line.split(maxsplit=2)
            values[name] = read_psql_set(line, name)
    return values


def invoke_cli(
    host: EngineHost, checkout: Path, path: Path | None, flags: Sequence[str], *,
    conditions: ConditionsReader, run_id: str = fixture.RUN, kept_home: kepthome.Home | None = None,
) -> tuple[int, str, str]:
    """Dispatch through cli.main with the fake host and clock."""

    stdout, stderr = io.StringIO(), io.StringIO()
    run = cross_judge_command.run_cross_judge

    def injected(args: argparse.Namespace) -> int:
        return run(
            args, host=host, checkout_root=checkout, rendered_dir=RENDERED, site_path=SITE_PATH,
            models_path=MODELS_PATH, models_root=MODELS_ROOT, clock=host.now, conditions=conditions, kept_home=kept_home,
        )

    with (
        contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr),
        patch.object(cross_judge_command, "run_cross_judge", side_effect=injected),
    ):
        file_args = [] if path is None else ["--kept", str(path)]
        code = main(["eval", "cross-judge", "--run", run_id, *file_args, *flags], host=host_without_units())
    return code, stdout.getvalue(), stderr.getvalue()


def _answer_with_sentinels(case: int, repeat: int, score: int) -> kept_answers.KeptAnswer:
    answer = fixture._answer(case, repeat, score)
    passage, = answer.passages
    assert answer.support is not None
    claim, = answer.support.claims
    return replace(
        answer, support=replace(answer.support, claims=(replace(claim, text=CLAIM),)),
        question=f"FICTIONAL_QUESTION_SENTINEL_{case}", reference=f"FICTIONAL_REFERENCE_SENTINEL_{case}",
        answer=f"FICTIONAL_ANSWER_SENTINEL_{case}", passages=tuple(
            replace(
                passage, number=number, chunk_id=f"fictional-chunk-{number}",
                caption=f"FICTIONAL_CAPTION_SENTINEL_{case}_{number}", text=f"FICTIONAL_PASSAGE_SENTINEL_{case}_{number}",
            ) for number in (1, 2)
        ),
    )


class CrossJudgeCommand(unittest.TestCase):
    def setUp(self) -> None:
        self.addCleanup(report.set_form_from_environment, os.environ.copy())
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.checkout = root / "checkout"
        self.checkout.mkdir()
        self.path = root / "kept.jsonl"
        self.host = EngineHost()
        self.conditions = Mock(return_value=EngineConditions(5, 2, ""))
        self.header = kept_answers.KeptHeader(
            kept_answers.FORMAT, fixture.RUN, cross_judge.SLICE, fixture.PROMPT, "0.0.0-fictional",
            "example/fictional-answering-generator", "a1" * 20,
        )
        self.home = kepthome.Home(root / "state" / "private-home", os.getuid(), os.getgid())
        run = self.home.run(fixture.RUN)
        assert isinstance(run, kepthome.Run)
        self.run_paths = run
        self.answers: tuple[kept_answers.KeptAnswer, ...] = (
            _answer_with_sentinels(932, 2, 1), _answer_with_sentinels(931, 1, 3),
        )
        self.text_sentinels = tuple(
            text for answer in self.answers for text in (
                answer.question, answer.reference, answer.answer,
                *(text for passage in answer.passages for text in (passage.caption, passage.text)),
            )
        ) + (CLAIM,)

    def assert_no_kept_text(self, value: str) -> None:
        for sentinel in self.text_sentinels:
            self.assertNotIn(sentinel, value)

    def _invoke(
        self, *flags: str, path: Path | None = None, run_id: str = fixture.RUN, home: bool = False,
    ) -> tuple[int, str, str]:
        code, stdout, stderr = invoke_cli(
            self.host, self.checkout, None if home else path or self.path, flags, run_id=run_id,
            conditions=self.conditions, kept_home=self.home,
        )
        self.assert_no_kept_text(stdout)
        self.assert_no_kept_text(stderr)
        for private in (fixture.REASON, fixture.DETAIL, DIAGNOSTIC, str(self.home.path), self.home.path.name):
            self.assertNotIn(private, stdout + stderr)
        for _, sql in self.host.statements:
            self.assert_no_kept_text(sql)
            for line in sql.splitlines():
                if line.startswith("\\set "):
                    _, name, _ = line.split(maxsplit=2)
                    self.assert_no_kept_text(read_psql_set(line, name))
        return code, stdout, stderr

    def _rehearse(self, *flags: str, path: Path | None = None, run_id: str = fixture.RUN) -> tuple[int, str, str]:
        return self._invoke("--rehearsal", "--judge", self.host.pin.repo, *flags, path=path, run_id=run_id)

    def _recorded_source(self, **changes: object) -> kept_answers.KeptPin:
        pin = kept_answers.write(self.path, self.header, self.answers)
        document = fixture.source_document(self.answers, pin)
        self.host.source_reply = completed(READER, stdout=json.dumps({**document, **changes}) + "\n")
        return pin

    def _grade_for_record(self, *flags: str) -> tuple[int, str, str]:
        return self._invoke("--judge", self.host.pin.repo, *flags)

    def _premise_answers(self, name: str) -> tuple[kept_answers.KeptAnswer, ...]:
        words = fixture._words()[:len(self.answers)]
        return tuple(
            replace(answer, case_id=f"{name}-{index:03d}", judge=judge.render_judge(fixture._premise_grading(word)))
            for index, (answer, word) in enumerate(zip(self.answers, words, strict=True), 901)
        )

    def _use_premise(self, name: str) -> None:
        self.header = replace(self.header, slice=name, judge_prompt=PREMISE_CORRECTION_PROMPT.id)
        self.answers = self._premise_answers(name)

    def _serve_answering_generator(self) -> None:
        self.host = EngineHost(snapshot=sampling.THINKING_SAMPLING)
        self.header = replace(self.header, generator_repo=self.host.pin.repo, generator_revision=self.host.pin.revision)

    def _append_closing_block(self) -> None:
        """Give the first kept answer all four closing paragraphs."""

        block = notice.closing_block(
            SearchedCorpus(("Fictitious Moon Court",), "2099-01-02"), ("corpus-2099-01-02",),
            checked_text=True, cited_text=True, support_level="thin", statutes=STATUTES_FORMS[0][0],
        )
        first, *rest = self.answers
        self.answers = (replace(first, answer=f"{first.answer}\n\n{block}"), *rest)
        self.text_sentinels += tuple(block.split("\n\n"))

    def assert_stage_refusal(
        self, result: tuple[int, str, str], stage: str, detail: str, fix: str,
    ) -> None:
        code, stdout, stderr = result
        self.assertEqual(code, 1, stdout + stderr)
        row = next(line for line in stdout.splitlines() if line.startswith(f"{stage}: refuse"))
        problem, separator, remedy = row.partition(" Fix: ")
        self.assertTrue(separator, row)
        self.assertIn(detail, problem)
        self.assertIn(fix, remedy)

    def assert_lock_released(self) -> None:
        path = backuplock.ENGINE_LOCK.path
        self.assertEqual(self.host.lock_events, [("take", path), ("release", path)])
        self.assertFalse(self.host.lock_held)

    def test_flag_refusals_happen_before_any_stage_or_kept_read(self) -> None:
        for flags, detail, fix in (
            (("--rehearsal",), "grading requires --judge", "Add --judge <repository>"),
            (("--close", "--judge", self.host.pin.repo), "--close cannot be combined", "Remove --judge and --force"),
            (("--close", "--force"), "--close cannot be combined", "Remove --judge and --force"),
            (("--rehearsal", "--judge", DIAGNOSTIC), "--judge requires an owner/name repository", "Supply the running judge"),
        ):
            with self.subTest(flags=flags), patch.object(kept_answers, "read", wraps=kept_answers.read) as read:
                code, stdout, stderr = self._invoke(*flags)
                self.assertEqual((code, stdout), (2, ""))
                self.assertIn(f"gideon eval cross-judge: {detail}", stderr)
                self.assertIn(f"Fix: {fix}", stderr)
                read.assert_not_called()
        self.assertEqual(self.host.calls, [])

    def test_self_agreement_flag_refusals_exit_two_before_any_stage(self) -> None:
        shipped, sampled = self_agreement.DECODINGS
        for flags, detail, fix in (
            (("--self-agreement", shipped), "--self-agreement requires --seed", "Supply --seed"),
            (("--seed", "23"), "--seed requires --self-agreement", "Add --self-agreement"),
            (("--self-agreement", shipped, "--seed", "0"), "the seed the recorded run's retry used", "Supply --seed"),
            (("--self-agreement", sampled, "--seed", "0"), "the seed the recorded run's retry used", "Supply --seed"),
            (("--self-agreement", sampled, "--seed", str(sampling.MAX_SEED)),
             f"--seed is out of range for {sampled}", f"Supply --seed from 1 to {sampling.MAX_SEED - 1}"),
            (("--close", "--self-agreement", shipped), "--close cannot be combined", "Remove --self-agreement"),
            (("--close", "--seed", "23"), "--close cannot be combined", "Remove --self-agreement and --seed"),
        ):
            with self.subTest(flags=flags):
                code, stdout, stderr = self._invoke(*flags)
                self.assertEqual((code, stdout), (2, ""))
                problem, separator, remedy = stderr.strip().partition(" Fix: ")
                self.assertTrue(separator, stderr)
                self.assertTrue(problem.startswith("gideon eval cross-judge: "), stderr)
                self.assertIn(detail, problem)
                self.assertIn(fix, remedy)
                self.assertTrue(remedy.endswith(", then retry."), stderr)
        self.assertEqual(self.host.calls, [])
        self.assertEqual(self.host.lock_events, [])

    def test_kept_stage_checks_privilege_and_paths_before_reading(self) -> None:
        alias = self.path.with_name("fictional-alias.jsonl")
        alias.symlink_to(self.checkout / self.path.name)
        another_checkout = self.path.parent / "fictional-other-checkout"
        self.host.files[str(another_checkout / ".git")] = "fictional marker"
        for euid, path, detail, fix in (
            (123, self.path, "root privileges are required",
             "Run python3 -m gideon eval cross-judge as root, for example with sudo."),
            (0, Path("fictional-relative.jsonl"), "the kept path must be absolute", "Name an absolute kept file"),
            (0, Path(backupset.STAGING) / self.path.name, "the kept path is inside a backup root", "outside backup roots"),
            (0, alias, "the kept path is inside a backup root", "outside backup roots"),
            (0, another_checkout / self.path.name, "the kept path is inside a checkout", "outside backup roots"),
        ):
            with self.subTest(path=path), patch.object(kept_answers, "read", wraps=kept_answers.read) as read:
                self.host.euid = euid
                result = self._rehearse(path=path)
                self.assert_stage_refusal(result, "kept", detail, fix)
                if euid != 0:
                    self.assertIn(f"kept: refuse — {detail} Fix: {fix}", result[1].splitlines())
                read.assert_not_called()
        self.assertEqual(self.host.calls, [])

    def test_kept_findings_report_line_and_key_without_values(self) -> None:
        kept_answers.write(self.path, self.header, self.answers)
        header, first, second = self.path.read_text(encoding="utf-8").splitlines()
        bad = json.loads(first)
        bad["question"] = [self.answers[0].question]
        del bad["reference"]
        self.path.write_text("\n".join((header, json.dumps(bad), second)) + "\n", encoding="utf-8")

        result = self._rehearse()

        self.assert_stage_refusal(result, "kept", "the kept answers file has findings", "correct the listed findings")
        self.assertEqual(result[2].splitlines(), ["line 2, question: invalid value", "line 2, reference: missing key"])
        self.assertEqual(self.host.calls, [])

    def test_kept_run_slice_and_prompt_mismatches_refuse_before_the_engine(self) -> None:
        mismatch = "the slice's verdict schema and slots"
        registered = "registered prompt for the selected slice"
        premise = PREMISE_CORRECTION_PROMPT.id
        for header, run_id, detail, fix in (
            (self.header, "fictional-unrelated-run", "different run", "for the same source run"),
            (replace(self.header, slice="fictional-other-slice"), fixture.RUN, "different slice", ", ".join(cross_judge.SLICES)),
            (replace(self.header, judge_prompt="fictional-prompt@1"), fixture.RUN, mismatch, registered),
            (replace(self.header, judge_prompt=premise), fixture.RUN, mismatch, registered),
            (replace(self.header, slice=cross_judge.PREMISE_SLICES[0]), fixture.RUN, mismatch, registered),
        ):
            with self.subTest(header=header, run_id=run_id):
                self.path.unlink(missing_ok=True)
                if header.judge_prompt == premise:
                    answers = self._premise_answers(cross_judge.PREMISE_SLICES[0])
                else:
                    answers = tuple(replace(answer, judge={**answer.judge, "prompt": header.judge_prompt}) for answer in self.answers)
                kept_answers.write(self.path, header, answers)
                result = self._rehearse(run_id=run_id)
                self.assert_stage_refusal(result, "kept", detail, fix)
                self.assertEqual(len(result[1].splitlines()), 1)
        self.assertEqual(self.host.calls, [])
        self.assertEqual(self.host.lock_events, [])

    def test_registered_prompt_with_the_right_schema_but_wrong_slots_refuses_at_kept(self) -> None:
        prompt = judge.PROMPT_REGISTRY[self.header.judge_prompt]
        kept_answers.write(self.path, self.header, self.answers)
        with patch.dict(judge.PROMPT_REGISTRY, {prompt.id: replace(prompt, slots=prompt.slots[:-1])}):
            result = self._rehearse()
        self.assert_stage_refusal(result, "kept", "schema and slots", "registered prompt")
        self.assertEqual(len(result[1].splitlines()), 1)
        self.assertEqual(self.host.calls, [])

    def test_premise_self_agreement_refuses_once_at_kept_before_the_record(self) -> None:
        for name in cross_judge.PREMISE_SLICES:
            self._use_premise(name)
            self.path.unlink(missing_ok=True)
            kept_answers.write(self.path, self.header, self.answers)
            for decoding in self_agreement.DECODINGS:
                with self.subTest(slice=name, decoding=decoding):
                    result = self._rehearse("--self-agreement", decoding, "--seed", "23")
                    self.assert_stage_refusal(
                        result, "kept", "--self-agreement requires kept synthesis answers", "Remove --self-agreement and --seed",
                    )
                    self.assertEqual(len(result[1].splitlines()), 1)
        self.assertEqual(self.host.calls, [])
        self.assertEqual(self.host.lock_events, [])

    def test_source_run_holds_refuse_before_the_engine(self) -> None:
        pin = kept_answers.write(self.path, self.header, self.answers)
        source = fixture.source_document(self.answers, pin)
        first = self.answers[0]
        other = self.answers[1]
        for changes, detail, fix in (
            (None, "source run is unrecorded", "add --rehearsal"),
            ({"slice": "fictional-other-slice"}, "different slice", cross_judge.SLICE),
            ({"kind": cross_judge.KIND, "research_definition_id": None},
             "a cross-judge run cannot be used as the source", cross_judge.SLICE),
            ({"partial": True, "research_definition_id": None}, "source run is partial", "complete recorded"),
            ({"kept_lines": None, "kept_sha256": None}, "no recorded kept pin", "add --rehearsal"),
            ({"kept_lines": pin.lines + 1}, "does not match the recorded pin", "original kept file"),
            ({"gradings": fixture.source_document((first,), pin)["gradings"]}, "graded case set differs", "original kept file"),
            ({"gradings": fixture.source_document((replace(first, judge={**first.judge, "prompt": "fictional-other@1"}), other), pin)["gradings"]},
             "grading prompts or scores differ", "original kept file"),
            ({"gradings": fixture.source_document((replace(first, judge={**first.judge, "score": 0}), other), pin)["gradings"]},
             "grading prompts or scores differ", "original kept file"),
        ):
            with self.subTest(detail=detail, changes=changes):
                self.host = EngineHost()
                if changes is not None:
                    self.host.source_reply = completed(READER, stdout=json.dumps({**source, **changes}) + "\n")
                self.assert_stage_refusal(self._grade_for_record(), "read", detail, fix)
                self.assertEqual(self.host.calls, [READER])
                self.assertEqual(self.host.lock_events, [])

    def test_grading_refuses_incompatible_source_definitions_even_in_rehearsal(self) -> None:
        pin = kept_answers.write(self.path, self.header, self.answers)
        source = fixture.source_document(self.answers, pin)
        key = research_qa_slice.RUN_KEY
        first = research_qa_slice.FIRST_STRIPPED_DEFINITION_NUMBER
        for definition in (None, f"{key}@fictitious", f"{key}@{first - 1}"):
            for rehearsal in (False, True):
                for flags in ((), ("--self-agreement", self_agreement.SHIPPED, "--seed", "23")):
                    with self.subTest(definition=definition, rehearsal=rehearsal, flags=flags):
                        self.host = EngineHost()
                        self.host.source_reply = completed(READER, stdout=json.dumps({
                            **source, "research_definition_id": definition, "kept_lines": pin.lines + 1,
                        }) + "\n")
                        result = self._rehearse(*flags) if rehearsal else self._grade_for_record(*flags)
                        if definition is None:
                            detail = f"the source run records no {key} definition"
                        elif definition == f"{key}@{first - 1}":
                            detail = f"the source run's {definition} does not grade answers without their closing paragraphs"
                        else:
                            detail = f"the source run's recorded {key} definition is unreadable"
                            self.assertNotIn(definition, detail)
                        repeat = report.command(f"eval run --slice {cross_judge.SLICE} --keep <file>")
                        self.assert_stage_refusal(
                            result, "read", detail,
                            f"Serve the generator that wrote these answers, repeat the source run with {repeat} under this release "
                            "on its stack and kind, then serve the judge and retry with the new run and file.",
                        )
                        self.assertEqual(self.host.calls, [READER])
                        self.assertEqual(self.host.lock_events, [])
                        self.assertTrue(self.path.exists())

    def test_an_invalid_source_id_refuses_without_a_record_query(self) -> None:
        bad_run = "fictional-invalid-uuid"
        kept_answers.write(self.path, replace(self.header, run_id=bad_run), self.answers)
        result = self._rehearse(run_id=bad_run)
        self.assert_stage_refusal(result, "read", "source run id is not a UUID", "names a valid source-run UUID")
        self.assertEqual(self.host.calls, [])

    def test_rehearsal_admits_an_unpinned_run_but_holds_a_recorded_pin(self) -> None:
        pin = kept_answers.write(self.path, self.header, self.answers)
        source = fixture.source_document(self.answers, pin)
        self.host.source_reply = completed(READER, stdout=json.dumps({**source, "kept_lines": pin.lines + 1}) + "\n")
        self.assert_stage_refusal(self._rehearse(), "read", "does not match the recorded pin", "original kept file")
        self.assertEqual(self.host.calls, [READER])

        self.host = EngineHost()
        unpinned = fixture.source_document(self.answers, None)
        self.host.source_reply = completed(READER, stdout=json.dumps({**unpinned, "gradings": []}) + "\n")
        self.assert_stage_refusal(self._rehearse(), "read", "graded case set differs", "original kept file")
        self.assertEqual(self.host.calls, [READER])

        self.host = EngineHost()
        self.host.source_reply = completed(READER, stdout=json.dumps(unpinned) + "\n")
        self.host.replies.extend((_reply(0), _reply(3)))
        code, stdout, stderr = self._rehearse()
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("no recorded kept pin, admitted for rehearsal", stdout)
        self.assertIn("record: ok — skipped for rehearsal", stdout)
        self.assertEqual(self.host.calls, [READER, PS, LOCATE, INSPECT, REQUEST, REQUEST])
        self.conditions.assert_not_called()

    def test_target_refusals_precede_the_lock_and_judge_request(self) -> None:
        kept_answers.write(self.path, self.header, self.answers)
        self.host.files[str(nogpu.NO_GPU_PATH)] = "fictional marker"
        self.assert_stage_refusal(self._rehearse(), "preconditions", "no-GPU marker", "on the GPU box")
        del self.host.files[str(nogpu.NO_GPU_PATH)]
        site_document = self.host.files[str(SITE_PATH)]
        malformed_site = "["
        self.host.files[str(SITE_PATH)] = malformed_site
        self.assert_stage_refusal(
            self._rehearse(), "preconditions", "site file cannot be loaded", site.load_site_text(malformed_site).errors[0].fix,
        )
        self.host.files[str(SITE_PATH)] = site_document
        self.host.instant = datetime(2099, 1, 5, 18, tzinfo=UTC)
        self.assert_stage_refusal(self._rehearse(), "preconditions", "outside the quiet window", "add --force")
        self.assertEqual(self.host.calls, [READER] * 3)
        self.host.commands[PS] = completed(PS, returncode=19, stdout=ps_output(), stderr=DIAGNOSTIC)
        self.assert_stage_refusal(self._rehearse("--force"), "preconditions", "generator target is unavailable", "logs")
        self.assertEqual(self.host.calls, [READER] * 4 + [PS])
        self.assertEqual(self.host.lock_events, [])

    def test_lock_refusal_hides_the_diagnostic_and_prevents_pin_lookup(self) -> None:
        kept_answers.write(self.path, self.header, self.answers)
        self.host.lock_error = PermissionError(DIAGNOSTIC)
        self.assert_stage_refusal(self._rehearse(), "preconditions", "engine lock cannot be claimed", "Repair access")
        self.assertEqual(self.host.calls, [READER, PS])
        self.assertEqual(self.host.lock_events, [("take", backuplock.ENGINE_LOCK.path)])

    def test_pin_named_judge_and_snapshot_refusals_release_the_lock(self) -> None:
        kept_answers.write(self.path, self.header, self.answers)
        for cause in ("pin lookup", "named judge", "snapshot"):
            with self.subTest(cause=cause):
                self.host = EngineHost()
                if cause == "pin lookup":
                    running = self.host.commands[INSPECT].stdout
                    self.host.commands[INSPECT] = completed(INSPECT, returncode=31, stdout=running, stderr=DIAGNOSTIC)
                    result = self._rehearse()
                    detail, fix = "generator container inspection exited 31", "apply"
                elif cause == "named judge":
                    intended = "example/fictional-other-judge"
                    result = self._invoke("--rehearsal", "--judge", intended)
                    detail, fix = f"--judge names {intended}, but the running repository is {self.host.pin.repo}", f"--judge {self.host.pin.repo}"
                else:
                    self.host.files[str(self.host.snapshot)] = json.dumps({**SNAPSHOT, "top_k": DIAGNOSTIC})
                    result = self._rehearse()
                    detail, fix = "missing or invalid", "models pull"
                self.assert_stage_refusal(result, "preconditions", detail, fix)
                self.assertEqual(self.host.calls, [READER, PS, LOCATE, INSPECT])
                self.assert_lock_released()

    def test_the_answering_generator_is_admitted_only_in_rehearsal(self) -> None:
        self.header = replace(self.header, generator_repo=self.host.pin.repo, generator_revision=self.host.pin.revision)
        self._recorded_source()
        source_reply = self.host.source_reply
        self.assert_stage_refusal(
            self._grade_for_record(), "preconditions", "running judge is the generator that wrote these answers", "Serve a different judge pin",
        )
        self.assertEqual(self.host.calls, [READER, PS, LOCATE, INSPECT])
        self.assert_lock_released()

        self.host = EngineHost()
        self.host.source_reply = source_reply
        self.host.replies.extend((_reply(1), _reply(3)))
        code, stdout, stderr = self._rehearse()
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("rehearsal with the answering generator as judge", stdout)
        self.assertNotIn(WRITER, self.host.calls)
        self.conditions.assert_not_called()
        self.assert_lock_released()

    def test_self_agreement_refuses_a_different_generator_revision_and_releases_the_lock(self) -> None:
        self.header = replace(self.header, generator_repo=self.host.pin.repo)
        self.assertNotEqual(self.header.generator_revision, self.host.pin.revision)
        kept_answers.write(self.path, self.header, self.answers)

        result = self._rehearse("--self-agreement", self_agreement.SHIPPED, "--seed", "23")

        self.assert_stage_refusal(
            result, "preconditions", "the running judge is not the generator that wrote these answers",
            "Apply the checkout that pins the answering generator",
        )
        self.assertIn("remove --self-agreement and --seed", result[1])
        self.assertEqual(self.host.requests, [])
        self.assertNotIn(WRITER, self.host.calls)
        self.assert_lock_released()

    def test_provenance_and_writer_probe_must_succeed_before_grading(self) -> None:
        self._recorded_source()
        source_reply = self.host.source_reply
        commit = tuple(git_argv(self.checkout, "rev-parse", "HEAD"))
        self.host.files[str(self.checkout / ".git")] = "fictional marker"
        self.host.commands[commit] = completed(commit, returncode=17, stdout="90" * 20, stderr=DIAGNOSTIC)
        self.assert_stage_refusal(self._grade_for_record(), "preconditions", "git provenance could not be read", "as the checkout owner")
        self.assertEqual(self.host.calls, [READER, PS, LOCATE, INSPECT, commit])
        self.assert_lock_released()

        for installed in (False, True):
            with self.subTest(installed=installed), command_form(installed):
                self.host = EngineHost()
                self.host.source_reply = source_reply
                self.host.probe_exit = 29
                result = self._grade_for_record()
                self.assert_stage_refusal(result, "preconditions", "eval writer failed: exit 29", "logs")
                row = next(line for line in result[1].splitlines() if line.startswith("preconditions: refuse"))
                read = row.partition(" Fix: ")[2]
                assert_logs_fix(self, read, ("postgres",), PRODUCTION_STACK)
                self.assertEqual(self.host.calls, [READER, PS, LOCATE, INSPECT, WRITER])
                self.assertEqual(self.host.statements[-1], (WRITER, "SELECT 1;\n"))
                self.conditions.assert_not_called()
                self.assert_lock_released()

    def test_rehearsal_uses_the_snapshot_on_retry_and_writes_nothing(self) -> None:
        inline = self.answers
        self._append_closing_block()
        pin = kept_answers.write(self.path, self.header, self.answers)
        original = self.path.read_bytes()
        self.host.replies.extend((
            completed(REQUEST, stdout=engine_output(None, finish_reason="length")), _reply(0), _reply(2),
        ))
        files_before = self.host.files.copy()
        with patch.object(self.host, "write_text", wraps=self.host.write_text) as write, patch.object(self.host, "unlink") as unlink:
            code, stdout, stderr = self._rehearse()
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn(f"{pin.lines} lines, SHA-256 {pin.sha256}, answering generator {self.header.generator_repo}@{self.header.generator_revision}", stdout)
        self.assertEqual([line for line in stdout.splitlines() if " repeat " in line], [
            f"{self.answers[0].case_id} repeat {self.answers[0].repeat} score 0",
            f"{self.answers[1].case_id} repeat {self.answers[1].repeat} score 2",
        ])
        self.assertEqual(stdout.splitlines().count("verdict pass"), 1)
        self.assertEqual(stdout.splitlines()[-3:], [
            "record: ok — skipped for rehearsal",
            "source run unrecorded: its definition is unverified, so no paired figure is printed",
            "verdict pass",
        ])
        greedy, retry, last = self.host.requests
        prompt = judge.PROMPT_REGISTRY[self.header.judge_prompt]
        for answer, request in zip(inline, (greedy, last), strict=True):
            self.assertEqual(request["model"], self.host.pin.serve.served_name)
            self.assertEqual(request["messages"], [
                {"role": "system", "content": prompt.system}, {"role": "user", "content": prompt.user_template.format(
                    question=answer.question, reference=answer.reference, candidate=answer.answer,
                )},
            ])
        self.assertEqual(retry, {
            **greedy, **SNAPSHOT, "min_p": sampling.THINKING_SAMPLING["min_p"], "seed": sampling.DEFAULT_SEED,
        })
        self.assertIn("source run unrecorded, admitted for rehearsal", stdout)
        self.assertIn("record: ok — skipped for rehearsal", stdout)
        self.assertEqual(self.host.calls, [READER, PS, LOCATE, INSPECT, REQUEST, REQUEST, REQUEST])
        self.assertEqual(self.host.files, files_before)
        self.assertEqual(self.path.read_bytes(), original)
        write.assert_not_called()
        unlink.assert_not_called()
        self.conditions.assert_not_called()
        self.assert_lock_released()

    def test_deadline_discards_the_last_grading_even_when_both_replies_are_valid(self) -> None:
        self._recorded_source()
        self.host.replies.extend((_reply(1), _reply(0)))
        deadline = window.window_judgement(START, self.host.zone).end
        self.host.finish_at[2] = deadline

        result = self._rehearse()

        self.assert_stage_refusal(result, "grade", f"evaluation window ended at {deadline.isoformat()}", "next quiet window")
        _, stdout, stderr = result
        self.assertEqual(stderr, "")
        self.assertEqual(stdout.splitlines().count("verdict FAIL"), 1)
        self.assertIn("paired 1", stdout.splitlines())
        self.assertIn("answering judge agreed 1, graded higher 0, graded lower 0", stdout)
        self.assertNotIn(self.answers[1].case_id, stdout)
        self.assertEqual(self.host.calls[-2:], [REQUEST, REQUEST])
        self.assert_lock_released()

    def test_deadline_also_checks_before_the_first_request(self) -> None:
        kept_answers.write(self.path, self.header, self.answers)
        deadline = window.window_judgement(START, self.host.zone).end
        with patch.object(self.host, "now", side_effect=(START, START, START, deadline, deadline)):
            result = self._rehearse()
        self.assert_stage_refusal(result, "grade", "after 0 of 2 grading attempts", "next quiet window")
        self.assertEqual(self.host.calls, [READER, PS, LOCATE, INSPECT])
        self.assert_lock_released()

    def test_failed_grading_and_header_only_file_fail_completeness(self) -> None:
        self._recorded_source()
        self.host.replies.extend((_reply(0), completed(REQUEST, returncode=1, stderr=DIAGNOSTIC)))
        result = self._rehearse()
        self.assert_stage_refusal(result, "grade", "graded 1 of 2 answers, failed 1", "Check the judge's grading failures")
        self.assertIn(f"{self.answers[1].case_id} repeat {self.answers[1].repeat} failed request-failed", result[1])
        self.assertIn("cross-judge only 1", result[1])
        self.assertTrue(result[1].endswith("verdict FAIL\n"))
        self.assert_lock_released()

        self.host = EngineHost()
        self.path.unlink()
        kept_answers.write(self.path, self.header, ())
        result = self._rehearse()
        self.assert_stage_refusal(result, "grade", "the kept file has no answers", "Use a kept file with answers")
        self.assertTrue(result[1].endswith("verdict FAIL\n"))
        self.assertEqual(self.host.calls, [READER, PS, LOCATE, INSPECT])
        self.assert_lock_released()

    def test_recorded_grades_write_run_and_results_once_with_both_pins(self) -> None:
        self.header = replace(self.header, generator_repo=self.host.pin.repo)
        pin = self._recorded_source()
        source = fixture.source_document(self.answers, pin)
        sha = "90" * 20
        commit = tuple(git_argv(self.checkout, "rev-parse", "HEAD"))
        status = tuple(git_argv(self.checkout, "status", "--porcelain"))
        self.host.files[str(self.checkout / ".git")] = "fictional marker"
        self.host.commands[commit] = completed(commit, stdout=sha + "\n")
        self.host.commands[status] = completed(status, stdout=" M fictional-file\n")
        self.host.replies.extend((_reply(0), _reply(3)))

        with patch.object(record, "write_rows", wraps=record.write_rows) as write:
            code, stdout, stderr = self._grade_for_record("--force")

        self.assertEqual((code, stderr), (0, ""))
        self.assertTrue(stdout.endswith("verdict pass\n"))
        self.assertIn(cross_judge.DEFINITION_ID, stdout.splitlines())
        self.assertIn(f"paired {len(self.answers)}", stdout.splitlines())
        self.conditions.assert_called_once_with(START, START)
        write.assert_called_once()
        host, rendered, run, rows = write.call_args.args
        self.assertIs(host, self.host)
        self.assertEqual(rendered, RENDERED)
        self.assertEqual(UUID(run.run_id).version, 4)
        self.assertNotEqual(run.run_id, fixture.RUN)
        self.assertEqual(asdict(run), {
            "run_id": run.run_id, "started_at": START, "finished_at": START, "product_version": __version__,
            "corpus_lockfile": source["corpus_lockfile"], "eval_set_version": source["eval_set_version"],
            "hardware_profile": self.host.profile_name, "stack": source["stack"], "generation_id": source["generation_id"],
            "kind": cross_judge.KIND, "slice": cross_judge.SLICE, "repeats": source["repeats"], "git_sha": sha, "git_dirty": True,
            "set_digest": source["set_digest"], "verdict": "pass", "forced": True, "partial": False, "decision": None,
            "engine_in_flight_max": self.conditions.return_value.in_flight_max,
            "engine_preemptions": self.conditions.return_value.preemptions, "gated_cases": None,
            "kept_lines": None, "kept_sha256": None,
            "overrides": {cross_judge.OVERRIDE_KEY: {
                "definition": cross_judge.DEFINITION_ID, "source_run": fixture.RUN,
                "kept": {"lines": pin.lines, "sha256": pin.sha256}, "judge_prompt": self.header.judge_prompt,
                "judge": {"repo": self.host.pin.repo, "revision": self.host.pin.revision},
                "generator": {"repo": self.header.generator_repo, "revision": self.header.generator_revision},
                "retry_seed": sampling.DEFAULT_SEED,
            }},
        })
        self.assertEqual(rows, tuple(record.ResultRow(
            run_id=run.run_id, run_started_at=run.started_at, case_id=answer.case_id, repeat=answer.repeat,
            verdict="pass", metrics={}, judge={"prompt": self.header.judge_prompt, **json.loads(valid_content(score=score, reason=fixture.REASON))},
            provenance_ref=answer.message_id, latency_ms=None,
        ) for answer, score in zip(self.answers, (0, 3), strict=True)))
        self.assertEqual(self.host.calls, [READER, PS, LOCATE, INSPECT, commit, status, WRITER, REQUEST, REQUEST, WRITER])
        [(reader_role, _), (probe_role, probe), (writer_role, sql)] = self.host.statements
        self.assertEqual((reader_role, probe_role, writer_role, probe), (READER, WRITER, WRITER, "SELECT 1;\n"))
        self.assertEqual(sql.count("INSERT INTO eval_runs"), 1)
        self.assertEqual(sql.count("INSERT INTO eval_results"), len(self.answers))
        self.assertIn(fixture.REASON, sql)
        self.assert_lock_released()

    def test_premise_run_records_one_comparison_with_both_pins_and_the_words(self) -> None:
        name = cross_judge.PREMISE_SLICES[0]
        self._use_premise(name)
        pin = self._recorded_source(slice=name)
        commit = tuple(git_argv(self.checkout, "rev-parse", "HEAD"))
        status = tuple(git_argv(self.checkout, "status", "--porcelain"))
        self.host.files[str(self.checkout / ".git")] = "fictional marker"
        self.host.commands[commit] = completed(commit, stdout="90" * 20 + "\n")
        self.host.commands[status] = completed(status)
        words = fixture._words()
        replies = (words[0], words[-1])
        self.host.replies.extend(map(_premise_reply, replies))
        with (
            patch.object(record, "write_rows", wraps=record.write_rows) as write,
            patch.object(cross_judge, "premise_lines", wraps=cross_judge.premise_lines) as render,
        ):
            code, stdout, stderr = self._grade_for_record()

        self.assertEqual((code, stderr), (0, ""), stdout + stderr)
        self.assertTrue(stdout.endswith("verdict pass\n"))
        self.assertIn(cross_judge.PREMISE_DEFINITION_ID, stdout.splitlines())
        self.assertNotIn(cross_judge.DEFINITION_ID, stdout.splitlines())
        self.assertIn("same word 1", stdout.splitlines())
        self.assertEqual([line for line in stdout.splitlines() if " repeat " in line], [
            f"{answer.case_id} repeat {answer.repeat} premise {word}"
            for answer, word in zip(self.answers, replies, strict=True)
        ])
        self.assertEqual(len(self.host.requests), len(self.answers))
        for request in self.host.requests:
            messages = request["messages"]
            assert isinstance(messages, list)
            self.assertEqual(messages[0], {"role": "system", "content": PREMISE_CORRECTION_PROMPT.system})
        render.assert_called_once()
        self.assert_no_kept_text(repr(render.call_args.args[0]))
        write.assert_called_once()
        _, _, run, rows = write.call_args.args
        self.assertEqual((run.kind, run.slice, run.verdict), (cross_judge.KIND, name, "pass"))
        self.assertEqual(run.overrides, {cross_judge.OVERRIDE_KEY: {
            "definition": cross_judge.PREMISE_DEFINITION_ID, "source_run": fixture.RUN,
            "kept": {"lines": pin.lines, "sha256": pin.sha256}, "judge_prompt": self.header.judge_prompt,
            "judge": {"repo": self.host.pin.repo, "revision": self.host.pin.revision},
            "generator": {"repo": self.header.generator_repo, "revision": self.header.generator_revision},
            "retry_seed": sampling.DEFAULT_SEED,
        }})
        self.assert_no_kept_text(repr(run))
        for row, answer, word in zip(rows, self.answers, replies, strict=True):
            self.assertEqual((row.run_id, row.case_id, row.repeat), (run.run_id, answer.case_id, answer.repeat))
            self.assertEqual(row.judge, {"prompt": self.header.judge_prompt, "premise": word, "reason": fixture.REASON})
            self.assert_no_kept_text(repr(row))
        sql = self.host.statements[-1][1]
        self.assertEqual(sql.count("INSERT INTO eval_runs"), 1)
        self.assertEqual(sql.count("INSERT INTO eval_results"), len(self.answers))
        self.assert_lock_released()

    def test_premise_self_grade_refuses_but_rehearsal_reads_the_words_without_writing(self) -> None:
        self._serve_answering_generator()
        self._use_premise(cross_judge.PREMISE_SLICES[1])
        self._recorded_source(slice=self.header.slice)
        self.assert_stage_refusal(
            self._grade_for_record(), "preconditions", "running judge is the generator that wrote these answers",
            "Serve a different judge pin",
        )
        self.assertEqual(self.host.calls, [READER, PS, LOCATE, INSPECT])
        self.assert_lock_released()
        source_reply = self.host.source_reply
        self.host = EngineHost()
        self.host.source_reply = source_reply
        self.host.replies.extend(_premise_reply(str(answer.judge["premise"])) for answer in self.answers)
        code, stdout, stderr = self._rehearse()
        self.assertEqual((code, stderr), (0, ""), stdout + stderr)
        self.assertIn("rehearsal with the answering generator as judge", stdout)
        self.assertIn("record: ok — skipped for rehearsal", stdout)
        self.assertIn(cross_judge.PREMISE_DEFINITION_ID, stdout.splitlines())
        self.assertIn(f"same word {len(self.answers)}", stdout.splitlines())
        self.assertNotIn(WRITER, self.host.calls)
        self.conditions.assert_not_called()
        self.assertTrue(self.path.exists())
        self.assert_lock_released()

    def test_close_checks_the_premise_pin_and_removes_the_file_before_the_engine(self) -> None:
        self._use_premise(cross_judge.PREMISE_SLICES[1])
        pin = self._recorded_source(slice=self.header.slice)
        original = self.path.read_bytes()
        self.path.write_bytes(original.replace(b"\n", b"\r\n"))
        self.assert_stage_refusal(self._invoke("--close"), "read", "does not match the recorded pin", "original kept file")
        self.assertTrue(self.path.exists())
        self.path.write_bytes(original)
        code, stdout, stderr = self._invoke("--close")
        self.assertEqual((code, stderr), (0, ""), stdout + stderr)
        self.assertIn(f"removed kept file ({pin.lines} lines, SHA-256 {pin.sha256})", stdout)
        self.assertFalse(self.path.exists())
        self.assertEqual(self.host.calls, [READER, READER])
        self.assertEqual(self.host.lock_events, [])

    def test_partial_run_records_only_gradings_completed_before_the_deadline(self) -> None:
        self._recorded_source()
        self.host.replies.extend((_reply(1), _reply(0)))
        deadline = window.window_judgement(START, self.host.zone).end
        self.host.finish_at[2] = deadline

        with patch.object(record, "write_rows", wraps=record.write_rows) as write:
            result = self._grade_for_record()

        self.assert_stage_refusal(result, "grade", "evaluation window ended", "next quiet window")
        self.assertIn("partial run", result[1])
        self.assertIn("paired 1", result[1].splitlines())
        self.assertTrue(result[1].endswith("verdict FAIL\n"))
        self.conditions.assert_called_once_with(START, deadline)
        write.assert_called_once()
        _, _, run, (row,) = write.call_args.args
        self.assertEqual((run.verdict, run.partial, run.finished_at), ("fail", True, deadline))
        self.assertEqual((row.case_id, row.repeat, row.verdict), (self.answers[0].case_id, self.answers[0].repeat, "pass"))
        self.assertNotIn(self.answers[1].case_id, result[1] + self.host.statements[-1][1])
        self.assert_lock_released()

    def test_self_agreement_decodings_send_the_held_sets_and_record_one_run(self) -> None:
        inline = self.answers
        self._append_closing_block()
        seed = 23
        for decoding, first_seed, retry_seed in (
            (self_agreement.SHIPPED, None, seed), (self_agreement.SAMPLED, seed, seed + 1),
        ):
            with self.subTest(decoding=decoding):
                self.path.unlink(missing_ok=True)
                self._serve_answering_generator()
                pin = self._recorded_source()
                self.host.replies.extend((completed(REQUEST, stdout=engine_output(None, finish_reason="length")), _reply(0), _reply(1)))

                code, stdout, stderr = self._grade_for_record("--self-agreement", decoding, "--seed", str(seed))

                self.assertEqual((code, stderr), (0, ""), stdout + stderr)
                self.assertIn(f"{decoding}, seed {seed}, retry seed {retry_seed}", stdout)
                self.assert_lock_released()
                fields = set(sampling.THINKING_SAMPLING) | {"seed"}
                prompt = judge.PROMPT_REGISTRY[self.header.judge_prompt]
                for request, request_seed, answer in zip(
                    self.host.requests, (first_seed, retry_seed, first_seed), (inline[0], inline[0], inline[1]), strict=True,
                ):
                    expected = {"temperature": 0} if request_seed is None else {**sampling.THINKING_SAMPLING, "seed": request_seed}
                    self.assertEqual({key: request[key] for key in fields if key in request}, expected)
                    self.assertEqual(request["messages"], [
                        {"role": "system", "content": prompt.system}, {"role": "user", "content": prompt.user_template.format(
                            question=answer.question, reference=answer.reference, candidate=answer.answer,
                        )},
                    ])

                probe, (writer, sql) = [entry for entry in self.host.statements if entry[0] == WRITER]
                self.assertEqual(probe, (WRITER, "SELECT 1;\n"))
                self.assertIn("--single-transaction", writer)
                self.assertEqual(sql.count("INSERT INTO eval_runs"), 1)
                self.assertEqual(sql.count("INSERT INTO eval_results"), len(self.answers))
                values = _psql_values(sql)
                self.assertEqual(values["kind"], self_agreement.KIND)
                self.assertEqual(json.loads(values["overrides"]), {self_agreement.OVERRIDE_KEY: {
                    "definition": self_agreement.DEFINITION_ID,
                    "source_run": self.header.run_id,
                    "kept": {"lines": pin.lines, "sha256": pin.sha256},
                    "judge_prompt": self.header.judge_prompt,
                    "judge": {"repo": self.host.pin.repo, "revision": self.host.pin.revision},
                    "decoding": decoding, "seed": seed, "retry_seed": retry_seed,
                }})
                gradings = {
                    (values[f"result_{index}_case_id"], int(values[f"result_{index}_repeat"])):
                    json.loads(values[f"result_{index}_judge"])
                    for index in range(len(self.answers))
                }
                first, second = self.answers
                self.assertEqual(gradings[first.case_id, first.repeat]["retry_seed"], retry_seed)
                self.assertNotIn("retry_seed", gradings[second.case_id, second.repeat])

                lines = stdout.splitlines()
                recorded = next(index for index, line in enumerate(lines) if line.startswith("record: ok"))
                self.assertEqual(lines[recorded + 1:], [
                    self_agreement.DEFINITION_ID,
                    "paired 2",
                    "grading failures (recorded only 0, regraded only 0, both 0)",
                    "same side of M18's cut 50.0% (1/2)",
                    "exact agreement 0",
                    "quadratic-weighted κ 0.286",
                    "recorded gradings retried 0",
                    "verdict pass",
                ])
                self.assertNotIn(cross_judge.DEFINITION_ID, lines)

    def test_self_agreement_rehearsal_reads_an_unrecorded_source_and_writes_nothing(self) -> None:
        self._serve_answering_generator()
        kept_answers.write(self.path, self.header, self.answers)
        original = self.path.read_bytes()
        files = self.host.files.copy()
        self.host.replies.extend((_reply(1), _reply(3)))

        code, stdout, stderr = self._rehearse("--self-agreement", self_agreement.SAMPLED, "--seed", "23")

        self.assertEqual((code, stderr), (0, ""), stdout + stderr)
        self.assertIn("source run unrecorded, admitted for rehearsal", stdout)
        self.assertEqual(stdout.splitlines()[-3:], [
            "record: ok — skipped for rehearsal",
            "source run unrecorded: its definition is unverified, so no paired figure is printed",
            "verdict pass",
        ])
        self.assertEqual([argv for argv, _ in self.host.statements], [READER])
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.host.files, files)
        self.assert_lock_released()

    def test_partial_self_agreement_excludes_recorded_retries_beyond_the_deadline(self) -> None:
        self._serve_answering_generator()
        self.answers = tuple(
            replace(answer, judge={**answer.judge, "retry_seed": sampling.DEFAULT_SEED})
            for answer in (*self.answers, _answer_with_sentinels(933, 1, 2))
        )
        self._recorded_source()
        self.host.replies.extend((_reply(0), _reply(3)))
        deadline = window.window_judgement(START, self.host.zone).end
        self.host.finish_at[2] = deadline

        result = self._grade_for_record("--self-agreement", self_agreement.SHIPPED, "--seed", "23")

        self.assert_stage_refusal(result, "grade", "after 1 of 3 regrade attempts", "Start the regrade at the next quiet window")
        _, stdout, stderr = result
        self.assertEqual(stderr, "")
        self.assertIn("partial run", stdout)
        self.assertIn("paired 1", stdout.splitlines())
        self.assertIn("recorded gradings retried 1", stdout.splitlines())
        self.assertTrue(stdout.endswith("verdict FAIL\n"))
        self.assertEqual(len(self.host.requests), 2)
        _, (_, sql) = [entry for entry in self.host.statements if entry[0] == WRITER]
        values = _psql_values(sql)
        self.assertEqual(values["partial"], "true")
        self.assertEqual(values["kind"], self_agreement.KIND)
        self.assertEqual(sql.count("INSERT INTO eval_results"), 1)
        self.assertEqual(values["result_0_case_id"], self.answers[0].case_id)
        for answer in self.answers[1:]:
            self.assertNotIn(answer.case_id, stdout + sql)
        self.assert_lock_released()

    def test_failed_gradings_record_a_failure_without_untrusted_diagnostics(self) -> None:
        self._recorded_source()
        self.host.replies.extend((_reply(1), completed(REQUEST, stdout=engine_output(None, finish_reason=self.answers[1].answer))))
        with patch.object(record, "write_rows", wraps=record.write_rows) as write:
            result = self._grade_for_record()
        self.assert_stage_refusal(result, "grade", "failed 1", "Check the judge's grading failures")
        write.assert_called_once()
        _, _, run, (_, bad) = write.call_args.args
        self.assertEqual((run.verdict, run.partial), ("fail", False))
        self.assertEqual((bad.verdict, bad.metrics, bad.judge["failed"]), ("fail", {}, "finish-reason"))
        sql = self.host.statements[-1][1]
        name = "result_0_judge"
        wire = next(line for line in sql.splitlines() if line.startswith(f"\\set {name} "))
        self.assertEqual(json.loads(read_psql_set(wire, name)), bad.judge)
        self.assert_lock_released()

    def test_record_write_refusal_turns_complete_grading_into_a_failed_command(self) -> None:
        self._recorded_source()
        self.host.replies.extend((_reply(0), _reply(3)))
        self.host.write_exit = 23
        result = self._grade_for_record()
        self.assert_stage_refusal(result, "record", "eval writer failed: exit 23", "logs")
        self.assertIn("grade: ok", result[1])
        self.assertTrue(result[1].endswith("verdict FAIL\n"))
        self.assert_lock_released()

    def test_kept_text_stays_out_of_record_and_reading_representations(self) -> None:
        self.assertEqual(len(set(self.text_sentinels)), len(self.text_sentinels))
        for mode in ("recorded", "rehearsal", "write refusal"):
            with self.subTest(mode=mode):
                self.host = EngineHost()
                self.path.unlink(missing_ok=True)
                self._recorded_source()
                kept_text = self.path.read_text(encoding="utf-8")
                for sentinel in self.text_sentinels:
                    self.assertIn(sentinel, kept_text)
                self.host.replies.extend((_reply(1), _reply(2)))
                if mode == "write refusal":
                    self.host.write_exit = 23

                with (
                    patch.object(cross_judge, "hold_source_run", wraps=cross_judge.hold_source_run) as hold,
                    patch.object(cross_judge, "lines", wraps=cross_judge.lines) as render,
                    patch.object(record, "write_rows", wraps=record.write_rows) as write,
                ):
                    result = self._rehearse() if mode == "rehearsal" else self._grade_for_record()

                hold.assert_called_once()
                render.assert_called_once()
                source, reading = hold.call_args.args[0], render.call_args.args[0]
                self.assertIsInstance(source, cross_judge.SourceRun)
                self.assertIsInstance(reading, cross_judge.Reading)
                self.assert_no_kept_text(repr(source))
                self.assert_no_kept_text(repr(reading))
                if mode == "write refusal":
                    self.assert_stage_refusal(result, "record", "eval writer failed: exit 23", "logs")
                else:
                    self.assertEqual((result[0], result[2]), (0, ""))
                if mode == "rehearsal":
                    write.assert_not_called()
                    self.assertNotIn(WRITER, self.host.calls)
                else:
                    write.assert_called_once()
                    _, _, run, rows = write.call_args.args
                    self.assertIsInstance(run, record.RunRow)
                    self.assert_no_kept_text(repr(run))
                    self.assertEqual(len(rows), len(self.answers))
                    for row in rows:
                        self.assertIsInstance(row, record.ResultRow)
                        self.assert_no_kept_text(repr(row))

    def test_close_unlinks_the_resolved_file_and_a_second_close_reads_already_absent(self) -> None:
        older = f"{research_qa_slice.RUN_KEY}@{research_qa_slice.FIRST_STRIPPED_DEFINITION_NUMBER - 1}"
        pin = self._recorded_source(research_definition_id=older)
        count = json.loads(self.host.source_reply.stdout)["cross_judge_count"]
        alias = self.path.with_name("fictional-kept-alias.jsonl")
        alias.symlink_to(self.path)
        with (
            patch.object(kept_answers, "read", wraps=kept_answers.read) as read,
            patch.object(self.host, "unlink", wraps=self.host.unlink) as unlink,
            patch.object(window, "window_judgement", wraps=window.window_judgement) as judgement,
        ):
            code, stdout, stderr = self._invoke("--close", path=alias)
            self.assertEqual((code, stderr), (0, ""))
            self.assertEqual([line.partition(" — ")[0] for line in stdout.splitlines()], ["kept: ok", "read: ok", "close: ok"])
            self.assertIn(f"removed kept file ({pin.lines} lines, SHA-256 {pin.sha256}), {count} recorded cross-judge runs", stdout)
            self.assertFalse(self.path.exists())
            self.assertTrue(alias.is_symlink())
            self.assertEqual(self._invoke("--close", path=alias), (0, "kept: ok — already absent\n", ""))

        read.assert_called_once_with(self.path.resolve())
        unlink.assert_called_once_with(self.path.resolve())
        judgement.assert_not_called()
        self.assertEqual(self.host.calls, [READER])
        self.assertEqual(self.host.lock_events, [])
        self.conditions.assert_not_called()

    def test_close_refuses_a_different_recorded_pin_and_leaves_the_file(self) -> None:
        other_pin = kept_answers.pin(b"fictional different kept file\n")
        older = f"{research_qa_slice.RUN_KEY}@{research_qa_slice.FIRST_STRIPPED_DEFINITION_NUMBER - 1}"
        self._recorded_source(kept_sha256=other_pin.sha256, research_definition_id=older)
        original = self.path.read_bytes()
        for flags in ((), ("--rehearsal",)):
            with self.subTest(flags=flags):
                result = self._invoke("--close", *flags)
                self.assert_stage_refusal(result, "read", "does not match the recorded pin", "original kept file")
                self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.host.calls, [READER, READER])
        self.assertEqual(self.host.lock_events, [])

    def test_close_refuses_a_checkout_path_before_reading_even_when_absent(self) -> None:
        checkout = self.path.parent / "fictional-other-checkout"
        checkout.mkdir()
        self.host.files[str(checkout / ".git")] = "fictional marker"
        protected = checkout / self.path.name
        kept_answers.write(protected, self.header, self.answers)
        with patch.object(kept_answers, "read", wraps=kept_answers.read) as read:
            self.assert_stage_refusal(self._invoke("--close", path=protected), "kept", "inside a checkout", "outside backup roots")
            self.assertTrue(protected.exists())
            protected.unlink()
            self.assert_stage_refusal(self._invoke("--close", path=protected), "kept", "inside a checkout", "outside backup roots")
        read.assert_not_called()
        self.assertEqual(self.host.calls, [])
        self.assertEqual(self.host.lock_events, [])

    def test_close_in_rehearsal_admits_an_unrecorded_or_unpinned_run(self) -> None:
        for recorded, detail in ((False, "source run unrecorded"), (True, "source run has no recorded kept pin")):
            with self.subTest(recorded=recorded):
                self.host = EngineHost()
                kept_answers.write(self.path, self.header, self.answers)
                if recorded:
                    self.host.source_reply = completed(READER, stdout=json.dumps(fixture.source_document(self.answers, None)) + "\n")
                code, stdout, stderr = self._invoke("--close", "--rehearsal")
                self.assertEqual((code, stderr), (0, ""))
                self.assertIn(f"{detail}, admitted for rehearsal", stdout)
                self.assertIn("close: ok — removed kept file", stdout)
                self.assertFalse(self.path.exists())
                self.assertEqual(self.host.calls, [READER])
                self.assertEqual(self.host.lock_events, [])
        self.conditions.assert_not_called()

    def test_close_leaves_a_file_that_replaced_the_one_read(self) -> None:
        self._recorded_source()
        replacement = self.path.with_name("fictional-new-kept-file.jsonl")
        contents = b"Fictional unverified replacement.\n"
        replacement.write_bytes(contents)
        read_source = cross_judge.read_source_run

        def replace_after_read(host: Host, rendered_dir: PathLike, run_id: str) -> cross_judge.SourceRun | report.Problem | None:
            source = read_source(host, rendered_dir, run_id)
            replacement.replace(self.path)
            return source

        with patch.object(cross_judge, "read_source_run", side_effect=replace_after_read):
            self.assert_stage_refusal(self._invoke("--close"), "close", "kept file changed", "Verify the kept path and retry")
        self.assertEqual(self.path.read_bytes(), contents)
        self.assertEqual(self.host.calls, [READER])
        self.assertEqual(self.host.lock_events, [])

    def make_home_run(self) -> None:
        self.assertIsNone(self.home.prepare(self.host, self.checkout))
        self.assertIsNone(self.run_paths.create())

    def make_packet(self, digest: str) -> Path:
        packets = self.run_paths.packets
        packets.mkdir(mode=0o700, exist_ok=True)
        packet = packets / digest
        packet.mkdir(mode=0o700)
        (packet / kepthome.PAGE).write_text(self.answers[0].question)
        manifest = packet / kepthome.MANIFEST
        manifest.write_text("fictional manifest")
        return manifest

    def test_home_and_file_grade_and_regrade_the_same_bytes_with_identical_rows_and_record(self) -> None:
        self.make_home_run()
        original = self.header
        for decoding in (None, *self_agreement.DECODINGS):
            with self.subTest(decoding=decoding):
                self.header = original
                self.host = EngineHost()
                flags: tuple[str, ...] = ()
                if decoding is not None:
                    self._serve_answering_generator()
                    flags = ("--self-agreement", decoding, "--seed", str(self_agreement.seed_range(decoding).start))
                self.path.unlink(missing_ok=True)
                self._recorded_source()
                home_file = self.run_paths.answers
                home_file.unlink(missing_ok=True)
                home_file.write_bytes(self.path.read_bytes())
                home_file.chmod(0o600)
                path_host = self.host
                calls = []
                for home in (False, True):
                    if home:
                        self.host = EngineHost(snapshot=sampling.THINKING_SAMPLING) if decoding else EngineHost()
                        self.host.source_reply = path_host.source_reply
                    self.host.replies.extend((_reply(0), _reply(3)))
                    with (
                        patch.object(cross_judge_command, "uuid4", return_value=UUID(int=45)),
                        patch.object(record, "write_rows", wraps=record.write_rows) as write,
                        patch.object(kept_answers, "read", wraps=kept_answers.read) as read,
                        patch.object(kepthome.Run, "lock", side_effect=AssertionError("grading took the run lock")),
                    ):
                        result = self._invoke("--judge", self.host.pin.repo, *flags, home=home)
                    self.assertEqual((result[0], result[2]), (0, ""), result)
                    read.assert_called_once_with(home_file if home else self.path)
                    write.assert_called_once()
                    calls.append((result, write.call_args.args[2:], self.host.statements))
                    self.assert_lock_released()
                self.assertEqual(calls[0], calls[1])
                self.assertEqual(self.path.read_bytes(), home_file.read_bytes())

    def test_missing_home_answers_refuse_grading_without_creating_or_changing_anything(self) -> None:
        seed = self_agreement.seed_range(self_agreement.SHIPPED).start
        for state in ("missing home", "missing run", "missing file"):
            if state == "missing run":
                self.assertIsNone(self.home.prepare(self.host, self.checkout))
            if state == "missing file":
                self.make_home_run()
                self.make_packet("a" * 64)
            for flags in ((), ("--self-agreement", self_agreement.SHIPPED, "--seed", str(seed))):
                with self.subTest(state=state, flags=flags):
                    before = self.snapshot_home()
                    result = self._invoke("--judge", self.host.pin.repo, *flags, home=True)
                    self.assert_stage_refusal(result, "kept", "no kept answers", "eval run --slice")
                    self.assertIn("--keep", result[1])
                    self.assertNotIn("<file>", result[1])
                    self.assertEqual(self.snapshot_home(), before)
        self.assertEqual((self.host.calls, self.host.lock_events), ([], []))

    def snapshot_home(self) -> dict[Path, bytes | None]:
        state = self.home.path.parent
        return {p: p.read_bytes() if p.is_file() else None for p in state.rglob("*")}

    def test_home_checks_the_run_id_privilege_and_directories_before_the_file(self) -> None:
        self.make_home_run()
        self._recorded_source()
        self.path.rename(self.run_paths.answers)
        with patch.object(kept_answers, "read") as read:
            for bad in ("../" + fixture.RUN, "FICTIONAL_UNSAFE_RUN"):
                result = self._invoke("--close", run_id=bad, home=True)
                self.assert_stage_refusal(result, "kept", "invalid run id", "UUID")
                self.assertNotIn(bad, result[1] + result[2])
            self.host.euid = 123
            self.assert_stage_refusal(self._invoke("--close", home=True), "kept", "root", "sudo")
            self.host.euid = 0
            for path in (self.home.path.parent, self.home.path, self.run_paths.directory):
                mode = path.stat().st_mode & 0o777
                path.chmod(mode ^ 0o040)
                with self.subTest(level=path.name):
                    self.assert_stage_refusal(self._invoke("--close", home=True), "kept", "directory", "administrator")
                    self.assert_stage_refusal(self._invoke("--judge", self.host.pin.repo, home=True), "kept", "directory", "administrator")
                path.chmod(mode)
            self.run_paths.answers.chmod(0o640)
            self.assert_stage_refusal(self._invoke("--close", home=True), "kept", "unsafe kept file", "administrator")
            read.assert_not_called()
        self.assertTrue(self.run_paths.answers.exists())
        self.assertEqual(self.host.calls, [])

    def test_home_findings_are_counts_alone_for_grading_and_close(self) -> None:
        self.make_home_run()
        self.run_paths.answers.write_text(self.answers[0].question + "\n")
        self.run_paths.answers.chmod(0o600)
        count = len(kept_answers.read(self.run_paths.answers).findings)
        self.assertGreater(count, 0)
        for flags in (("--close",), ("--judge", self.host.pin.repo)):
            with self.subTest(flags=flags):
                result = self._invoke(*flags, home=True)
                self.assert_stage_refusal(result, "kept", f"findings: {count}", "administrator")
                self.assertEqual(result[2], "")
                self.assertTrue(self.run_paths.answers.exists())
        self.assertEqual(self.host.calls, [])

    def test_home_close_refuses_a_held_lock_then_sweeps_under_it_and_leaves_unrecorded_manifests(self) -> None:
        self.make_home_run()
        self._recorded_source()
        run = self.run_paths
        self.path.rename(run.answers)
        run.set_copy.mkdir(mode=0o700)
        version = run.set_copy / "eval-v77"
        version.mkdir(mode=0o700)
        (version / "private").write_text(self.answers[0].reference)
        digests = tuple(letter * 64 for letter in "abcd")
        graded, claimed, pending, unread = (self.make_packet(digest) for digest in digests)
        before = self.snapshot_home()
        with run.lock() as lock:
            self.assertEqual(lock, kepthome.Lock.TAKEN)
            result = self._invoke("--close", "--rehearsal", home=True)
            self.assert_stage_refusal(result, "kept", "held", f"eval cross-judge --close --rehearsal --run {fixture.RUN}")
            self.assertEqual(self.host.calls, [])
            self.assertEqual(self.snapshot_home(), before)

        def read_grade(host: Host, rendered_dir: PathLike, digest: str) -> object:
            with run.lock() as held:
                self.assertEqual(held, kepthome.Lock.HELD)
            self.assertFalse(run.answers.exists())
            return Mock(spec=panel_record.Sitting) if digest == digests[0] else None

        private = report.Problem(DIAGNOSTIC, str(run.answers))
        with (
            patch.object(panel_record, "read_sitting", side_effect=read_grade) as grades,
            patch.object(panel_claims, "read_sitting", side_effect=(None, Mock(spec=panel_claims.Sitting), None, private)) as claims,
        ):
            code, stdout, stderr = self._invoke("--close", home=True)
        self.assertEqual((code, stderr), (0, ""), stdout)
        for reader in (grades, claims):
            self.assertEqual(reader.call_args_list, [call(self.host, RENDERED, digest) for digest in digests])
        self.assertIn("close: ok", stdout)
        for count in ("sets removed 1", "pages removed 4", "manifests removed 2", "manifests left 2", "record reads failed 1"):
            self.assertIn(count, stdout)
        self.assertFalse(run.set_copy.exists())
        self.assertFalse(graded.parent.exists())
        self.assertFalse(claimed.parent.exists())
        for manifest in (pending, unread):
            self.assertEqual(list(manifest.parent.iterdir()), [manifest])
        with (
            patch.object(panel_record, "read_sitting", return_value=Mock(spec=panel_record.Sitting)),
            patch.object(panel_claims, "read_sitting", return_value=None),
        ):
            self.assertEqual(self._invoke("--close", home=True)[0], 0)
        self.assertFalse(run.directory.exists())
        self.assertEqual(self.host.calls, [READER])
        self.assertEqual(self.host.lock_events, [])

    def test_interrupted_close_retries_the_sweep_after_unlink_and_then_reports_absence(self) -> None:
        self.make_home_run()
        run = self.run_paths
        self._recorded_source()
        self.path.rename(run.answers)
        page = self.make_packet("a" * 64).parent / kepthome.PAGE
        page.unlink()
        page.mkdir()
        with (
            patch.object(panel_record, "read_sitting", return_value=Mock(spec=panel_record.Sitting)),
            patch.object(panel_claims, "read_sitting", return_value=None),
        ):
            self.assertEqual(self._invoke("--close", home=True)[0], 1)
            self.assertFalse(run.answers.exists())
            self.assertTrue((page.parent / kepthome.MANIFEST).exists())
            page.rmdir()
            code, stdout, stderr = self._invoke("--close", home=True)
            self.assertEqual((code, stderr), (0, ""), stdout)
            self.assertIn("manifests removed 1", stdout)
        self.assertEqual(self.host.calls, [READER])
        self.assertFalse(run.directory.exists())
        self.assertEqual(self._invoke("--close", home=True), (0, "kept: ok — already absent\n", ""))

    def test_home_close_holds_the_pin_and_removes_a_premise_set_without_packets(self) -> None:
        self.make_home_run()
        self._use_premise(cross_judge.PREMISE_SLICES[0])
        self._recorded_source(slice=self.header.slice)
        run = self.run_paths
        self.path.rename(run.answers)
        run.set_copy.mkdir(mode=0o700)
        premise_set = run.set_copy / "eval-v662"
        premise_set.mkdir(mode=0o700)
        (premise_set / "fictional").write_text(self.answers[0].question)
        original = run.answers.read_bytes()
        run.answers.write_bytes(original.replace(b"\n", b"\r\n"))
        self.assert_stage_refusal(self._invoke("--close", home=True), "read", "does not match", "original kept file")
        self.assertTrue(run.answers.exists())
        self.assertTrue(run.set_copy.exists())
        run.answers.write_bytes(original)
        code, stdout, stderr = self._invoke("--close", home=True)
        self.assertEqual((code, stderr), (0, ""), stdout)
        self.assertIn("sets removed 1, pages removed 0", stdout)
        self.assertFalse(run.directory.exists())
        self.assertEqual(self.host.calls, [READER, READER])
