"""Verification and recovery tasks over Procrastinate's in-memory connector."""

import asyncio
import bz2
import datetime
import hashlib
import inspect
import json
import tempfile
import threading
import unittest
import uuid
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

import httpx
import procrastinate
import test_index_dense_host
import test_index_record
from procrastinate.testing import InMemoryConnector
from test_index_lexical_host import JOB_ID, QueueHost, sample_inputs
from test_worker_dense import (
    FakeDenseRecord,
    FakeEmbedder,
    FakeVectorStore,
    dense_inputs,
)
from test_worker_dupes import CheckedSignatures, FixtureRecord, InProcessSketcher
from test_worker_lexical import TEXT, FakeRecord, FakeStore, inputs_for

import gideon.host.worker
from gideon.host import cas
from gideon.host.index import header, sample
from gideon.host.index.dense import defer_dense
from gideon.host.index.dupes import defer_dupes
from gideon.host.index.lexical import defer_lexical, job_arguments
from gideon.host.render import worker
from gideon.worker import (
    agreement,
    binding,
    caselaw,
    dense,
    dupes,
    fetch,
    lexical,
    overruled,
    reconcile,
    regroup,
    room,
    settings,
    staging,
    tasks,
    upload,
)


class Unread(httpx.SyncByteStream):
    """An answer body left unread, as the network serves it."""

    def __init__(self, content: bytes) -> None:
        self.content = content

    def __iter__(self) -> Iterator[bytes]:
        yield self.content


class RecoveryTask(unittest.TestCase):
    def test_both_index_tasks_forward_sample_selection_and_fill_a_live_generation(self) -> None:
        selection = {"gold": [], "fill_per_million": sample.SAMPLE_FILL_MAX}
        name = sample.sample_name(str(inputs_for()["name"]))
        with tempfile.TemporaryDirectory() as temporary:
            store_root, work_root = Path(temporary) / "cas", Path(temporary) / "work"
            work_root.mkdir()
            digest = hashlib.sha256(TEXT.encode()).hexdigest()
            path = cas.object_path(digest, store_root)
            path.parent.mkdir(parents=True)
            path.write_text(TEXT, encoding="utf-8")
            lexical_record, lexical_store = FakeRecord(digest), FakeStore()
            assert lexical_record.generation is not None
            lexical_record.generation = replace(lexical_record.generation, gen_id=name, state="live")
            context = procrastinate.JobContext(
                app=procrastinate.App(connector=InMemoryConnector()),
                job=procrastinate.jobs.Job(id=77, queue=lexical.LEXICAL_QUEUE, lock=None,
                                          queueing_lock=None, task_name=lexical.LEXICAL_TASK),
                start_timestamp=0.0, abort_reason=lambda: None,
            )
            with (
                patch.object(lexical, "PsycopgGenerations", return_value=lexical_record),
                patch.object(lexical, "HttpxStore", return_value=lexical_store),
                patch.object(cas, "ROOT", store_root),
                patch.object(staging, "WORK_ROOT", work_root),
            ):
                tasks.lexical(context, **{**inputs_for(), "name": name, "sample": selection})  # type: ignore[arg-type]
            self.assertIsNotNone(lexical_record.finished)
            self.assertEqual(lexical_record.generation.state, "live")
            self.assertTrue(lexical_store.rows)
            events: list[str] = []
            dense_store = FakeVectorStore(events)
            dense_record = FakeDenseRecord(digest, dense_store, events)
            embedder = FakeEmbedder(events)
            assert dense_record.generation is not None
            dense_record.generation = replace(dense_record.generation, gen_id=name, state="live")
            dense_context = procrastinate.JobContext(
                app=context.app,
                job=procrastinate.jobs.Job(id=78, queue=dense.DENSE_QUEUE, lock=None,
                                          queueing_lock=None, task_name=dense.DENSE_TASK),
                start_timestamp=0.0, abort_reason=lambda: None,
            )
            with (
                patch.object(dense, "PsycopgGenerations", return_value=dense_record),
                patch.object(dense, "HttpxVectorStore", return_value=dense_store),
                patch.object(dense, "HttpxEmbedder", return_value=embedder),
                patch.object(cas, "ROOT", store_root),
                patch.object(staging, "WORK_ROOT", work_root),
            ):
                tasks.dense(dense_context, **{**dense_inputs(), "name": name, "sample": selection})  # type: ignore[arg-type]
            self.assertIsNotNone(dense_record.finished)
            self.assertEqual(dense_record.generation.state, "live")
            self.assertEqual(dense_record.counts.dense_manifest, 1)
            self.assertTrue(dense_store.collections[name])

    def test_registered_on_maintenance_with_one_minute_cron_and_lock(self) -> None:
        app = procrastinate.App(connector=InMemoryConnector())
        tasks.register_tasks(app)
        registered = app.tasks[tasks.RECOVERY_TASK]
        self.assertEqual(
            registered.queue, tasks.RECOVERY_QUEUE,
            "Fix: fetch recovery work from the maintenance queue.",
        )
        self.assertEqual(
            registered.queueing_lock, tasks.RECOVERY_LOCK,
            "Fix: prevent a backlog of waiting recovery jobs.",
        )
        periodic = app.periodic_registry.periodic_tasks[(tasks.RECOVERY_TASK, "")]
        self.assertEqual(
            periodic.cron, tasks.RECOVERY_CRON,
            "Fix: schedule recovery once per minute.",
        )
        verify = app.tasks[tasks.VERIFY_TASK]
        self.assertEqual(
            (verify.name, verify.queue),
            (worker.WORKER_VERIFY_TASK, worker.WORKER_VERIFY_QUEUE),
            "Fix: keep the registered verify task equal to the host's queue identity.",
        )
        self.assertEqual(
            {name for name in app.tasks if name.startswith("gideon.worker.tasks.")},
            {tasks.VERIFY_TASK, tasks.RECOVERY_TASK, room.ROOM_TASK, fetch.FETCH_TASK,
             staging.STAGE_TASK, caselaw.CASELAW_TASK, agreement.AGREEMENT_TASK,
             lexical.LEXICAL_TASK, dense.DENSE_TASK, worker.OVERRULED_TASK, dupes.DUPES_TASK,
             upload.UPLOAD_TASK, binding.BIND_TASK, binding.UNBIND_TASK, binding.DROP_HOMES_TASK, binding.FILL_TASK,
             regroup.REGROUP_TASK, reconcile.RECONCILE_TASK},
        )
        reading = app.tasks[room.ROOM_TASK]
        self.assertEqual(reading.queue, tasks.RECOVERY_QUEUE)
        self.assertEqual(reading.priority, room.ROOM_PRIORITY)
        self.assertGreater(reading.priority, upload.UPLOAD_PRIORITY)
        self.assertEqual(reading.queueing_lock, room.ROOM_LOCK)
        self.assertNotEqual(reading.queueing_lock, registered.queueing_lock)
        self.assertEqual(app.periodic_registry.periodic_tasks[(room.ROOM_TASK, "")].cron, room.ROOM_CRON)
        self.assertEqual(room.ROOM_CRON, "* * * * *")
        self.assertEqual(room.ROOM_VALID_SECONDS, 5 * 60)
        self.assertIsNone(reading.retry_strategy)
        self.assertIs(reading.func, tasks.read_room)
        self.assertFalse(inspect.iscoroutinefunction(reading.func))
        fetching = app.tasks[fetch.FETCH_TASK]
        self.assertEqual(fetching.queue, fetch.FETCH_QUEUE)
        self.assertTrue(fetching.pass_context)
        self.assertIsNone(fetching.queueing_lock)
        self.assertFalse(inspect.iscoroutinefunction(tasks.fetch))
        staged = app.tasks[staging.STAGE_TASK]
        self.assertEqual(staged.queue, staging.STAGE_QUEUE)
        self.assertTrue(staged.pass_context)
        self.assertIsNone(staged.queueing_lock)
        self.assertFalse(inspect.iscoroutinefunction(tasks.stage))
        measured = app.tasks[agreement.AGREEMENT_TASK]
        self.assertEqual(measured.queue, agreement.AGREEMENT_QUEUE)
        self.assertTrue(measured.pass_context)
        self.assertIsNone(measured.retry_strategy)
        self.assertFalse(inspect.iscoroutinefunction(tasks.agreement))
        indexed = app.tasks[lexical.LEXICAL_TASK]
        self.assertEqual(indexed.queue, lexical.LEXICAL_QUEUE)
        self.assertTrue(indexed.pass_context)
        self.assertIsNone(indexed.queueing_lock)
        self.assertIsNone(indexed.retry_strategy)
        self.assertFalse(inspect.iscoroutinefunction(tasks.lexical))
        embedded = app.tasks[dense.DENSE_TASK]
        self.assertEqual(embedded.queue, dense.DENSE_QUEUE)
        self.assertTrue(embedded.pass_context)
        self.assertIsNone(embedded.queueing_lock)
        self.assertIsNone(embedded.retry_strategy)
        self.assertFalse(inspect.iscoroutinefunction(tasks.dense))
        clustered = app.tasks[dupes.DUPES_TASK]
        self.assertEqual(clustered.queue, dupes.DUPES_QUEUE)
        self.assertTrue(clustered.pass_context)
        self.assertIsNone(clustered.queueing_lock)
        self.assertIsNone(clustered.retry_strategy)
        self.assertFalse(inspect.iscoroutinefunction(tasks.dupes))
        uploaded = app.tasks[upload.UPLOAD_TASK]
        self.assertEqual(uploaded.queue, upload.UPLOAD_QUEUE)
        self.assertEqual(uploaded.priority, upload.UPLOAD_PRIORITY)
        self.assertTrue(uploaded.pass_context)
        self.assertIsNone(uploaded.retry_strategy)
        self.assertIs(uploaded.func, tasks.upload)
        self.assertFalse(inspect.iscoroutinefunction(tasks.upload))
        for name, function, priority in (
            (binding.BIND_TASK, tasks.bind, binding.BINDING_PRIORITY),
            (binding.UNBIND_TASK, tasks.unbind, binding.BINDING_PRIORITY),
            (binding.DROP_HOMES_TASK, tasks.drop_homes, binding.BINDING_PRIORITY),
            (binding.FILL_TASK, tasks.fill, binding.FILL_PRIORITY),
        ):
            registered_binding = app.tasks[name]
            self.assertEqual((registered_binding.queue, registered_binding.priority), (binding.BINDING_QUEUE, priority))
            self.assertTrue(registered_binding.pass_context)
            self.assertIsNone(registered_binding.queueing_lock)
            self.assertIsNone(registered_binding.retry_strategy)
            self.assertIs(registered_binding.func, function)
            self.assertFalse(inspect.iscoroutinefunction(function))

    def test_only_regroup_retries_and_only_for_transient_failures(self) -> None:
        app = procrastinate.App(connector=InMemoryConnector())
        tasks.register_tasks(app)
        task = app.tasks[regroup.REGROUP_TASK]
        self.assertEqual((task.name, task.queue, task.priority),
                         (regroup.REGROUP_TASK, regroup.REGROUP_QUEUE, regroup.REGROUP_PRIORITY))
        self.assertLess(task.priority, min(upload.UPLOAD_PRIORITY, binding.BINDING_PRIORITY))
        self.assertIs(task.func, tasks.regroup)
        self.assertFalse(inspect.iscoroutinefunction(task.func))
        self.assertTrue(task.pass_context)
        self.assertIsNone(task.lock)
        self.assertIsNone(task.queueing_lock)
        strategy = task.retry_strategy
        assert isinstance(strategy, procrastinate.RetryStrategy)
        self.assertIsNone(strategy.max_attempts)
        self.assertEqual(strategy.wait, regroup.RETRY_WAIT)
        self.assertEqual(strategy.retry_exceptions, {regroup.TransientRegroupFailure})
        job = task.configure(lock=regroup.REGROUP_LOCK_PREFIX + "invented-tenant").job
        now = datetime.datetime(2101, 1, 1, tzinfo=datetime.UTC)
        for attempts in (0, 100):
            attempt = job.evolve(attempts=attempts)
            with patch("procrastinate.utils.utcnow", return_value=now):
                decision = strategy.get_retry_decision(exception=regroup.TransientRegroupFailure("store"), job=attempt)
                assert decision is not None
                self.assertEqual(decision.retry_at, now + datetime.timedelta(seconds=regroup.RETRY_WAIT))
                self.assertIsNone(decision.lock, "A retry keeps the tenant lock on the queued job.")
            for failure in (regroup.RegroupFailure("store"), regroup.RegroupFailure("text-mismatch"), ValueError()):
                self.assertIsNone(strategy.get_retry_decision(exception=failure, job=attempt))
        for name, other in app.tasks.items():
            if name.startswith("gideon.worker.tasks.") and name != regroup.REGROUP_TASK:
                self.assertIsNone(other.retry_strategy, name)

    def test_regroup_closes_each_open_client_on_success_failure_and_partial_setup(self) -> None:
        tenant = "invented-tenant"
        context = procrastinate.JobContext(
            app=procrastinate.App(connector=InMemoryConnector()),
            job=procrastinate.jobs.Job(id=17, queue=regroup.REGROUP_QUEUE, lock=regroup.REGROUP_LOCK_PREFIX + tenant,
                                      queueing_lock=None, task_name=regroup.REGROUP_TASK),
            start_timestamp=0.0, abort_reason=lambda: None,
        )
        configuration = SimpleNamespace(embed_space="invented-space")
        for failure in (None, regroup.TransientRegroupFailure("store"), regroup.RegroupFailure("store"),
                        lexical.LexicalFailure("local", error="PRIVATE_DETAIL")):
            setup_failed = isinstance(failure, lexical.LexicalFailure)
            with (
                self.subTest(failure=type(failure).__name__),
                patch.object(settings, "load_settings", return_value=configuration),
                patch.object(regroup, "PsycopgRegroupRecord") as record,
                patch.object(dense, "HttpxVectorStore") as vectors,
                patch.object(lexical, "HttpxStore", side_effect=failure if setup_failed else None) as index,
                patch.object(dense, "HttpxEmbedder") as embedder,
                patch.object(regroup, "regroup", side_effect=None if setup_failed else failure) as run,
            ):
                if failure is None:
                    tasks.regroup(context, tenant)
                else:
                    with self.assertRaises(regroup.RegroupFailure) as raised:
                        tasks.regroup(context, tenant)
                    if setup_failed:
                        self.assertEqual(str(raised.exception), "local")
                    else:
                        self.assertIs(raised.exception, failure)
                record.assert_called_once_with(worker_settings=configuration)
                vectors.assert_called_once_with(configuration)
                index.assert_called_once_with(configuration)
                embedder.assert_not_called()
                if setup_failed:
                    run.assert_not_called()
                    index.return_value.close.assert_not_called()
                else:
                    run.assert_called_once_with(configuration, tenant, context.job.id, record.return_value,
                                                vectors.return_value, index.return_value)
                    index.return_value.close.assert_called_once_with()
                vectors.return_value.close.assert_called_once_with()
                record.return_value.close.assert_called_once_with()

    def test_reconcile_is_always_registered_and_only_scheduled_with_a_reader(self) -> None:
        for configured in (False, True):
            with self.subTest(reader_configured=configured):
                app = procrastinate.App(connector=InMemoryConnector())
                if configured:
                    tasks.register_tasks(app, reader_configured=True)
                else:
                    tasks.register_tasks(app)
                job = app.tasks[reconcile.RECONCILE_TASK]
                self.assertIs(job.func, tasks.reconcile_bindings)
                self.assertFalse(inspect.iscoroutinefunction(job.func))
                self.assertIsNone(job.retry_strategy)
                self.assertEqual(job.queue, tasks.RECOVERY_QUEUE)
                self.assertEqual(job.priority, room.ROOM_PRIORITY)
                self.assertEqual(job.queueing_lock, reconcile.RECONCILE_QUEUEING_LOCK)
                self.assertEqual(job.lock, reconcile.RECONCILE_LOCK)
                self.assertTrue(job.queueing_lock)
                self.assertTrue(job.lock)
                schedules = app.periodic_registry.periodic_tasks
                key = (reconcile.RECONCILE_TASK, "")
                if configured:
                    self.assertEqual(schedules[key].cron, reconcile.RECONCILE_CRON)
                    self.assertEqual(reconcile.RECONCILE_CRON, f"* * * * * */{reconcile.INTERVAL_SECONDS}")
                else:
                    self.assertNotIn(key, schedules)

    def test_reconcile_runs_off_the_event_loop_and_closes_both_clients(self) -> None:
        app = procrastinate.App(connector=InMemoryConnector())
        tasks.register_tasks(app, reader_configured=True)
        job = app.tasks[reconcile.RECONCILE_TASK]
        configuration = SimpleNamespace(reader_configured=True)
        for failure in (None, reconcile.ReconcileFailure("frontend", "OperationalError")):
            with (
                self.subTest(failure=failure),
                patch.object(settings, "load_settings", return_value=configuration),
                patch.object(reconcile, "PsycopgFrontendReader") as reader,
                patch.object(reconcile, "PsycopgReconcileRecord") as record,
                patch.object(reconcile, "run") as run,
                ThreadPoolExecutor(max_workers=1) as pool,
            ):
                def compare(
                    frontend: object, database: object, error: reconcile.ReconcileFailure | None = failure,
                ) -> None:
                    self.assertIsNot(threading.current_thread(), threading.main_thread())
                    self.assertIs(frontend, reader.return_value)
                    self.assertIs(database, record.return_value)
                    if error is not None:
                        raise error

                run.side_effect = compare
                if failure is None:
                    pool.submit(job.func, 0).result(timeout=5)
                else:
                    with (
                        self.assertLogs("gideon.worker.tasks", level="INFO") as logs,
                        self.assertRaises(reconcile.ReconcileFailure) as caught,
                    ):
                        pool.submit(job.func, 0).result(timeout=5)
                    self.assertIs(caught.exception, failure)
                    self.assertEqual(logs.output, [
                        f"INFO:gideon.worker.tasks:binding reconcile failed reason={failure.reason}",
                    ])
                reader.assert_called_once_with(configuration)
                record.assert_called_once_with(worker_settings=configuration)
                run.assert_called_once()
                reader.return_value.close.assert_called_once_with()
                record.return_value.close.assert_called_once_with()

    def test_reconcile_refuses_bad_or_absent_reader_settings_before_opening_clients(self) -> None:
        reconcile.reset_measures()
        self.addCleanup(reconcile.reset_measures)
        for number, failure in enumerate((None, settings.WorkerSettingsError("private setting detail")), start=1):
            with (
                self.subTest(failure=failure),
                patch.object(settings, "load_settings", return_value=SimpleNamespace(reader_configured=False),
                             side_effect=failure),
                patch.object(reconcile, "PsycopgFrontendReader") as reader,
                patch.object(reconcile, "PsycopgReconcileRecord") as record,
                self.assertLogs("gideon.worker.tasks", level="INFO") as logs,
                self.assertRaises(reconcile.ReconcileFailure) as caught,
            ):
                tasks.reconcile_bindings(0)
            self.assertEqual(caught.exception.reason, "local")
            self.assertEqual(logs.output, ["INFO:gideon.worker.tasks:binding reconcile failed reason=local"])
            self.assertEqual(reconcile.read_measures().runs["failed", "local"], number)
            reader.assert_not_called()
            record.assert_not_called()

    def test_bind_task_refuses_local_without_embed_identity(self) -> None:
        doc_id = "a" * 64
        context = procrastinate.JobContext(
            app=procrastinate.App(connector=InMemoryConnector()),
            job=procrastinate.jobs.Job(id=17, queue=binding.BINDING_QUEUE, lock=doc_id,
                                      queueing_lock=None, task_name=binding.BIND_TASK),
            start_timestamp=0.0, abort_reason=lambda: None,
        )
        configuration = SimpleNamespace(embed_model=None, embed_dimensions=None, embed_space=None)
        with (
            patch.object(settings, "load_settings", return_value=configuration),
            patch.object(binding, "PsycopgBindingRecord") as record,
            patch.object(dense, "HttpxVectorStore") as vector_store,
            patch.object(lexical, "HttpxStore") as lexical_store,
            patch.object(dense, "HttpxEmbedder") as embedder,
            self.assertRaisesRegex(binding.BindingFailure, "local"),
        ):
            tasks.bind(context, "fictitious-tenant", doc_id)
        for constructor in (record, vector_store, lexical_store, embedder):
            constructor.assert_not_called()

    def test_bind_task_passes_the_rendered_identity_and_closes_clients(self) -> None:
        doc_id, tenant = "a" * 64, "fictitious-tenant"
        context = procrastinate.JobContext(
            app=procrastinate.App(connector=InMemoryConnector()),
            job=procrastinate.jobs.Job(id=17, queue=binding.BINDING_QUEUE, lock=doc_id,
                                      queueing_lock=None, task_name=binding.BIND_TASK),
            start_timestamp=0.0, abort_reason=lambda: None,
        )
        configuration = SimpleNamespace(embed_model="fictitious-model", embed_dimensions=3, embed_space="fictitious-space")
        for failure in (None, binding.BindingFailure("store"), dense.DenseFailure("local")):
            with self.subTest(failure=failure):
                record, vector_store, lexical_store, embedder = Mock(), Mock(), Mock(), Mock()
                constructor_failure = isinstance(failure, dense.DenseFailure)
                with (
                    patch.object(settings, "load_settings", return_value=configuration),
                    patch.object(binding, "PsycopgBindingRecord", return_value=record) as make_record,
                    patch.object(dense, "HttpxVectorStore", return_value=vector_store) as make_vectors,
                    patch.object(lexical, "HttpxStore", return_value=lexical_store) as make_lexical,
                    patch.object(dense, "HttpxEmbedder", return_value=embedder,
                                 side_effect=failure if constructor_failure else None) as make_embedder,
                    patch.object(binding, "bind", side_effect=failure if not constructor_failure else None) as run,
                ):
                    if failure is None:
                        tasks.bind(context, tenant, doc_id)
                    else:
                        with self.assertRaises(binding.BindingFailure) as raised:
                            tasks.bind(context, tenant, doc_id)
                        self.assertEqual(raised.exception.reason, failure.reason)
                    make_record.assert_called_once_with(worker_settings=configuration)
                    make_vectors.assert_called_once_with(configuration)
                    make_lexical.assert_called_once_with(configuration)
                    make_embedder.assert_called_once_with(configuration.embed_model, configuration.embed_dimensions, configuration)
                    if constructor_failure:
                        run.assert_not_called()
                        embedder.close.assert_not_called()
                    else:
                        run.assert_called_once_with(configuration, tenant, doc_id, context.job.id, record, vector_store, lexical_store, embedder)
                        embedder.close.assert_called_once_with()
                for client in (record, vector_store, lexical_store):
                    client.close.assert_called_once_with()

    def test_unbind_task_requires_the_space_before_opening_clients(self) -> None:
        doc_id = "a" * 64
        context = procrastinate.JobContext(
            app=procrastinate.App(connector=InMemoryConnector()),
            job=procrastinate.jobs.Job(id=17, queue=binding.BINDING_QUEUE, lock=doc_id,
                                      queueing_lock=None, task_name=binding.UNBIND_TASK),
            start_timestamp=0.0, abort_reason=lambda: None,
        )
        with (
            patch.object(settings, "load_settings", return_value=SimpleNamespace(embed_space=None)),
            patch.object(binding, "PsycopgBindingRecord") as record,
            patch.object(dense, "HttpxVectorStore") as vector_store,
            patch.object(lexical, "HttpxStore") as lexical_store,
            patch.object(dense, "HttpxEmbedder") as embedder,
            self.assertRaisesRegex(binding.BindingFailure, "local"),
        ):
            tasks.unbind(context, "fictitious-tenant", doc_id)
        for constructor in (record, vector_store, lexical_store, embedder):
            constructor.assert_not_called()

    def test_drop_homes_task_accepts_the_record_ids_and_closes_the_lock_holder_last(self) -> None:
        doc_id = hashlib.sha256(b"fictitious dropped document").hexdigest()
        drop_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, "fictitious-drop.invalid"))
        context = procrastinate.JobContext(
            app=procrastinate.App(connector=InMemoryConnector()),
            job=procrastinate.jobs.Job(id=17, queue=binding.BINDING_QUEUE, lock=doc_id,
                                      queueing_lock=None, task_name=binding.DROP_HOMES_TASK),
            start_timestamp=0.0, abort_reason=lambda: None,
        )
        arguments = {"doc_id": doc_id, "drop_id": drop_id}
        tasks.register_tasks(context.app)
        registered = context.app.tasks[binding.DROP_HOMES_TASK]
        self.assertEqual(binding.DROP_HOMES_TASK, f"{tasks.__name__}.{tasks.drop_homes.__name__}")
        for refusal in ("none", "record", "store", "run", "close"):
            with self.subTest(refusal=refusal):
                clients = Mock()
                configuration = SimpleNamespace()
                if refusal == "close":
                    clients.vectors.close.side_effect = OSError("fictitious private store")
                with (
                    patch.object(settings, "load_settings", return_value=configuration),
                    patch.object(binding, "PsycopgBindingRecord", return_value=clients.record,
                                 side_effect=binding.BindingFailure("database") if refusal == "record" else None),
                    patch.object(dense, "HttpxVectorStore", return_value=clients.vectors,
                                 side_effect=dense.DenseFailure("store") if refusal == "store" else None),
                    patch.object(binding, "drop_homes",
                                 side_effect=binding.BindingFailure("database") if refusal == "run" else None) as run,
                    patch.object(lexical, "HttpxStore") as lexical_store,
                    patch.object(dense, "HttpxEmbedder") as embedder,
                    ThreadPoolExecutor(max_workers=1) as pool,
                ):
                    future = pool.submit(registered.func, context, **arguments)
                    if refusal in ("none", "close"):
                        future.result(timeout=5)
                    else:
                        with self.assertRaises(binding.BindingFailure):
                            future.result(timeout=5)
                lexical_store.assert_not_called()
                embedder.assert_not_called()
                if refusal == "record":
                    self.assertFalse(clients.mock_calls)
                elif refusal == "store":
                    clients.record.close.assert_called_once_with()
                    clients.vectors.close.assert_not_called()
                else:
                    run.assert_called_once_with(doc_id, drop_id, context.job.id, clients.record, clients.vectors)
                    self.assertEqual(clients.mock_calls, [call.vectors.close(), call.record.close()])

    def test_drop_homes_task_refuses_bad_arguments_before_opening_a_writer(self) -> None:
        doc_id = hashlib.sha256(b"fictitious deferred home").hexdigest()
        drop_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, "invented-removal.invalid"))
        for doc, drop, job in (
            ("private document", drop_id, 1), (doc_id.upper(), drop_id, 1), (doc_id[:-1], drop_id, 1),
            (doc_id, "private file", 1), (doc_id, drop_id.upper(), 1), (doc_id, drop_id.replace("-", ""), 1),
            (doc_id, "{" + drop_id + "}", 1), (doc_id, drop_id, 0), (doc_id, drop_id, None), (doc_id, drop_id, True),
        ):
            with (
                self.subTest(doc=doc, drop=drop, job=job),
                patch.object(settings, "load_settings") as load,
                self.assertLogs(binding.logger.name, "INFO") as output,
                self.assertRaisesRegex(binding.BindingFailure, "invalid"),
            ):
                tasks.drop_homes(Mock(job=SimpleNamespace(id=job)), doc, drop)
            load.assert_not_called()
            self.assertEqual(len(output.output), 1)
            self.assertNotIn("private", output.output[0])
            self.assertNotIn(drop, output.output[0])

    def test_unbind_task_uses_no_embedder_and_closes_clients(self) -> None:
        doc_id, tenant = "a" * 64, "fictitious-tenant"
        context = procrastinate.JobContext(
            app=procrastinate.App(connector=InMemoryConnector()),
            job=procrastinate.jobs.Job(id=17, queue=binding.BINDING_QUEUE, lock=doc_id,
                                      queueing_lock=None, task_name=binding.UNBIND_TASK),
            start_timestamp=0.0, abort_reason=lambda: None,
        )
        configuration = SimpleNamespace(embed_space="fictitious-space")
        cases = (
            (True, None), (False, None), (None, None),
            (None, binding.BindingFailure("store")), (None, lexical.LexicalFailure("local")),
        )
        for removed, failure in cases:
            with self.subTest(removed=removed, failure=failure):
                record, vector_store, lexical_store = Mock(), Mock(), Mock()
                constructor_failure = isinstance(failure, lexical.LexicalFailure)
                with (
                    patch.object(settings, "load_settings", return_value=configuration),
                    patch.object(binding, "PsycopgBindingRecord", return_value=record) as make_record,
                    patch.object(dense, "HttpxVectorStore", return_value=vector_store) as make_vectors,
                    patch.object(lexical, "HttpxStore", return_value=lexical_store,
                                 side_effect=failure if constructor_failure else None) as make_lexical,
                    patch.object(dense, "HttpxEmbedder") as make_embedder,
                    patch.object(reconcile, "report_removal") as report,
                    patch.object(binding, "unbind", side_effect=failure if not constructor_failure else None) as run,
                ):
                    if failure is None:
                        run.return_value = removed
                        tasks.unbind(context, tenant, doc_id)
                    else:
                        with self.assertRaises(binding.BindingFailure) as raised:
                            tasks.unbind(context, tenant, doc_id)
                        self.assertEqual(raised.exception.reason, failure.reason)
                    if removed is True:
                        report.assert_called_once_with(tenant, doc_id)
                    else:
                        report.assert_not_called()
                    make_record.assert_called_once_with(worker_settings=configuration)
                    make_vectors.assert_called_once_with(configuration)
                    make_lexical.assert_called_once_with(configuration)
                    make_embedder.assert_not_called()
                    if constructor_failure:
                        run.assert_not_called()
                        lexical_store.close.assert_not_called()
                    else:
                        run.assert_called_once_with(configuration, tenant, doc_id, context.job.id, record, vector_store, lexical_store)
                        lexical_store.close.assert_called_once_with()
                for client in (record, vector_store):
                    client.close.assert_called_once_with()

    def test_upload_task_runs_off_the_event_loop_with_its_attempt_and_store(self) -> None:
        app = procrastinate.App(connector=InMemoryConnector())
        tasks.register_tasks(app)
        sha256 = hashlib.sha256(b"An invented upload").hexdigest()
        doc_id = upload.document_id(sha256)
        job_id = 77
        context = procrastinate.JobContext(
            app=app,
            job=procrastinate.jobs.Job(id=job_id, queue=upload.UPLOAD_QUEUE, lock=None,
                                      queueing_lock=None, task_name=upload.UPLOAD_TASK),
            start_timestamp=0.0, abort_reason=lambda: None,
        )

        with tempfile.TemporaryDirectory() as temporary:
            configuration = SimpleNamespace(
                upload_store_root=Path(temporary),
                parse_sockets=(Path(temporary) / "second.sock", Path(temporary) / "first.sock"),
                parse_client_directory=Path(temporary) / "client",
            )
            with (
                patch.object(settings, "load_settings", return_value=configuration),
                patch.object(gideon.worker.upload, "PsycopgContainerRecord") as record,
                patch.object(upload, "ingest") as ingest,
            ):
                def through_fake(
                    root: Path, sockets: tuple[Path, ...], client_directory: Path,
                    document: str, digest: str, job: int, writer: object, *, depth: int,
                    attempt: int | None,
                ) -> None:
                    self.assertIsNot(threading.current_thread(), threading.main_thread())
                    self.assertEqual((root, document, digest), (configuration.upload_store_root, doc_id, sha256))
                    self.assertIs(writer, record.return_value)
                    self.assertEqual((depth, attempt), (expected_depth, expected_attempt))
                    self.assertEqual(job, job_id)
                    self.assertEqual(sockets, configuration.parse_sockets)
                    self.assertEqual(client_directory, configuration.parse_client_directory)

                ingest.side_effect = through_fake
                with ThreadPoolExecutor(max_workers=1) as pool:
                    expected_depth, expected_attempt = 1, None
                    pool.submit(tasks.upload, context, doc_id, sha256).result(timeout=5)
                    expected_depth = 2
                    pool.submit(tasks.upload, context, doc_id, sha256, depth=expected_depth).result(timeout=5)
                    expected_depth, expected_attempt = 1, job_id + 1
                    pool.submit(tasks.upload, context, doc_id, sha256, attempt=expected_attempt).result(timeout=5)
                self.assertEqual(record.call_count, 3)
                record.assert_called_with(worker_settings=configuration)
                self.assertEqual(ingest.call_count, 3)

                ingest.side_effect = upload.UploadFailure("database")
                with self.assertRaises(upload.UploadFailure) as raised:
                    tasks.upload(context, doc_id, sha256)
                self.assertEqual(str(raised.exception), "database")

    def test_upload_refuses_settings_without_parse_sockets_or_client_directory(self) -> None:
        sha256 = hashlib.sha256(b"An invented upload").hexdigest()
        context = procrastinate.JobContext(
            app=procrastinate.App(connector=InMemoryConnector()),
            job=procrastinate.jobs.Job(id=77, queue=upload.UPLOAD_QUEUE, lock=None,
                                      queueing_lock=None, task_name=upload.UPLOAD_TASK),
            start_timestamp=0.0, abort_reason=lambda: None,
        )
        for sockets, directory in (((), Path("/fictitious/client")), ((Path("/fictitious/parse.sock"),), None)):
            with (
                self.subTest(sockets=sockets, directory=directory),
                patch.object(settings, "load_settings", return_value=SimpleNamespace(
                    upload_store_root=Path("/fictitious/cas"),
                    parse_sockets=sockets, parse_client_directory=directory,
                )),
                patch.object(gideon.worker.upload, "PsycopgContainerRecord") as record,
                patch.object(upload, "ingest") as ingest,
                self.assertRaises(upload.UploadFailure) as raised,
            ):
                tasks.upload(context, upload.document_id(sha256), sha256)
            self.assertEqual(str(raised.exception), "local")
            record.assert_not_called()
            ingest.assert_not_called()

    def test_upload_refuses_invalid_arguments_before_settings_or_record(self) -> None:
        sha256 = hashlib.sha256(b"An invented upload").hexdigest()
        for job_id, doc_id in ((None, upload.document_id(sha256)), (77, sha256)):
            context = procrastinate.JobContext(
                app=procrastinate.App(connector=InMemoryConnector()),
                job=procrastinate.jobs.Job(id=job_id, queue=upload.UPLOAD_QUEUE, lock=None,
                                          queueing_lock=None, task_name=upload.UPLOAD_TASK),
                start_timestamp=0.0, abort_reason=lambda: None,
            )
            with (
                self.subTest(job_id=job_id, doc_id=doc_id),
                patch.object(settings, "load_settings") as load,
                patch.object(gideon.worker.upload, "PsycopgContainerRecord") as record,
                self.assertRaises(upload.UploadFailure) as raised,
            ):
                tasks.upload(context, doc_id, sha256)
            self.assertEqual(str(raised.exception), "invalid")
            load.assert_not_called()
            record.assert_not_called()

    def test_dupes_job_runs_off_the_event_loop_and_passes_build_inputs(self) -> None:
        values = inputs_for()
        connector = InMemoryConnector()
        app = procrastinate.App(connector=connector)
        tasks.register_tasks(app)
        threads: list[bool] = []
        jobs: list[int] = []

        async def exercise() -> int:
            async with app.open_async():
                job = await app.configure_task(dupes.DUPES_TASK).defer_async(**values)  # type: ignore[arg-type]
                await asyncio.wait_for(
                    app.run_worker_async(
                        wait=False, listen_notify=False, queues=[dupes.DUPES_QUEUE],
                    ),
                    timeout=15,
                )
            return job

        with tempfile.TemporaryDirectory() as temporary:
            store_root, work_root = Path(temporary) / "cas", Path(temporary) / "work"
            with (
                patch.object(dupes, "PsycopgGenerations") as record_factory,
                patch.object(dupes, "FileSignatures") as signatures_factory,
                patch.object(dupes, "ProcessSketcher") as sketcher_factory,
            ):
                def through_fake(
                    inputs: Mapping[str, object], job: int,
                    record: dupes.GenerationRecord, signatures: dupes.SignatureStore,
                    sketcher: dupes.Sketcher, root: Path, *, work_root: Path,
                ) -> None:
                    threads.append(threading.current_thread() is threading.main_thread())
                    jobs.append(job)
                    self.assertEqual(inputs, {**values, "sample": None})
                    self.assertIs(record, record_factory.return_value)
                    self.assertIs(signatures, signatures_factory.return_value)
                    self.assertIs(sketcher, sketcher_factory.return_value)
                    self.assertEqual(root, store_root)
                    self.assertEqual(work_root, Path(temporary) / "work")

                with (
                    patch.object(dupes, "build", side_effect=through_fake),
                    patch.object(cas, "ROOT", store_root),
                    patch.object(staging, "WORK_ROOT", work_root),
                ):
                    job = asyncio.run(exercise())
                record_factory.assert_called_once_with()
                signatures_factory.assert_called_once_with()
                sketcher_factory.assert_called_once_with(store_root)
            self.assertEqual(connector.jobs[job]["status"], "succeeded")
            self.assertEqual(jobs, [job])
            self.assertEqual(threads, [False])

    def test_dense_jobs_run_off_the_event_loop_and_record_success_or_failure(self) -> None:
        values = dense_inputs()
        connector = InMemoryConnector()
        app = procrastinate.App(connector=connector)
        tasks.register_tasks(app)
        original_build = dense.build
        threads: list[bool] = []
        jobs: list[int] = []

        async def exercise() -> tuple[int, int]:
            async with app.open_async():
                whole = await app.configure_task(dense.DENSE_TASK).defer_async(**values)  # type: ignore[arg-type]
                failed = await app.configure_task(dense.DENSE_TASK).defer_async(**values)  # type: ignore[arg-type]
                await asyncio.wait_for(app.run_worker_async(wait=False, listen_notify=False, queues=[dense.DENSE_QUEUE]), timeout=15)
            return whole, failed

        with tempfile.TemporaryDirectory() as temporary:
            store_root, work_root = Path(temporary) / "cas", Path(temporary) / "work"
            work_root.mkdir()
            digest = hashlib.sha256(TEXT.encode()).hexdigest()
            path = cas.object_path(digest, store_root)
            path.parent.mkdir(parents=True)
            path.write_text(TEXT, encoding="utf-8")
            events: list[str] = []
            whole_store, failed_store = FakeVectorStore(events), FakeVectorStore(events)
            whole_record = FakeDenseRecord(digest, whole_store, events)
            failed_record = FakeDenseRecord(digest, failed_store, events)
            whole_embedder, failed_embedder = FakeEmbedder(events), FakeEmbedder(events)
            failed_embedder.failure = dense.DenseFailure("embed")
            records = iter((whole_record, failed_record))
            stores = iter((whole_store, failed_store))
            embedders = iter((whole_embedder, failed_embedder))

            def record_factory() -> FakeDenseRecord:
                threads.append(threading.current_thread() is threading.main_thread())
                return next(records)

            def store_factory() -> FakeVectorStore:
                threads.append(threading.current_thread() is threading.main_thread())
                return next(stores)

            def embed_factory(served_model: str, dimensions: int) -> FakeEmbedder:
                threads.append(threading.current_thread() is threading.main_thread())
                self.assertEqual((served_model, dimensions), (values["served_model"], values["dimensions"]))
                return next(embedders)

            def through_fake(
                inputs: Mapping[str, object], job: int, record: dense.GenerationRecord,
                store: dense.VectorStore, embedder: dense.Embedder, pace: dense.Pace,
                store_root: Path, *, work_root: Path,
            ) -> dense.DenseCounts:
                threads.append(threading.current_thread() is threading.main_thread())
                jobs.append(job)
                self.assertIsNone(inputs["limit"])
                self.assertNotIn("header", inputs)
                self.assertIsInstance(pace, dense.NoBackOff)
                return original_build(inputs, job, record, store, embedder, pace, store_root,
                                      work_root=work_root, monotonic=lambda: 0.0)

            with (
                patch.object(dense, "PsycopgGenerations", side_effect=record_factory),
                patch.object(dense, "HttpxVectorStore", side_effect=store_factory),
                patch.object(dense, "HttpxEmbedder", side_effect=embed_factory),
                patch.object(dense, "build", side_effect=through_fake),
                patch.object(cas, "ROOT", store_root),
                patch.object(staging, "WORK_ROOT", work_root),
            ):
                whole, failed = asyncio.run(exercise())
            self.assertEqual(threads, [False] * 8)
            self.assertEqual(jobs, [whole, failed])
            self.assertEqual(connector.jobs[whole]["status"], "succeeded")
            self.assertEqual(connector.jobs[failed]["status"], "failed")
            self.assertEqual(connector.jobs[failed]["attempts"], 1)
            self.assertIsNotNone(whole_record.finished)
            self.assertEqual(failed_record.failure, "embed")
            self.assertTrue(all(client.closed for client in (
                whole_record, failed_record, whole_store, failed_store, whole_embedder, failed_embedder,
            )))

    def test_dense_task_passes_the_limit_and_preserves_build_or_constructor_failure(self) -> None:
        context = procrastinate.JobContext(
            app=procrastinate.App(connector=InMemoryConnector()),
            job=procrastinate.jobs.Job(id=77, queue=dense.DENSE_QUEUE, lock=None,
                                      queueing_lock=None, task_name=dense.DENSE_TASK),
            start_timestamp=0.0, abort_reason=lambda: None,
        )
        values = {**dense_inputs(), "limit": 3}
        failure = dense.DenseFailure("embed")
        with (
            patch.object(dense, "PsycopgGenerations") as record_factory,
            patch.object(dense, "HttpxVectorStore") as store_factory,
            patch.object(dense, "HttpxEmbedder") as embed_factory,
            patch.object(dense, "build", side_effect=failure) as build,
            self.assertRaises(dense.DenseFailure) as raised,
        ):
            tasks.dense(context, **values)  # type: ignore[arg-type]
        self.assertIs(raised.exception, failure)
        self.assertEqual(build.call_args.args[:5], ({**values, "sample": None}, 77, record_factory.return_value,
                                                   store_factory.return_value, embed_factory.return_value))
        self.assertIsInstance(build.call_args.args[5], dense.NoBackOff)
        self.assertEqual(build.call_args.args[6], cas.ROOT)
        self.assertEqual(build.call_args.kwargs, {"work_root": staging.WORK_ROOT})
        with (
            patch.object(dense, "PsycopgGenerations") as record_factory,
            patch.object(dense, "HttpxVectorStore") as store_factory,
            patch.object(dense, "HttpxEmbedder", side_effect=failure),
            self.assertRaises(dense.DenseFailure) as raised,
        ):
            record_factory.return_value.close.side_effect = OSError("private cleanup")
            tasks.dense(context, **values)  # type: ignore[arg-type]
        self.assertIs(raised.exception, failure)
        record_factory.return_value.close.assert_called_once()
        store_factory.return_value.close.assert_called_once()

    def test_dense_task_refuses_a_missing_job_id(self) -> None:
        context = procrastinate.JobContext(
            app=procrastinate.App(connector=InMemoryConnector()),
            job=procrastinate.jobs.Job(queue=dense.DENSE_QUEUE, lock=None, queueing_lock=None,
                                      task_name=dense.DENSE_TASK),
            start_timestamp=0.0, abort_reason=lambda: None,
        )
        with self.assertRaises(dense.DenseFailure) as raised:
            tasks.dense(context, **dense_inputs())  # type: ignore[arg-type]
        self.assertEqual(raised.exception.reason, "invalid")

    def test_dense_task_passes_a_named_header_and_omits_an_absent_header(self) -> None:
        context = procrastinate.JobContext(
            app=procrastinate.App(connector=InMemoryConnector()),
            job=procrastinate.jobs.Job(id=77, queue=dense.DENSE_QUEUE, lock=None,
                                      queueing_lock=None, task_name=dense.DENSE_TASK),
            start_timestamp=0.0, abort_reason=lambda: None,
        )
        values = dense_inputs()
        with (
            patch.object(dense, "PsycopgGenerations"),
            patch.object(dense, "HttpxVectorStore"),
            patch.object(dense, "HttpxEmbedder"),
            patch.object(dense, "build") as build,
        ):
            tasks.dense(context, **{**values, "header": "h1"})  # type: ignore[arg-type]
            self.assertEqual(build.call_args.args[0], {**values, "limit": None, "sample": None, "header": "h1"})
            tasks.dense(context, **{**values, "header": None})  # type: ignore[arg-type]
            self.assertEqual(build.call_args.args[0], {**values, "limit": None, "sample": None})

    def test_lexical_jobs_run_off_the_event_loop_and_write_failure_to_the_row(self) -> None:
        inputs = inputs_for()
        threads: list[bool] = []
        jobs: list[int] = []
        original_build = lexical.build
        connector = InMemoryConnector()
        app = procrastinate.App(connector=connector)
        tasks.register_tasks(app)

        async def exercise() -> tuple[int, int]:
            async with app.open_async():
                whole = await app.configure_task(lexical.LEXICAL_TASK).defer_async(**inputs)  # type: ignore[arg-type]
                failed = await app.configure_task(lexical.LEXICAL_TASK).defer_async(**inputs)  # type: ignore[arg-type]
                await app.run_worker_async(wait=False, listen_notify=False)
            return whole, failed

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store_root, work_root = root / "cas", root / "work"
            store_root.mkdir()
            work_root.mkdir()
            digest = hashlib.sha256(TEXT.encode()).hexdigest()
            path = cas.object_path(digest, store_root)
            path.parent.mkdir(parents=True)
            path.write_text(TEXT)
            whole_record, failed_record = FakeRecord(digest), FakeRecord(digest)
            whole_store, failed_store = FakeStore(), FakeStore()
            failed_store.fail_at = "bulk"
            records = iter((whole_record, failed_record))
            stores = iter((whole_store, failed_store))

            def record_factory() -> FakeRecord:
                threads.append(threading.current_thread() is threading.main_thread())
                return next(records)

            def store_factory() -> FakeStore:
                threads.append(threading.current_thread() is threading.main_thread())
                return next(stores)

            def through_fake(
                inputs: Mapping[str, object], job: int, record: lexical.GenerationRecord,
                store: lexical.LexicalStore, store_root: Path, *, work_root: Path,
            ) -> lexical.BuildCounts:
                threads.append(threading.current_thread() is threading.main_thread())
                jobs.append(job)
                return original_build(inputs, job, record, store, store_root,
                                      work_root=work_root, monotonic=lambda: 0.0)

            with (
                patch.object(lexical, "PsycopgGenerations", side_effect=record_factory) as record_creation,
                patch.object(lexical, "HttpxStore", side_effect=store_factory) as store_creation,
                patch.object(lexical, "build", side_effect=through_fake),
                patch.object(cas, "ROOT", store_root),
                patch.object(staging, "WORK_ROOT", work_root),
            ):
                whole, failed = asyncio.run(exercise())
            self.assertEqual((record_creation.call_count, store_creation.call_count), (2, 2))
            self.assertEqual(threads, [False] * 6)
            self.assertEqual(jobs, [whole, failed])
            self.assertEqual(connector.jobs[whole]["status"], "succeeded")
            self.assertEqual(connector.jobs[failed]["status"], "failed")
            self.assertEqual(connector.jobs[failed]["attempts"], 1)
            self.assertIsNotNone(whole_record.finished)
            self.assertIsNone(whole_record.failure)
            self.assertEqual(failed_record.failure, "store")
            self.assertIsNotNone(failed_record.generation)
            assert failed_record.generation is not None
            self.assertEqual(failed_record.generation.state, "failed")
            self.assertTrue(whole_record.closed and failed_record.closed)
            self.assertTrue(whole_store.closed and failed_store.closed)

    def test_lexical_task_reraises_the_build_failure(self) -> None:
        app = procrastinate.App(connector=InMemoryConnector())
        context = procrastinate.JobContext(
            app=app,
            job=procrastinate.jobs.Job(
                id=77, queue=lexical.LEXICAL_QUEUE, lock=None,
                queueing_lock=None, task_name=lexical.LEXICAL_TASK,
            ),
            start_timestamp=0.0,
            abort_reason=lambda: None,
        )
        failure = lexical.LexicalFailure("store")
        with (
            patch.object(lexical, "PsycopgGenerations") as record_creation,
            patch.object(lexical, "HttpxStore") as store_creation,
            patch.object(lexical, "build", side_effect=failure),
            self.assertRaises(lexical.LexicalFailure) as raised,
        ):
            tasks.lexical(context, **inputs_for())  # type: ignore[arg-type]
        self.assertIs(raised.exception, failure)
        record_creation.return_value.fail.assert_not_called()
        store_creation.return_value.close.assert_not_called()

    def test_lexical_task_refuses_malformed_shared_fields_in_build(self) -> None:
        """A missing or unknown field passes the task and the job's grammar refuses it."""

        context = procrastinate.JobContext(
            app=procrastinate.App(connector=InMemoryConnector()),
            job=procrastinate.jobs.Job(id=77, queue=lexical.LEXICAL_QUEUE, lock=None,
                                      queueing_lock=None, task_name=lexical.LEXICAL_TASK),
            start_timestamp=0.0, abort_reason=lambda: None,
        )
        missing = inputs_for()
        del missing["courts"]
        unknown = {**inputs_for(), "fictitious_extra": "unexpected"}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for values in (missing, unknown):
                with self.subTest(fields=values.keys()):
                    record = FakeRecord(hashlib.sha256(TEXT.encode()).hexdigest())
                    store = FakeStore()
                    with (
                        patch.object(lexical, "PsycopgGenerations", return_value=record),
                        patch.object(lexical, "HttpxStore", return_value=store),
                        patch.object(cas, "ROOT", root),
                        patch.object(staging, "WORK_ROOT", root),
                        self.assertRaises(lexical.LexicalFailure) as raised,
                    ):
                        tasks.lexical(context, **values)  # type: ignore[arg-type]
                    self.assertEqual(raised.exception.reason, "invalid")
                    self.assertEqual(record.failure, "invalid")
                    self.assertTrue(record.closed and store.closed)

    def test_dense_task_refuses_malformed_shared_fields_in_build(self) -> None:
        context = procrastinate.JobContext(
            app=procrastinate.App(connector=InMemoryConnector()),
            job=procrastinate.jobs.Job(id=77, queue=dense.DENSE_QUEUE, lock=None,
                                      queueing_lock=None, task_name=dense.DENSE_TASK),
            start_timestamp=0.0, abort_reason=lambda: None,
        )
        missing = dense_inputs()
        del missing["courts"]
        unknown = {**dense_inputs(), "fictitious_extra": "unexpected"}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for values in (missing, unknown):
                with self.subTest(fields=values.keys()):
                    events: list[str] = []
                    store = FakeVectorStore(events)
                    record = FakeDenseRecord(hashlib.sha256(TEXT.encode()).hexdigest(), store, events)
                    embedder = FakeEmbedder(events)
                    with (
                        patch.object(dense, "PsycopgGenerations", return_value=record),
                        patch.object(dense, "HttpxVectorStore", return_value=store),
                        patch.object(dense, "HttpxEmbedder", return_value=embedder),
                        patch.object(cas, "ROOT", root),
                        patch.object(staging, "WORK_ROOT", root),
                        self.assertRaises(dense.DenseFailure) as raised,
                    ):
                        tasks.dense(context, **values)  # type: ignore[arg-type]
                    self.assertEqual(raised.exception.reason, "invalid")
                    self.assertEqual(record.failure, "invalid")
                    self.assertTrue(record.closed and store.closed and embedder.closed)

    def test_dupes_task_refuses_malformed_shared_fields_in_build(self) -> None:
        context = procrastinate.JobContext(
            app=procrastinate.App(connector=InMemoryConnector()),
            job=procrastinate.jobs.Job(id=77, queue=dupes.DUPES_QUEUE, lock=None,
                                      queueing_lock=None, task_name=dupes.DUPES_TASK),
            start_timestamp=0.0, abort_reason=lambda: None,
        )
        missing = inputs_for()
        del missing["courts"]
        unknown = {**inputs_for(), "fictitious_extra": "unexpected"}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for values in (missing, unknown):
                with self.subTest(fields=values.keys()):
                    record = FixtureRecord((), ())
                    signatures = CheckedSignatures(record)
                    sketcher = InProcessSketcher(root)
                    with (
                        patch.object(dupes, "PsycopgGenerations", return_value=record),
                        patch.object(dupes, "FileSignatures", return_value=signatures),
                        patch.object(dupes, "ProcessSketcher", return_value=sketcher),
                        patch.object(signatures, "close", wraps=signatures.close) as close_signatures,
                        patch.object(cas, "ROOT", root),
                        patch.object(staging, "WORK_ROOT", root),
                        self.assertRaises(dupes.DupesFailure) as raised,
                    ):
                        tasks.dupes(context, **values)  # type: ignore[arg-type]
                    self.assertEqual(raised.exception.reason, "invalid")
                    self.assertEqual(record.failure, "invalid")
                    self.assertTrue(record.closed and sketcher.closed)
                    close_signatures.assert_called_once_with(remove=True)

    def test_host_deferred_index_arguments_reach_the_matching_build(self) -> None:
        """Each host defer's arguments, read back as the queue stores them, run its task."""

        host = QueueHost()
        rendered = test_index_record.RENDERED
        app = procrastinate.App(connector=InMemoryConnector())
        with (
            patch.object(lexical, "PsycopgGenerations"),
            patch.object(lexical, "HttpxStore"),
            patch.object(dense, "PsycopgGenerations"),
            patch.object(dense, "HttpxVectorStore"),
            patch.object(dense, "HttpxEmbedder"),
            patch.object(dupes, "PsycopgGenerations"),
            patch.object(dupes, "FileSignatures"),
            patch.object(dupes, "ProcessSketcher"),
        ):
            for selection in (None, sample_inputs()):
                inputs = replace(test_index_record.inputs_for(), sample=selection)
                dense_scope = replace(test_index_dense_host.dense_inputs(), sample=selection)
                if selection is not None:
                    inputs = replace(inputs, name=sample.sample_name(inputs.name))
                    space = header.embedding_space(dense_scope.embedding_space, "h1")
                    dense_scope = replace(dense_scope, name=sample.sample_name(f"{dense_scope.name}-h1"),
                                          embedding_space=space, header="h1")
                for module, task, defer, defaults in (
                    (lexical, tasks.lexical, partial(defer_lexical, host, rendered, inputs), {"sample": None}),
                    (dense, tasks.dense, partial(defer_dense, host, rendered, dense_scope,
                                                 limit=3 if selection is not None else None),
                     {"sample": None, "limit": None}),
                    (dupes, tasks.dupes, partial(defer_dupes, host, rendered, inputs), {"sample": None}),
                ):
                    with (
                        self.subTest(task=task.__name__, sample=selection is not None),
                        patch.object(gideon.host.worker, "defer", return_value=JOB_ID) as enqueue,
                        patch.object(module, "build") as build,
                    ):
                        self.assertEqual(defer(), JOB_ID)
                        enqueue.assert_called_once()
                        queued = enqueue.call_args.kwargs
                        context = procrastinate.JobContext(
                            app=app,
                            job=procrastinate.jobs.Job(id=JOB_ID, queue=queued["queue"], lock=None,
                                                      queueing_lock=None, task_name=queued["task"]),
                            start_timestamp=0.0, abort_reason=lambda: None,
                        )
                        arguments = json.loads(json.dumps(queued["args"]))
                        task(context, **arguments)
                        build.assert_called_once()
                        self.assertEqual(build.call_args.args[0], {**defaults, **arguments})
                        self.assertEqual(build.call_args.args[1], JOB_ID)

    def test_index_task_signatures_do_not_repeat_the_shared_fields(self) -> None:
        fields = job_arguments(test_index_record.inputs_for()).keys()
        for task in (tasks.lexical, tasks.dense, tasks.dupes):
            with self.subTest(task=task.__name__):
                self.assertFalse(fields & inspect.signature(task).parameters.keys())

    def test_caselaw_task_files_and_reraises_a_job_failure(self) -> None:
        app = procrastinate.App(connector=InMemoryConnector())
        tasks.register_tasks(app)
        registered = app.tasks[caselaw.CASELAW_TASK]
        self.assertEqual(registered.queue, caselaw.CASELAW_QUEUE)
        self.assertTrue(registered.pass_context)
        self.assertIsNone(registered.retry_strategy)
        self.assertFalse(inspect.iscoroutinefunction(tasks.caselaw))

        job_id = 77
        label = "corpus-2099-01-01"
        snapshot = "fiction-2099-01-02"
        court = "fictioncourt"
        courts = {court: {"level": "circuit", "circuit": "ca6", "state": None}}
        context = procrastinate.JobContext(
            app=app,
            job=procrastinate.jobs.Job(
                id=job_id, queue=caselaw.CASELAW_QUEUE, lock=None,
                queueing_lock=None, task_name=caselaw.CASELAW_TASK,
            ),
            start_timestamp=0.0,
            abort_reason=lambda: None,
        )
        map_input = {"path": "fictional-map.csv.bz2", "sha256": "a" * 64}
        failure = caselaw.CaselawFailure("store")
        with (
            patch.object(caselaw, "PsycopgRecord") as record_factory,
            patch.object(caselaw, "ingest", side_effect=failure) as ingest,
            patch.object(caselaw, "write_job_failure") as file_failure,
            self.assertRaises(caselaw.CaselawFailure) as raised,
        ):
            tasks.caselaw(context, label, snapshot, court, courts=courts, map_input=map_input,
                          pipeline=worker.PIPELINE_VERSION)
        self.assertIs(raised.exception, failure)
        ingest.assert_called_once_with(
            staging.WORK_ROOT, cas.ROOT,
            label, snapshot, court, None, job_id, record_factory.return_value,
            courts=courts, pipeline=worker.PIPELINE_VERSION, map_input=map_input, snapshots_root=tasks.SNAPSHOTS_ROOT,
        )
        file_failure.assert_called_once_with(
            staging.WORK_ROOT, label, snapshot, court, job_id, failure,
        )

    def test_agreement_job_runs_off_event_loop_and_files_failure(self) -> None:
        label = "corpus-2099-01-01"
        snapshot = "fictional-dump-2099-01-01"
        court = "court1"
        input = {"path": "citation-map.csv.bz2", "sha256": "0" * 64}
        threads: list[bool] = []

        def fail(*_args: object, **_kwargs: object) -> None:
            threads.append(threading.current_thread() is threading.main_thread())
            raise agreement.AgreementFailure("malformed", table=agreement.AGREEMENT_TABLE)

        with tempfile.TemporaryDirectory() as temporary:
            work_root = Path(temporary) / "work"
            (work_root / label / "fictional-dump").mkdir(parents=True)
            app = procrastinate.App(connector=InMemoryConnector())
            job_id = 77
            context = procrastinate.JobContext(
                app=app,
                job=procrastinate.jobs.Job(
                    id=job_id, queue=agreement.AGREEMENT_QUEUE, lock=None,
                    queueing_lock=None, task_name=agreement.AGREEMENT_TASK,
                ),
                start_timestamp=0.0,
                abort_reason=lambda: None,
            )

            failures: list[agreement.AgreementFailure] = []

            def exercise() -> None:
                try:
                    tasks.agreement(context, label, snapshot, court, input, worker.PIPELINE_VERSION)
                except agreement.AgreementFailure as failure:
                    failures.append(failure)

            with (
                patch.object(agreement, "agreement", side_effect=fail) as measure,
                patch.object(agreement, "PsycopgEdges"),
                patch.object(staging, "WORK_ROOT", work_root),
            ):
                thread = threading.Thread(target=exercise)
                thread.start()
                thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual([failure.reason for failure in failures], ["malformed"])
            self.assertEqual(threads, [False])
            self.assertEqual(measure.call_args.kwargs["pipeline"], worker.PIPELINE_VERSION)
            failure_path = (
                work_root / label / "fictional-dump"
                / f"{court}.{agreement.AGREEMENT_FAILURE_NAME}"
            )
            value = json.loads(failure_path.read_text())
            self.assertEqual((value["job"], value["court"], value["reason"], value["table"]),
                             (job_id, court, "malformed", agreement.AGREEMENT_TABLE))

    def test_overruled_task_runs_off_event_loop_and_files_its_failure(self) -> None:
        app = procrastinate.App(connector=InMemoryConnector())
        tasks.register_tasks(app)
        registered = app.tasks[overruled.OVERRULED_TASK]
        self.assertEqual(registered.queue, overruled.OVERRULED_QUEUE)
        self.assertTrue(registered.pass_context)
        self.assertIsNone(registered.queueing_lock)
        self.assertIsNone(registered.retry_strategy)
        self.assertFalse(inspect.iscoroutinefunction(tasks.overruled))
        label = "corpus-2099-01-03"
        snapshot = "treatment-2099-01-01"
        caselaw_snapshot = "fictional-dump-2099-01-02"
        input = {"path": "decisions-overruled.html", "sha256": "a" * 64}
        job_id = 77
        context = procrastinate.JobContext(
            app=app,
            job=procrastinate.jobs.Job(
                id=job_id, queue=overruled.OVERRULED_QUEUE, lock=None,
                queueing_lock=None, task_name=overruled.OVERRULED_TASK,
            ),
            start_timestamp=0.0, abort_reason=lambda: None,
        )
        threads: list[bool] = []
        failures: list[overruled.OverruledFailure] = []
        failure = overruled.OverruledFailure("malformed", table="decisions-overruled.html")

        def fail(*_args: object, **_kwargs: object) -> None:
            threads.append(threading.current_thread() is threading.main_thread())
            raise failure

        def exercise() -> None:
            try:
                tasks.overruled(context, label, snapshot, caselaw_snapshot, "scotus", input)
            except overruled.OverruledFailure as exc:
                failures.append(exc)

        with tempfile.TemporaryDirectory() as temporary:
            work_root = Path(temporary) / "work"
            whole = work_root / label / "treatment"
            whole.mkdir(parents=True)
            with (
                patch.object(overruled, "overruled", side_effect=fail) as run_job,
                patch.object(overruled, "PsycopgRecord") as record,
                patch.object(staging, "WORK_ROOT", work_root),
            ):
                thread = threading.Thread(target=exercise)
                thread.start()
                thread.join(2)
                self.assertFalse(thread.is_alive())
            self.assertEqual(threads, [False])
            self.assertEqual(failures, [failure])
            run_job.assert_called_once_with(
                tasks.SNAPSHOTS_ROOT, work_root, label, snapshot, caselaw_snapshot,
                "scotus", input, job_id, record.return_value,
            )
            value = json.loads((whole / "overruled-failed.json").read_text())
            self.assertEqual((value["job"], value["court"], value["reason"], value["table"]),
                             (job_id, "scotus", "malformed", "decisions-overruled.html"))

    def test_overruled_task_requires_a_job_id_before_opening_the_record(self) -> None:
        context = procrastinate.JobContext(
            app=procrastinate.App(connector=InMemoryConnector()),
            job=procrastinate.jobs.Job(
                id=None, queue=overruled.OVERRULED_QUEUE, lock=None,
                queueing_lock=None, task_name=overruled.OVERRULED_TASK,
            ),
            start_timestamp=0.0, abort_reason=lambda: None,
        )
        with (patch.object(overruled, "PsycopgRecord") as record,
              self.assertRaises(overruled.OverruledFailure) as raised):
            tasks.overruled(context, "corpus-2099-01-03", "treatment-2099-01-01",
                            "fictional-dump-2099-01-02", "scotus",
                            {"path": "decisions-overruled.html", "sha256": "a" * 64})
        self.assertEqual(raised.exception.reason, "invalid")
        record.assert_not_called()

    def test_stage_jobs_run_off_the_event_loop_and_a_failure_is_filed(self) -> None:
        snapshot = "fictions-2099-01-02"
        threads: list[bool] = []
        original_stage = staging.stage

        with tempfile.TemporaryDirectory() as temporary:
            snapshots = Path(temporary) / "snapshots"
            work = Path(temporary) / "work"
            dump = snapshots / snapshot
            dump.mkdir(parents=True)
            work.mkdir()
            bodies = {
                "courts": b"id,note\ncourt1,fictitious selected\n",
                "dockets": b"id,court_id\nd1,court1\n",
                "opinion-clusters": b"id,docket_id\ncl1,d1\n",
                "citations": b"cluster_id,note\ncl1,fictitious citation\n",
                "opinions": b"cluster_id,note\ncl1,fictitious opinion\n",
            }
            inputs: dict[str, dict[str, str]] = {}
            for table, body in bodies.items():
                path = dump / f"{table}.csv.bz2"
                compressed = bz2.compress(body)
                path.write_bytes(compressed)
                digest = hashlib.sha256(compressed).hexdigest()
                inputs[table] = {"path": path.name, "sha256": digest}
                fetch.write_record(
                    path.with_name(path.name + fetch.RECORD_SUFFIX),
                    fetch.FetchRecord(
                        "whole", fetch.KEPT_FORM, "archive.example.test", f"/{path.name}",
                        None, None, len(compressed), len(compressed), len(compressed),
                        digest, "2099-01-02T00:00:00+00:00", 3, 0.0, 0,
                    ),
                )

            def in_thread(*args: object, **kwargs: object) -> staging.StageRecord:
                threads.append(threading.current_thread() is threading.main_thread())
                return original_stage(*args, **kwargs)  # type: ignore[arg-type]

            connector = InMemoryConnector()
            app = procrastinate.App(connector=connector)
            tasks.register_tasks(app)

            async def exercise() -> tuple[int, int]:
                async with app.open_async():
                    whole = await app.configure_task(staging.STAGE_TASK).defer_async(
                        label="corpus-2099-01-03", snapshot=snapshot,
                        courts=["court1"], inputs=inputs,  # type: ignore[arg-type]
                    )
                    missing = await app.configure_task(staging.STAGE_TASK).defer_async(
                        label="corpus-2099-01-04", snapshot=snapshot,
                        courts=["absent"], inputs=inputs,  # type: ignore[arg-type]
                    )
                    await app.run_worker_async(wait=False, listen_notify=False)
                return whole, missing

            with (
                patch.object(staging, "stage", new=in_thread),
                patch.object(tasks, "SNAPSHOTS_ROOT", snapshots),
                patch.object(staging, "WORK_ROOT", work),
            ):
                whole, missing = asyncio.run(exercise())
            self.assertEqual(connector.jobs[whole]["status"], "succeeded")
            self.assertEqual(connector.jobs[missing]["status"], "failed")
            self.assertEqual(threads, [False, False])
            record_path = work / "corpus-2099-01-03/fictions" / staging.STAGE_RECORD_NAME
            self.assertEqual(staging.read_record(record_path).job, whole)  # type: ignore[union-attr]
            failure_path = work / "corpus-2099-01-04" / f"fictions.{staging.STAGE_FAILURE_NAME}"
            failure = json.loads(failure_path.read_text())
            self.assertEqual((failure["job"], failure["reason"], failure["court"]),
                             (missing, "unknown-court", "absent"))

    def test_fetch_jobs_run_off_the_event_loop_and_a_failure_is_filed(self) -> None:
        body = b"Fictitious queued corpus object."
        threads: list[bool] = []
        original_transfer = fetch.transfer

        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("missing"):
                return httpx.Response(404)
            return httpx.Response(200, stream=Unread(body))

        def through_fake(
            root: Path, destination: str, url: str, form: str, job: int
        ) -> fetch.FetchRecord:
            threads.append(threading.current_thread() is threading.main_thread())
            return original_transfer(
                root, destination, url, form, job,
                client_factory=lambda: httpx.Client(transport=httpx.MockTransport(respond)),
            )

        connector = InMemoryConnector()
        app = procrastinate.App(connector=connector)
        tasks.register_tasks(app)

        async def exercise() -> tuple[int, int]:
            async with app.open_async():
                whole = await app.configure_task(fetch.FETCH_TASK).defer_async(
                    destination="fictions-2026-09-30/whole",
                    url="https://archive.example.test/whole", form=fetch.KEPT_FORM,
                )
                missing = await app.configure_task(fetch.FETCH_TASK).defer_async(
                    destination="fictions-2026-09-30/missing",
                    url="https://archive.example.test/missing", form=fetch.KEPT_FORM,
                )
                await app.run_worker_async(wait=False, listen_notify=False)
            return whole, missing

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with (
                patch.object(tasks, "transfer", side_effect=through_fake),
                patch.object(tasks, "SNAPSHOTS_ROOT", root),
            ):
                whole, missing = asyncio.run(exercise())
            self.assertEqual(connector.jobs[whole]["status"], "succeeded")
            self.assertEqual(connector.jobs[missing]["status"], "failed")
            self.assertEqual(threads, [False, False],
                             "Fix: keep the fetch task synchronous, so the queue runs it "
                             "in a thread and the heartbeat's loop stays free.")
            self.assertEqual((root / "fictions-2026-09-30/whole").read_bytes(), body)
            failure = fetch.read_failure(
                root / ("fictions-2026-09-30/missing" + fetch.FAILURE_SUFFIX)
            )
            assert failure is not None
            self.assertEqual((failure.job, failure.reason, failure.status),
                             (missing, "upstream-status", 404))

    def test_verify_job_runs_without_hold_and_with_injected_sleep(self) -> None:
        for hold in (None, 7):
            with self.subTest(hold=hold):
                connector = InMemoryConnector()
                app = procrastinate.App(connector=connector)
                tasks.register_tasks(app)
                sleep = AsyncMock()

                async def exercise(
                    app: procrastinate.App, hold: int | None, sleep: AsyncMock
                ) -> int:
                    async with app.open_async():
                        configured = app.configure_task(tasks.VERIFY_TASK)
                        kwargs = {} if hold is None else {"hold_seconds": hold}
                        job_id = await configured.defer_async(**kwargs)
                        with patch.object(tasks, "asyncio", SimpleNamespace(sleep=sleep)):
                            await app.run_worker_async(wait=False, listen_notify=False)
                    return job_id

                job_id = asyncio.run(exercise(app, hold, sleep))
                self.assertEqual(
                    connector.jobs[job_id]["status"], "succeeded",
                    "Fix: register and execute the verify task through the queue.",
                )
                if hold is None:
                    sleep.assert_not_awaited()
                else:
                    sleep.assert_awaited_once_with(hold)

    def test_stalled_job_is_retried_and_live_job_is_left_doing(self) -> None:
        connector = InMemoryConnector()
        app = procrastinate.App(connector=connector)
        tasks.register_tasks(app)

        async def exercise() -> None:
            defer = app.configure_task("fixture.job", queue="fixture")
            stalled_id = await defer.defer_async()
            live_id = await defer.defer_async()
            stalled_worker = await app.job_manager.register_worker()
            stalled_job = await app.job_manager.fetch_job(None, stalled_worker)
            self.assertIsNotNone(stalled_job)
            live_worker = await app.job_manager.register_worker()
            live_job = await app.job_manager.fetch_job(None, live_worker)
            self.assertIsNotNone(live_job)
            connector.workers[stalled_worker] = (
                procrastinate.utils.utcnow()
                - datetime.timedelta(seconds=tasks.STALLED_SECONDS + 1)
            )
            context = procrastinate.JobContext(
                app=app,
                job=app.tasks[tasks.RECOVERY_TASK].configure().job,
                start_timestamp=0.0,
                abort_reason=lambda: None,
            )
            await tasks.retry_stalled_jobs(context, 0)
            self.assertEqual(
                connector.jobs[stalled_id]["status"], "todo",
                "Fix: retry jobs held by workers with stale heartbeats.",
            )
            self.assertEqual(connector.jobs[stalled_id]["attempts"], 1)
            self.assertIn(
                "deferred_for_retry",
                [event["type"] for event in connector.events[stalled_id]],
            )
            self.assertEqual(
                connector.jobs[live_id]["status"], "doing",
                "Fix: leave work owned by a live worker untouched.",
            )
            self.assertEqual(connector.jobs[live_id]["attempts"], 0)

        asyncio.run(exercise())

    def test_a_retry_refused_by_its_queueing_lock_does_not_stop_the_pass(self) -> None:
        app = procrastinate.App(connector=InMemoryConnector())
        tasks.register_tasks(app)
        first = SimpleNamespace(id=1)
        second = SimpleNamespace(id=2)
        retried: list[int] = []

        async def retry_job(job: SimpleNamespace) -> None:
            if job is first:
                raise procrastinate.exceptions.UniqueViolation(
                    constraint_name="procrastinate_jobs_queueing_lock_idx_v1",
                    queueing_lock=tasks.RECOVERY_LOCK,
                )
            retried.append(job.id)

        context = SimpleNamespace(app=SimpleNamespace(job_manager=SimpleNamespace(
            get_stalled_jobs=AsyncMock(return_value=[first, second]),
            retry_job=retry_job,
        )))
        asyncio.run(tasks.retry_stalled_jobs(context, 0))  # type: ignore[arg-type]
        self.assertEqual(
            retried, [2],
            "Fix: a stalled job whose queueing lock is held must not stop the recovery pass.",
        )


if __name__ == "__main__":
    unittest.main()
