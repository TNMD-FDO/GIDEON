"""The kept answers file joins graded rows to their turns and record facts."""

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from collections.abc import Callable
from dataclasses import replace
from datetime import date
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from test_evaluation_baselines import assert_import_boundary
from test_evaluation_record import read_psql_set
from test_evaluation_sampling import (
    CONTAINER,
    INSPECT,
    LOCATE,
    RENDERED,
    REPOSITORY,
    REVISION,
)
from test_evaluation_set import SENTINEL, _case
from test_judge import PREMISE_CORRECTION_PROMPT
from test_pool_coordinates import SIBLING, completed
from test_research_door import turn_pool_fixture, turn_pool_reply
from test_turns_door import FakeHost

import gideon
from gideon.evaluation import (
    evalset,
    keeping,
    kept_answers,
    kepthome,
    pool_coordinates,
    record,
    span_grounding,
)
from gideon.evaluation.research_door import Passage
from gideon.evaluation.results import CaseResult
from gideon.host import backupset, report

SLICE = "research-qa-synthesis"
RUN_ID = "11111111-2222-4333-8444-555555555555"
PROMPT_ID = "fictitious-synthesis-prompt"
RETRY = f"eval run --slice {SLICE} --stack ci --generation fictitious-generation --keep <file>"
ATTRIBUTION = "Fictitious Court 2099 | Persuasive authority | Majority opinion"
CLAIM = "Fictitious kept claim sentinel"
OTHER_CLAIM = "Fictitious second kept claim sentinel"
MISSING_CLAIM = "Fictitious kept claim with no held passage"


def _pin_replies() -> tuple[subprocess.CompletedProcess[str], ...]:
    return (
        subprocess.CompletedProcess(LOCATE, 0, f"{CONTAINER}\n", ""),
        subprocess.CompletedProcess(INSPECT, 0, json.dumps([REPOSITORY, "--revision", REVISION]), ""),
    )


def _turn(case: int, passages: tuple[Passage, ...]) -> keeping.KeptTurn:
    return keeping.KeptTurn(
        f"{SLICE}-{case:03d}", f"fictitious-message-{case}",
        f"Fictitious kept question {case}", f"Fictitious kept reference {case}",
        f"Fictitious kept answer {case}", passages,
    )


class KeepAnswers(unittest.TestCase):
    def test_premise_run_keeps_its_word_and_support(self) -> None:
        name = "research-qa-trap"
        prompt = PREMISE_CORRECTION_PROMPT
        properties = prompt.schema["properties"]
        assert isinstance(properties, dict)
        word = properties["premise"]["enum"][0]
        turn = replace(_turn(1, ()), case_id=f"{name}-901", claim_texts={1: CLAIM})
        support = span_grounding.row_mapping(span_grounding.Reading((
            span_grounding.ClaimOutcome(1, (), (), "passage-missing"),
        ), unread=0, citation_only=0))
        row = CaseResult(turn.case_id, 1, "pass", {}, {
            "prompt": prompt.id, "premise": word, "reason": "Fictitious premise reason",
        }, provenance_ref=turn.message_id, support=support)
        host = FakeHost()
        with tempfile.TemporaryDirectory() as directory, patch.object(host, "run", side_effect=_pin_replies()):
            path = Path(directory).resolve() / "kept.jsonl"
            collector = keeping.Collector(path)
            collector.collect(turn)
            outcome = keeping.write(
                collector, (row,), run_id=RUN_ID, slice_name=name, judge_prompt_id=prompt.id,
                generation=turn_pool_reply()["generation"]["gen_id"], host=host, production_dir=RENDERED,
                turns_dir=SIBLING, checkout=path.parent / "fixture-checkout",
                retry_command=f"eval run --slice {name} --keep <file>", set_root=path.parent, set_digest="fictional",
            )
            kept = kept_answers.read(path)
        assert isinstance(outcome, keeping.KeepOutcome), outcome
        self.assertEqual(kept.findings, ())
        self.assertEqual(kept.pin, outcome.pin)
        assert kept.header is not None
        self.assertEqual((kept.header.slice, kept.header.judge_prompt), (name, prompt.id))
        answer, = kept.answers
        self.assertEqual(answer.judge, row.judge)
        self.assertEqual(answer.support, kept_answers.KeptSupport(
            span_grounding.DEFINITION_ID, span_grounding.PROMPT_ID, (
                kept_answers.KeptClaim(1, (), "passage-missing", CLAIM),
            ),
        ))

    def test_write_keeps_judged_rows_in_row_order_with_the_running_pin_and_captions(self) -> None:
        fixture = turn_pool_fixture("coordinates.json")
        first_chunk = fixture["chunks"][0]
        second_chunk = next(row for row in fixture["chunks"] if row["doc_id"] != first_chunk["doc_id"])
        chunks = (first_chunk, second_chunk)
        passages = tuple(
            Passage(
                number, chunk["chunk_id"], chunk["doc_id"], f"Fictitious kept passage {number}",
                ATTRIBUTION if number == 1 else None,
            )
            for number, chunk in enumerate(chunks, 1)
        )
        document_ids = {passage.doc_id for passage in passages}
        documents = {row["doc_id"]: row for row in fixture["manifest"] if row["doc_id"] in document_ids}
        facts = {}
        for chunk, passage in zip(chunks, passages, strict=True):
            document = documents[passage.doc_id]
            facts[passage.chunk_id] = pool_coordinates.PassageFacts(
                (document["source_id"], document["canonical_text_sha256"], chunk["char_start"], chunk["char_end"]),
                sha256(passage.text.encode()).hexdigest(), f"Fictitious kept  caption {passage.number}",
                ("3 Fiction 4",), "Fictitious docket", "fictitious1", date(2099, 4, 3),
            )
        opinions = [
            {
                "doc_id": passage.doc_id, "case_name": fact.case_name, "reporter_cites": list(fact.reporter_cites),
                "docket": fact.docket, "court": fact.court, "decided_date": fact.decided_date.isoformat(),
            }
            for passage, fact in zip(passages, facts.values(), strict=True)
        ]
        scored = replace(_turn(1, passages[::-1]), claim_texts={5: OTHER_CLAIM, 8: MISSING_CLAIM, 2: CLAIM})
        failed = _turn(2, passages[:1])
        support = span_grounding.row_mapping(span_grounding.Reading((
            span_grounding.ClaimOutcome(2, (1,), (passages[0].chunk_id,), span_grounding.SUPPORTED),
            span_grounding.ClaimOutcome(5, (2,), (passages[1].chunk_id,), "attribution-missing"),
            span_grounding.ClaimOutcome(8, (), (), "passage-missing"),
        ), unread=1, citation_only=0))
        rows = (
            CaseResult(failed.case_id, 2, "fail", {}, {
                "prompt": PROMPT_ID, "failed": "request-failed", "detail": "exit 7",
            }, provenance_ref=failed.message_id),
            CaseResult(f"{SLICE}-003", 1, "pass", {}),
            CaseResult(scored.case_id, 1, "pass", {}, {
                "prompt": PROMPT_ID, "score": 3, "reason": "Fictitious kept judge reason", "failure_modes": [],
            }, provenance_ref=scored.message_id, support=support),
        )
        generation = turn_pool_reply()["generation"]["gen_id"]
        stdout, stderr = io.StringIO(), io.StringIO()
        host = FakeHost()
        with (
            tempfile.TemporaryDirectory() as directory,
            contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr),
            patch.object(host, "run", side_effect=(
                *_pin_replies(),
                completed(*({**chunk, "content_hash": facts[chunk["chunk_id"]].content_hash} for chunk in chunks)),
                completed(*documents.values()),
                completed(*opinions),
            )) as run,
        ):
            path = Path(directory).resolve() / "kept.jsonl"
            collector = keeping.Collector(path)
            collector.collect(scored)
            collector.collect(failed)
            outcome = keeping.write(
                collector, rows, run_id=RUN_ID, slice_name=SLICE, judge_prompt_id=PROMPT_ID,
                generation=generation, host=host, production_dir=RENDERED, turns_dir=SIBLING,
                checkout=path.parent / "fixture-checkout", retry_command=RETRY, set_root=path.parent, set_digest="fictional",
            )
            kept = kept_answers.read(path)
            data = path.read_bytes()

        self.assertEqual((stdout.getvalue(), stderr.getvalue()), ("", ""))
        self.assertEqual(kept.findings, ())
        self.assertEqual(kept.header, kept_answers.KeptHeader(
            kept_answers.FORMAT, RUN_ID, SLICE, PROMPT_ID, gideon.__version__, REPOSITORY, REVISION,
        ))
        judged = [row for row in rows if row.judge is not None]
        pin = kept_answers.KeptPin(1 + len(judged), sha256(data).hexdigest())
        self.assertEqual(len(data.splitlines()), pin.lines)
        self.assertEqual(kept.pin, pin)
        self.assertEqual(outcome, keeping.KeepOutcome(pin, REPOSITORY, REVISION))

        captions = {chunk_id: pool_coordinates.caption_for(fact) for chunk_id, fact in facts.items()}
        for answer, row, turn, ordered in zip(kept.answers, judged, (failed, scored), (passages[:1], passages), strict=True):
            self.assertEqual((answer.case_id, answer.repeat, answer.message_id), (row.case_id, row.repeat, row.provenance_ref))
            self.assertEqual((answer.question, answer.reference, answer.answer), (turn.question, turn.reference, turn.answer))
            self.assertEqual(answer.judge, row.judge)
            self.assertEqual(answer.passages, tuple(
                kept_answers.KeptPassage(
                    item.number, item.chunk_id, item.doc_id, captions[item.chunk_id], item.text, item.attribution,
                )
                for item in ordered
            ))
        failed_answer, scored_answer = kept.answers
        self.assertIsNone(failed_answer.support)
        self.assertEqual(scored_answer.support, kept_answers.KeptSupport(
            span_grounding.DEFINITION_ID, span_grounding.PROMPT_ID, (
                kept_answers.KeptClaim(2, (1,), span_grounding.SUPPORTED, CLAIM),
                kept_answers.KeptClaim(5, (2,), "attribution-missing", OTHER_CLAIM),
                kept_answers.KeptClaim(8, (), "passage-missing", MISSING_CLAIM),
            ),
        ))
        for sentinel in (ATTRIBUTION, CLAIM, OTHER_CLAIM, MISSING_CLAIM):
            for surface in (repr(kept), repr(scored_answer.passages), stdout.getvalue(), stderr.getvalue()):
                self.assertNotIn(sentinel, surface)

        lookup, inspect, chunk_read, manifest_read, opinion_read = run.call_args_list
        self.assertEqual((tuple(lookup.args[0]), tuple(inspect.args[0])), (LOCATE, INSPECT))
        for call, rendered, ids in (
            (chunk_read, RENDERED, set(captions)),
            (manifest_read, SIBLING, document_ids),
            (opinion_read, RENDERED, document_ids),
        ):
            self.assertEqual(call.args[0], record.reader_argv(rendered))
            ids_line, = (line for line in call.kwargs["input"].splitlines() if line.startswith("\\set v_ids "))
            self.assertEqual(json.loads(read_psql_set(ids_line, "v_ids")), sorted(ids))
        generation_line = manifest_read.kwargs["input"].splitlines()[0]
        self.assertEqual(read_psql_set(generation_line, "v_name"), generation)

    def test_representations_keep_only_turn_ids_or_collection_counts(self) -> None:
        passage = Passage(1, "fictitious-chunk", "fictitious-document", "Fictitious kept passage text", ATTRIBUTION)
        turn = replace(_turn(1, (passage,)), claim_texts={1: CLAIM})
        collector = keeping.Collector(Path("/fictitious/private-kept.jsonl"))
        collector.collect(turn)
        collector.collect(turn)

        self.assertEqual(repr(collector), "Collector(turns=1, duplicates=1)")
        self.assertIn(turn.case_id, repr(turn))
        self.assertIn(turn.message_id, repr(turn))
        for value in (turn.question, turn.reference, turn.answer, passage.text, passage.chunk_id, passage.doc_id,
                      ATTRIBUTION, CLAIM):
            self.assertNotIn(value, repr(turn))

    def test_import_boundary_excludes_the_eval_command(self) -> None:
        assert_import_boundary(self, keeping, {
            "gideon", "gideon.evaluation", "gideon.evaluation.kept_answers", "gideon.evaluation.kepthome",
            "gideon.evaluation.pool_coordinates",
            "gideon.evaluation.sampling", "gideon.evaluation.research_door", "gideon.evaluation.results",
            "gideon.evaluation.span_grounding",
            "gideon.host", "gideon.host.backupset", "gideon.host.report", "gideon.host.sysio",
        })


class KeptPaths(unittest.TestCase):
    """Kept paths stay outside backup roots and checkouts."""

    def setUp(self) -> None:
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.checkout = self.directory / "fixture-checkout"
        self.host = FakeHost()

    def assert_refused(
        self, rule: Callable[[FakeHost, Path, Path], Path | report.Problem],
        path: Path, problem: str, fix: str,
    ) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            refused = rule(self.host, path, self.checkout)
        assert isinstance(refused, report.Problem)
        self.assertEqual(refused.problem, problem)
        self.assertEqual(refused.fix, fix)
        self.assertNotIn(str(path), repr(refused))
        self.assertEqual((stdout.getvalue(), stderr.getvalue()), ("", ""))

    def test_both_rules_refuse_a_relative_path_backup_root_checkout_or_unreadable_path(self) -> None:
        protected = self.directory / "fixture-staging"
        protected.mkdir()
        another_checkout = self.directory / "fixture-other-checkout"
        another_checkout.mkdir()
        self.host.files[str(another_checkout / ".git")] = "fictitious checkout marker"
        name = "fictitious-private-kept-name.jsonl"
        fix = "Name an absolute kept file outside backup roots, the install home, and every checkout, then retry."
        with patch.object(backupset, "STAGING", str(protected)):
            for rule in (keeping.kept_path, keeping.new_kept_path):
                for path, problem in (
                    (Path(name), "the kept path must be absolute"),
                    (protected / name, "the kept path is inside a backup root, staging, or the install home"),
                    (another_checkout / name, "the kept path is inside a checkout"),
                ):
                    with self.subTest(rule=rule.__name__, problem=problem):
                        self.assert_refused(rule, path, problem, fix)
                path = self.directory / name
                with patch.object(Path, "resolve", side_effect=OSError(f"Fictitious private path {path}")):
                    self.assert_refused(rule, path, "the kept path could not be checked", fix)

    def test_new_path_requires_an_existing_directory_and_keeps_the_name_under_its_resolved_parent(self) -> None:
        name = "fictitious-private-kept-name.jsonl"
        self.assert_refused(
            keeping.new_kept_path, self.directory / "missing-directory" / name,
            "the kept file's directory does not exist", "Name a new file in an existing directory with --keep <file>, then retry.",
        )
        parent = self.directory / "real-directory"
        parent.mkdir()
        alias = self.directory / "directory-alias"
        alias.symlink_to(parent, target_is_directory=True)
        for rule in (keeping.kept_path, keeping.new_kept_path):
            self.assertEqual(rule(self.host, alias / name, self.checkout), parent / name)
        self.assertEqual(list(parent.iterdir()), [])

    def test_new_path_refuses_an_existing_file_or_either_kind_of_link_without_writing(self) -> None:
        existing = self.directory / "fictitious-existing.jsonl"
        destination = self.directory / "fictitious-destination.jsonl"
        absent = self.directory / "fictitious-uncreated.jsonl"
        existing_bytes = b"Fictitious existing bytes."
        destination_bytes = b"Fictitious destination bytes."
        existing.write_bytes(existing_bytes)
        destination.write_bytes(destination_bytes)
        live = self.directory / "fictitious-live-link.jsonl"
        dangling = self.directory / "fictitious-dangling-link.jsonl"
        live.symlink_to(destination)
        dangling.symlink_to(absent)
        for path in (existing, live, dangling):
            with self.subTest(path=path.name):
                self.assert_refused(
                    keeping.new_kept_path, path, "the kept target is already occupied",
                    "Name a new file with --keep <file>, then retry.",
                )
        self.assertEqual(existing.read_bytes(), existing_bytes)
        self.assertEqual(live.readlink(), destination)
        self.assertEqual(destination.read_bytes(), destination_bytes)
        self.assertEqual(dangling.readlink(), absent)
        self.assertFalse(absent.exists())


class KeepFailures(unittest.TestCase):
    """A keep refusal is counted and content-free and publishes no answers."""

    def setUp(self) -> None:
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = self.directory / "fictitious-private-kept.jsonl"
        self.host = FakeHost()
        self.passage = Passage(1, "fictitious-chunk", "fictitious-document", "Fictitious kept passage sentinel", ATTRIBUTION)
        self.turn = _turn(1, (self.passage,))
        self.reason = "Fictitious kept reason sentinel"
        self.caption = "Fictitious kept caption sentinel"
        self.row = CaseResult(self.turn.case_id, 1, "pass", {}, {
            "prompt": PROMPT_ID, "score": 3, "reason": self.reason, "failure_modes": [],
        }, provenance_ref=self.turn.message_id)
        self.sentinels = (
            self.turn.question, self.turn.reference, self.turn.answer, self.passage.text,
            self.caption, self.reason, str(self.path), self.path.name, ATTRIBUTION, CLAIM, OTHER_CLAIM,
        )

    def assert_refused(
        self, turns: tuple[keeping.KeptTurn, ...], rows: tuple[CaseResult, ...], problem: str, *, findings: str = "",
    ) -> None:
        before = list(self.directory.iterdir())
        collector = keeping.Collector(self.path)
        for turn in turns:
            collector.collect(turn)
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            refused = keeping.write(
                collector, rows, run_id=RUN_ID, slice_name=SLICE, judge_prompt_id=PROMPT_ID,
                generation=turn_pool_reply()["generation"]["gen_id"], host=self.host,
                production_dir=RENDERED, turns_dir=SIBLING,
                checkout=self.directory / "fixture-checkout", retry_command=RETRY, set_root=self.directory, set_digest="fictional",
            )
        assert isinstance(refused, report.Problem)
        self.assertEqual(refused.problem, problem)
        self.assertIn("The run's texts are gone", refused.fix)
        self.assertIn(f"{RETRY} at a new path", refused.fix)
        self.assertEqual((stdout.getvalue(), stderr.getvalue()), ("", findings))
        self.assertCountEqual(self.directory.iterdir(), before)
        for sentinel in self.sentinels:
            for surface in (
                refused.problem, refused.fix, repr(refused), repr(collector), repr(turns), repr(rows),
                stdout.getvalue(), stderr.getvalue(),
            ):
                self.assertNotIn(sentinel, surface)

    def test_join_failures_refuse_before_any_host_read(self) -> None:
        for turns, rows, problem in (
            ((self.turn,), (replace(self.row, judge=None),), "no judged rows (0)"),
            ((), (self.row,), "judged rows without kept turns (1)"),
            ((self.turn, _turn(2, ())), (self.row,), "kept turns without judged rows (1)"),
            ((self.turn, self.turn), (self.row,), "duplicate graded turns or rows (1)"),
            ((self.turn,), (replace(self.row, provenance_ref="fictitious-other-message"),),
             "kept message ids differ from judged rows (1)"),
        ):
            with self.subTest(problem=problem), patch.object(self.host, "run") as run:
                self.assert_refused(turns, rows, problem)
                run.assert_not_called()

    def test_support_failures_count_rows_before_reading_captions(self) -> None:
        with_text = replace(self.turn, claim_texts={3: CLAIM, 5: OTHER_CLAIM})
        without_text = _turn(2, (self.passage,))
        second = replace(self.row, case_id=without_text.case_id, provenance_ref=without_text.message_id)
        empty = span_grounding.row_mapping(span_grounding.Reading((), unread=0, citation_only=0))
        measured = span_grounding.row_mapping(span_grounding.Reading((
            span_grounding.ClaimOutcome(3, (1,), (self.passage.chunk_id,), span_grounding.SUPPORTED),
        ), unread=0, citation_only=0))
        for first_doc, second_doc, problem in (
            (empty | {CLAIM: OTHER_CLAIM}, measured | {"claims": ATTRIBUTION}, "unreadable kept support documents (2)"),
            (empty, measured, "kept claim ordinals differ from support documents (2)"),
        ):
            with (
                self.subTest(problem=problem),
                patch.object(self.host, "run") as run,
                patch.object(pool_coordinates, "read_passage_facts") as captions,
            ):
                self.assert_refused(
                    (with_text, without_text),
                    (replace(self.row, support=first_doc), replace(second, support=second_doc)), problem,
                )
                run.assert_not_called()
                captions.assert_not_called()
                self.assertFalse(self.path.exists())

    def test_unread_pin_refused_record_and_missing_chunk_facts_stop_before_publication(self) -> None:
        private = "\n".join(self.sentinels)
        unread = subprocess.CompletedProcess(("fictitious-command",), 7, private, private)
        for replies, problem in (
            ((unread,), "answering generator pin unread (1): generator container lookup exited 7"),
            ((*_pin_replies(), unread), "caption facts read refused (1): pool chunk read failed (exit 7)"),
            ((*_pin_replies(), completed()), "chunks without caption facts (1)"),
        ):
            with self.subTest(problem=problem), patch.object(self.host, "run", side_effect=replies) as run:
                self.assert_refused((self.turn,), (self.row,), problem)
                self.assertEqual(run.call_count, len(replies))

    def write_home(self, *, digest: str | None = None) -> keeping.KeepOutcome | report.Problem:
        checkout = self.directory / "fixture-checkout"
        source = checkout / "eval-v99"
        cases = source / "build-gates" / "fixture.jsonl"
        cases.parent.mkdir(parents=True, exist_ok=True)
        cases.write_text(_case("extraction-001") + "\n")
        loaded = evalset.load_set(source).loaded
        assert loaded is not None
        home = kepthome.Home(self.directory / "state" / "private-home", os.getuid(), os.getgid())
        self.assertIsNone(home.prepare(self.host, checkout))
        run = home.run(RUN_ID)
        assert isinstance(run, kepthome.Run)
        self.run_paths = run
        collector = keeping.Collector(home)
        collector.collect(replace(self.turn, claim_texts={1: CLAIM}))
        support = span_grounding.row_mapping(span_grounding.Reading((
            span_grounding.ClaimOutcome(1, (1,), (self.passage.chunk_id,), span_grounding.SUPPORTED),
        ), unread=0, citation_only=0))
        facts = pool_coordinates.PassageFacts(
            ("fictitious/source", "a" * 64, 0, len(self.passage.text)), sha256(self.passage.text.encode()).hexdigest(),
            self.caption, (), None, "fictitious1", date(2099, 4, 3),
        )
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr),
            patch.object(self.host, "run", side_effect=_pin_replies()),
            patch.object(pool_coordinates, "read_passage_facts", return_value={self.passage.chunk_id: facts}),
        ):
            result = keeping.write(
                collector, (replace(self.row, support=support),), run_id=RUN_ID, slice_name=SLICE, judge_prompt_id=PROMPT_ID,
                generation=turn_pool_reply()["generation"]["gen_id"], host=self.host,
                production_dir=RENDERED, turns_dir=SIBLING, checkout=checkout,
                retry_command=f"eval run --slice {SLICE} --keep", set_root=source,
                set_digest=loaded.digest if digest is None else digest,
            )
        self.assertEqual((stdout.getvalue(), stderr.getvalue()), ("", ""))
        for sentinel in (*self.sentinels, SENTINEL, str(home.path), home.path.name):
            self.assertNotIn(sentinel, repr((result, collector)))
        return result

    def test_home_holds_the_lock_through_publication_and_preserves_an_occupied_run(self) -> None:
        publish = kept_answers.write

        def write(
            path: Path, header: kept_answers.KeptHeader, answers: list[kept_answers.KeptAnswer], *, staging_prefix: str,
        ) -> kept_answers.KeptPin:
            self.assertEqual(staging_prefix, kepthome.STAGING)
            with self.run_paths.lock() as lock:
                self.assertEqual(lock, kepthome.Lock.HELD)
            return publish(path, header, answers, staging_prefix=staging_prefix)

        with patch.object(kept_answers, "write", side_effect=write):
            outcome = self.write_home()
        assert isinstance(outcome, keeping.KeepOutcome), outcome
        run = self.run_paths
        saved = kept_answers.read(run.answers)
        self.assertEqual(saved.pin, outcome.pin)
        answer, = saved.answers
        self.assertIsNotNone(answer.support)
        self.assertIn(CLAIM, run.answers.read_text())
        self.assertIn(self.reason, run.answers.read_text())
        self.assertEqual(run.answers.stat().st_mode & 0o777, 0o600)
        version = run.set_root()
        assert isinstance(version, Path)
        case = version / "build-gates" / "fixture.jsonl"
        self.assertEqual(json.loads(case.read_text())["question"], SENTINEL)
        before = {p: (p.stat(), p.read_bytes()) for p in (run.answers, case)}
        occupied = self.write_home()
        assert isinstance(occupied, report.Problem)
        self.assertIn("occupied", occupied.problem)
        self.assertEqual({p: (p.stat(), p.read_bytes()) for p in before}, before)

    def test_a_replacement_during_lock_acquisition_survives_rollback(self) -> None:
        def replace_run(run: kepthome.Run) -> contextlib.AbstractContextManager[report.Problem]:
            run.directory.rename(self.directory / "original")
            run.directory.mkdir(mode=0o700)
            run.answers.write_text(self.reason)
            return contextlib.nullcontext(report.Problem("unsafe run", "Check ownership."))

        with patch.object(kepthome.Run, "lock", replace_run):
            self.assertIsInstance(self.write_home(), report.Problem)
        self.assertEqual(self.run_paths.answers.read_text(), self.reason)

    def test_home_rolls_back_a_lock_refusal_copy_failure_digest_change_or_publication_failure(self) -> None:
        private = "\n".join(self.sentinels)
        error = kept_answers.KeptWriteError((kept_answers.Finding(0, "file", private),), private)
        for lock in (kepthome.Lock.HELD, kepthome.Lock.GONE, report.Problem("unsafe run", "Check ownership.")):
            with (
                self.subTest(lock=lock),
                patch.object(kepthome.Run, "lock", return_value=contextlib.nullcontext(lock)),
                patch.object(kepthome.Run, "copy_set") as copy,
            ):
                self.assertIsInstance(self.write_home(), report.Problem)
                copy.assert_not_called()
                self.assertFalse(self.run_paths.directory.exists())
        with patch.object(kepthome.Run, "copy_set", return_value=report.Problem("findings: 1", "Repair the set.")):
            self.assertIsInstance(self.write_home(), report.Problem)
            self.assertFalse(self.run_paths.directory.exists())
        with patch.object(kept_answers, "write") as publish:
            changed = self.write_home(digest="fictional changed digest")
            assert isinstance(changed, report.Problem)
            self.assertIn("digest", changed.problem)
            self.assertNotIn("<file>", changed.fix)
            self.assertFalse(self.run_paths.directory.exists())
            publish.assert_not_called()
        for failure in (error, OSError(private)):
            with self.subTest(error=type(failure)), patch.object(kept_answers, "write", side_effect=failure) as publish:
                self.assertIsInstance(self.write_home(), report.Problem)
                publish.assert_called_once()
                self.assertFalse(self.run_paths.directory.exists())

    def test_occupied_target_refuses_publication_and_prints_only_its_finding(self) -> None:
        existing = b"Fictitious contents before the write."
        self.path.write_bytes(existing)
        facts = pool_coordinates.PassageFacts(
            ("fictitious/source", "a" * 64, 0, len(self.passage.text)), sha256(self.passage.text.encode()).hexdigest(),
            self.caption, (), None, "fictitious1", date(2099, 4, 3),
        )
        with (
            patch.object(self.host, "run", side_effect=_pin_replies()),
            patch.object(pool_coordinates, "read_passage_facts", return_value={self.passage.chunk_id: facts}),
        ):
            self.assert_refused(
                (self.turn,), (self.row,), "kept answers write refused (1 findings)", findings="line 0, file: already exists\n",
            )
        self.assertEqual(self.path.read_bytes(), existing)

    def test_a_directory_swapped_for_a_link_during_the_run_refuses_publication(self) -> None:
        held = self.directory / "fictitious-held"
        held.mkdir()
        elsewhere = self.directory / "fictitious-elsewhere"
        elsewhere.mkdir()
        self.path = held / self.path.name
        facts = pool_coordinates.PassageFacts(
            ("fictitious/source", "a" * 64, 0, len(self.passage.text)), sha256(self.passage.text.encode()).hexdigest(),
            self.caption, (), None, "fictitious1", date(2099, 4, 3),
        )
        held.rename(self.directory / "fictitious-moved-aside")
        held.symlink_to(elsewhere, target_is_directory=True)
        with (
            patch.object(self.host, "run", side_effect=_pin_replies()),
            patch.object(pool_coordinates, "read_passage_facts", return_value={self.passage.chunk_id: facts}),
        ):
            self.assert_refused((self.turn,), (self.row,), "the kept file's directory changed during the run (1)")
        self.assertEqual(list(elsewhere.iterdir()), [])
