"""Queue worker tasks for verification, recovery, uploads, corpus work, and index builds."""

import asyncio
import logging
import time
from collections.abc import Mapping
from contextlib import suppress
from typing import Final, Literal, cast

import procrastinate
from procrastinate.exceptions import UniqueViolation

import gideon.host.cas
import gideon.worker.dense
import gideon.worker.dupes
import gideon.worker.regroup
import gideon.worker.upload

from . import agreement as citation_agreement
from . import binding, reconcile, room, settings, staging
from . import caselaw as document_ingest
from . import lexical as lexical_build
from . import overruled as listed_overrulings
from .fetch import (
    FETCH_QUEUE,
    FETCH_TASK,
    SNAPSHOTS_ROOT,
    FetchFailure,
    transfer,
    write_job_failure,
)
from .staging import STAGE_QUEUE, STAGE_TASK

VERIFY_TASK: Final = "gideon.worker.tasks.verify"
VERIFY_QUEUE: Final = "verify"
RECOVERY_TASK: Final = "gideon.worker.tasks.retry_stalled_jobs"
RECOVERY_QUEUE: Final = "maintenance"
# exempt: one-minute recovery bounds the time a stopped job waits to run again.
RECOVERY_CRON: Final = "* * * * *"
RECOVERY_LOCK: Final = "retry_stalled_jobs"
# exempt: thirty seconds allows several missed ten-second worker heartbeats.
STALLED_SECONDS: Final = 30

_LOGGER = logging.getLogger(__name__)


async def verify(hold_seconds: float = 0) -> None:
    """Hold one queue job open when requested by an operator proof."""

    if hold_seconds:
        await asyncio.sleep(hold_seconds)


async def retry_stalled_jobs(context: procrastinate.JobContext, timestamp: int) -> None:
    """Return jobs held by stalled workers to the queue."""

    del timestamp
    stalled = await context.app.job_manager.get_stalled_jobs(
        seconds_since_heartbeat=STALLED_SECONDS
    )
    for job in stalled:
        try:
            await context.app.job_manager.retry_job(job)
        except UniqueViolation:
            # A job under the same queueing lock already waits, so this one
            # stays doing and is retried by a later pass once that one has run;
            # the rest of this pass goes on.
            _LOGGER.info("stalled job %d waits for its queueing lock", job.id)


def fetch(
    context: procrastinate.JobContext, destination: str, url: str, form: str,
) -> None:
    """Run a file transfer outside the worker's event loop."""

    job_id = context.job.id
    if job_id is None:
        raise FetchFailure("invalid")
    try:
        transfer(SNAPSHOTS_ROOT, destination, url, form, job_id)
    except FetchFailure as failure:
        write_job_failure(SNAPSHOTS_ROOT, destination, form, job_id, failure)
        raise


def stage(
    context: procrastinate.JobContext, label: str, snapshot: str,
    courts: list[str], inputs: dict[str, dict[str, str]],
) -> None:
    """Stage a pinned snapshot outside the worker's event loop."""

    job_id = context.job.id
    if job_id is None:
        raise staging.StageFailure("invalid")
    try:
        staging.stage(
            SNAPSHOTS_ROOT, staging.WORK_ROOT, label, snapshot, courts, inputs, job_id,
        )
    except staging.StageFailure as failure:
        staging.write_job_failure(staging.WORK_ROOT, label, snapshot, job_id, failure)
        raise


def caselaw(
    context: procrastinate.JobContext, label: str, snapshot: str,
    court: str, limit: int | None = None,
    courts: Mapping[str, Mapping[str, object]] | None = None,
    *, pipeline: str, map_input: dict[str, str] | None = None,
) -> None:
    """Ingest one staged court outside the worker's event loop."""

    job_id = context.job.id
    if job_id is None:
        raise document_ingest.CaselawFailure("invalid")
    try:
        document_ingest.ingest(
            staging.WORK_ROOT, gideon.host.cas.ROOT,
            label, snapshot, court, limit, job_id, document_ingest.PsycopgRecord(),
            courts=courts, pipeline=pipeline, map_input=map_input, snapshots_root=SNAPSHOTS_ROOT,
        )
    except document_ingest.CaselawFailure as failure:
        document_ingest.write_job_failure(
            staging.WORK_ROOT, label, snapshot, court, job_id, failure,
        )
        raise


def upload(
    context: procrastinate.JobContext, doc_id: str, sha256: str, *, depth: int | None = None,
    attempt: int | None = None,
) -> None:
    """Process one uploaded document outside the worker's event loop."""

    job_id = context.job.id
    if job_id is None:
        raise gideon.worker.upload.UploadFailure("invalid")
    if depth is None:
        depth = 1
    gideon.worker.upload.validate_arguments(doc_id, sha256, job_id, depth, attempt)
    try:
        configuration = settings.load_settings()
    except settings.WorkerSettingsError:
        raise gideon.worker.upload.UploadFailure("local") from None
    if not configuration.parse_sockets or configuration.parse_client_directory is None:
        raise gideon.worker.upload.UploadFailure("local")
    gideon.worker.upload.ingest(
        configuration.upload_store_root, configuration.parse_sockets, configuration.parse_client_directory,
        doc_id, sha256, job_id,
        gideon.worker.upload.PsycopgContainerRecord(worker_settings=configuration),
        depth=depth, attempt=attempt,
    )


def reconcile_bindings(timestamp: int) -> None:
    """Reconcile frontend memberships outside the worker's event loop."""

    del timestamp
    try:
        _reconcile_bindings()
    except reconcile.ReconcileFailure as exc:
        _LOGGER.info("binding reconcile failed reason=%s", exc.reason)
        raise


def _reconcile_bindings() -> None:
    try:
        configuration = settings.load_settings()
    except settings.WorkerSettingsError:
        reconcile.record_failure("local")
        raise reconcile.ReconcileFailure("local") from None
    if not configuration.reader_configured:
        reconcile.record_failure("local")
        raise reconcile.ReconcileFailure("local")
    reader = reconcile.PsycopgFrontendReader(configuration)
    record = None
    try:
        record = reconcile.PsycopgReconcileRecord(worker_settings=configuration)
        reconcile.run(reader, record)
    finally:
        for client in (record, reader):
            if client is not None:
                with suppress(Exception):
                    client.close()


def read_room(timestamp: int) -> None:
    """Refresh the search room reading outside the worker's event loop."""

    del timestamp
    try:
        _read_room()
    except room.RoomFailure as exc:
        # The queue's log filter keeps an exception's class alone, so the reason is logged here.
        _LOGGER.info("search room reading failed reason=%s", exc.reason)
        raise


def _read_room() -> None:
    try:
        configuration = settings.load_settings()
    except settings.WorkerSettingsError:
        raise room.RoomFailure("local") from None
    record = room.PsycopgRoomRecord(worker_settings=configuration)
    store = None
    try:
        try:
            store = gideon.worker.dense.HttpxVectorStore(configuration)
        except gideon.worker.dense.DenseFailure as exc:
            raise room.RoomFailure("local" if exc.reason == "local" else "store") from None
        room.take_reading(configuration, record, store)
    finally:
        for client in (store, record):
            if client is not None:
                with suppress(Exception):
                    client.close()


def bind(context: procrastinate.JobContext, kb_id: str, doc_id: str) -> None:
    """Write one matter binding outside the worker's event loop."""

    _binding_task(context, kb_id, doc_id, "bind")


def fill(context: procrastinate.JobContext, kb_id: str, doc_id: str) -> None:
    """Fill one indexed binding outside the worker's event loop."""

    _binding_task(context, kb_id, doc_id, "fill")


def unbind(context: procrastinate.JobContext, kb_id: str, doc_id: str) -> None:
    """Remove one matter binding outside the worker's event loop."""

    if _binding_task(context, kb_id, doc_id, "unbind") is True:
        reconcile.report_removal(kb_id, doc_id)


def drop_homes(context: procrastinate.JobContext, doc_id: str, drop_id: str) -> None:
    """Close the writer session even on a failed drop so another upload can proceed."""

    job_id = context.job.id
    started = time.monotonic()
    clients: list[binding.BindingRecord | binding.VectorStore] = []
    try:
        try:
            binding.validate_drop(doc_id, drop_id, job_id)
            configuration = settings.load_settings()
            record = binding.PsycopgBindingRecord(worker_settings=configuration)
            clients.append(record)
            vector_store = gideon.worker.dense.HttpxVectorStore(configuration)
            clients.append(vector_store)
        except (binding.BindingFailure, settings.WorkerSettingsError, gideon.worker.dense.DenseFailure) as exc:
            failure = (exc if isinstance(exc, binding.BindingFailure)
                       else binding.BindingFailure("local") if isinstance(exc, settings.WorkerSettingsError)
                       else binding.store_failure(exc))
            binding.log_drop(job_id, doc_id, failure, time.monotonic() - started)
            raise failure from None
        binding.drop_homes(doc_id, drop_id, job_id, record, vector_store)
    finally:
        for client in reversed(clients):
            with suppress(Exception):
                client.close()


def regroup(context: procrastinate.JobContext, kb_id: str) -> None:
    """Recompute one tenant's groups outside the worker's event loop."""

    job_id = context.job.id
    clients: list[gideon.worker.regroup.RegroupRecord | gideon.worker.regroup.MatterStore] = []
    try:
        try:
            configuration = settings.load_settings()
            record = gideon.worker.regroup.PsycopgRegroupRecord(worker_settings=configuration)
            clients.append(record)
            vector_store = gideon.worker.dense.HttpxVectorStore(configuration)
            clients.append(vector_store)
            lexical_store = lexical_build.HttpxStore(configuration)
            clients.append(lexical_store)
        except (settings.WorkerSettingsError, gideon.worker.dense.DenseFailure, lexical_build.LexicalFailure) as exc:
            failure = gideon.worker.regroup.failure_of(exc)
            _LOGGER.info("regroup job_id=%s reason=%s", job_id if type(job_id) is int else "-", failure.reason)
            raise failure from None
        gideon.worker.regroup.regroup(configuration, kb_id, job_id, record, vector_store, lexical_store)
    finally:
        for client in reversed(clients):
            with suppress(Exception):
                client.close()


def _binding_task(
    context: procrastinate.JobContext, kb_id: str, doc_id: str, operation: Literal["bind", "unbind", "fill"],
) -> bool | None:
    job_id = context.job.id
    started = time.monotonic()
    clients: list[binding.BindingRecord | binding.VectorStore | binding.LexicalStore | gideon.worker.dense.Embedder] = []
    try:
        try:
            if type(job_id) is not int or job_id < 1:
                raise binding.BindingFailure("invalid")
            binding.validate_arguments(kb_id, doc_id)
            configuration = settings.load_settings()
            if configuration.embed_space is None or (operation != "unbind" and (
                configuration.embed_model is None or configuration.embed_dimensions is None
            )):
                raise binding.BindingFailure("local")
            record = binding.PsycopgBindingRecord(worker_settings=configuration)
            clients.append(record)
            vector_store = gideon.worker.dense.HttpxVectorStore(configuration)
            clients.append(vector_store)
            lexical_store = lexical_build.HttpxStore(configuration)
            clients.append(lexical_store)
            if operation != "unbind":
                embedder = gideon.worker.dense.HttpxEmbedder(cast(str, configuration.embed_model),
                                                            cast(int, configuration.embed_dimensions), configuration)
                clients.append(embedder)
        except (binding.BindingFailure, settings.WorkerSettingsError,
                gideon.worker.dense.DenseFailure, lexical_build.LexicalFailure) as exc:
            failure = (exc if isinstance(exc, binding.BindingFailure)
                       else binding.BindingFailure("local") if isinstance(exc, settings.WorkerSettingsError)
                       else binding.store_failure(exc))
            binding.log_failure(operation, job_id, doc_id, failure, time.monotonic() - started)
            raise failure from None
        if operation != "unbind":
            write = binding.bind if operation == "bind" else binding.fill
            write(configuration, kb_id, doc_id, job_id, record, vector_store, lexical_store, embedder)
            return None
        return binding.unbind(configuration, kb_id, doc_id, job_id, record, vector_store, lexical_store)
    finally:
        for client in reversed(clients):
            with suppress(Exception):
                client.close()


def agreement(
    context: procrastinate.JobContext, label: str, snapshot: str,
    court: str, input: dict[str, str], pipeline: str,
) -> None:
    """Measure one staged court outside the worker's event loop."""

    job_id = context.job.id
    if job_id is None:
        raise citation_agreement.AgreementFailure("invalid")
    try:
        citation_agreement.agreement(
            SNAPSHOTS_ROOT, staging.WORK_ROOT, label, snapshot, court,
            input, job_id, citation_agreement.PsycopgEdges(),
            pipeline=pipeline,
        )
    except citation_agreement.AgreementFailure as failure:
        citation_agreement.write_job_failure(
            staging.WORK_ROOT, label, snapshot, court, job_id, failure,
        )
        raise


def overruled(
    context: procrastinate.JobContext, label: str, snapshot: str,
    caselaw_snapshot: str, court: str, input: dict[str, str],
) -> None:
    """Resolve the captured list outside the worker's event loop."""

    job_id = context.job.id
    if job_id is None:
        raise listed_overrulings.OverruledFailure("invalid")
    try:
        listed_overrulings.overruled(
            SNAPSHOTS_ROOT, staging.WORK_ROOT, label, snapshot, caselaw_snapshot,
            court, input, job_id, listed_overrulings.PsycopgRecord(),
        )
    except listed_overrulings.OverruledFailure as failure:
        listed_overrulings.write_job_failure(
            staging.WORK_ROOT, label, snapshot, court, job_id, failure,
        )
        raise


def lexical(
    context: procrastinate.JobContext, *, sample: Mapping[str, object] | None = None,
    **fields: object,
) -> None:
    """Build a lexical generation outside the worker's event loop."""

    job_id = context.job.id
    if job_id is None:
        raise lexical_build.LexicalFailure("invalid")
    lexical_build.build(
        {**fields, "sample": sample},
        job_id, lexical_build.PsycopgGenerations(),
        lexical_build.HttpxStore(), gideon.host.cas.ROOT,
        work_root=staging.WORK_ROOT,
    )


def dense(
    context: procrastinate.JobContext, served_model: str, dimensions: int,
    limit: int | None = None, *, sample: Mapping[str, object] | None = None, header: str | None = None,
    **fields: object,
) -> None:
    """Build a dense generation outside the worker's event loop."""

    job_id = context.job.id
    if job_id is None:
        raise gideon.worker.dense.DenseFailure("invalid")
    record = gideon.worker.dense.PsycopgGenerations()
    store = None
    try:
        store = gideon.worker.dense.HttpxVectorStore()
        embedder = gideon.worker.dense.HttpxEmbedder(served_model, dimensions)
    except BaseException:
        # A constructor refusal must survive cleanup of already-created clients.
        for client in (record, store):
            if client is not None:
                with suppress(Exception):
                    client.close()
        raise
    inputs: dict[str, object] = {
        **fields,
        "served_model": served_model, "dimensions": dimensions, "limit": limit,
        "sample": sample,
    }
    if header is not None:
        inputs["header"] = header
    gideon.worker.dense.build(
        inputs, job_id, record, store, embedder, gideon.worker.dense.NoBackOff(),
        gideon.host.cas.ROOT, work_root=staging.WORK_ROOT,
    )


def dupes(
    context: procrastinate.JobContext, *, sample: Mapping[str, object] | None = None,
    **fields: object,
) -> None:
    """Cluster a generation outside the worker's event loop."""

    job_id = context.job.id
    if job_id is None:
        raise gideon.worker.dupes.DupesFailure("invalid")
    gideon.worker.dupes.build(
        {**fields, "sample": sample},
        job_id, gideon.worker.dupes.PsycopgGenerations(),
        gideon.worker.dupes.FileSignatures(),
        gideon.worker.dupes.ProcessSketcher(gideon.host.cas.ROOT),
        gideon.host.cas.ROOT, work_root=staging.WORK_ROOT,
    )


def register_tasks(app: procrastinate.App, *, reader_configured: bool = False) -> None:
    """Register verification, maintenance, and synchronous document and index jobs."""

    app.task(name=VERIFY_TASK, queue=VERIFY_QUEUE)(verify)
    task = app.task(
        name=RECOVERY_TASK,
        queue=RECOVERY_QUEUE,
        queueing_lock=RECOVERY_LOCK,
        pass_context=True,
    )(retry_stalled_jobs)
    app.periodic(cron=RECOVERY_CRON)(task)
    reading = app.task(
        name=room.ROOM_TASK,
        queue=RECOVERY_QUEUE,
        queueing_lock=room.ROOM_LOCK,
        priority=room.ROOM_PRIORITY,
        retry=False,
    )(read_room)
    app.periodic(cron=room.ROOM_CRON)(reading)
    reconciliation = app.task(
        name=reconcile.RECONCILE_TASK,
        queue=reconcile.RECONCILE_QUEUE,
        queueing_lock=reconcile.RECONCILE_QUEUEING_LOCK,
        lock=reconcile.RECONCILE_LOCK,
        priority=reconcile.RECONCILE_PRIORITY,
        retry=False,
    )(reconcile_bindings)
    if reader_configured:
        app.periodic(cron=reconcile.RECONCILE_CRON)(reconciliation)
    app.task(
        name=FETCH_TASK,
        queue=FETCH_QUEUE,
        pass_context=True,
        retry=False,
    )(fetch)
    app.task(
        name=STAGE_TASK,
        queue=STAGE_QUEUE,
        pass_context=True,
        retry=False,
    )(stage)
    app.task(
        name=document_ingest.CASELAW_TASK,
        queue=document_ingest.CASELAW_QUEUE,
        pass_context=True,
        retry=False,
    )(caselaw)
    app.task(
        name=citation_agreement.AGREEMENT_TASK,
        queue=citation_agreement.AGREEMENT_QUEUE,
        pass_context=True,
        retry=False,
    )(agreement)
    app.task(
        name=listed_overrulings.OVERRULED_TASK,
        queue=listed_overrulings.OVERRULED_QUEUE,
        pass_context=True,
        retry=False,
    )(overruled)
    app.task(
        name=lexical_build.LEXICAL_TASK,
        queue=lexical_build.LEXICAL_QUEUE,
        pass_context=True,
        retry=False,
    )(lexical)
    app.task(
        name=gideon.worker.dense.DENSE_TASK,
        queue=gideon.worker.dense.DENSE_QUEUE,
        pass_context=True,
        retry=False,
    )(dense)
    app.task(
        name=gideon.worker.dupes.DUPES_TASK,
        queue=gideon.worker.dupes.DUPES_QUEUE,
        pass_context=True,
        retry=False,
    )(dupes)
    app.task(
        name=gideon.worker.upload.UPLOAD_TASK,
        queue=gideon.worker.upload.UPLOAD_QUEUE,
        priority=gideon.worker.upload.UPLOAD_PRIORITY,
        pass_context=True,
        retry=False,
    )(upload)
    app.task(
        name=binding.FILL_TASK,
        queue=binding.BINDING_QUEUE,
        priority=binding.FILL_PRIORITY,
        pass_context=True,
        retry=False,
    )(fill)
    app.task(
        name=binding.BIND_TASK,
        queue=binding.BINDING_QUEUE,
        priority=binding.BINDING_PRIORITY,
        pass_context=True,
        retry=False,
    )(bind)
    app.task(
        name=binding.UNBIND_TASK,
        queue=binding.BINDING_QUEUE,
        priority=binding.BINDING_PRIORITY,
        pass_context=True,
        retry=False,
    )(unbind)
    app.task(
        name=binding.DROP_HOMES_TASK,
        queue=binding.BINDING_QUEUE,
        priority=binding.BINDING_PRIORITY,
        pass_context=True,
        retry=False,
    )(drop_homes)
    # The defer supplies the execution lock for this tenant.
    app.task(
        name=gideon.worker.regroup.REGROUP_TASK,
        queue=gideon.worker.regroup.REGROUP_QUEUE,
        priority=gideon.worker.regroup.REGROUP_PRIORITY,
        pass_context=True,
        retry=procrastinate.RetryStrategy(
            wait=gideon.worker.regroup.RETRY_WAIT,
            retry_exceptions={gideon.worker.regroup.TransientRegroupFailure},
        ),
    )(regroup)
