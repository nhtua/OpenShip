"""Task-input authority races on an isolated, disposable PostgreSQL schema."""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.artifacts.models import Artifact
from src.openship.capabilities.catalog import list_capability_manifests
from src.openship.capabilities.contracts import CapabilityRef, ExecutionConfig
from src.openship.config import settings
from src.openship.execution.gateway import ToolGateway
from src.openship.execution.publication import ToolPublicationError
from src.openship.messaging.models import MessageTransportState
from src.openship.messaging.outbox import enqueue_run
from src.openship.providers.control import InvocationControl
from src.openship.runs.models import Run, RunJob
from src.openship.runs.queue import claim_run, reconcile_expired
from src.openship.runs.sessions.eligibility import STATE_VERSION
from src.openship.runs.sessions.models import ConversationSession
from src.openship.runs.tasks.contracts import TaskPlan, TaskStep
from src.openship.runs.tasks.inputs import bind_task_input
from src.openship.runs.tasks.models import (
    TaskInputBinding,
    TaskPlanRecord,
    TaskRecord,
    TaskRunBinding,
    TaskStepAttempt,
)
from src.openship.sandboxes.tool import prepare_execution
from tests.integration.postgres import bounded_postgres_url
from tests.sandboxes.test_tool import Lane
from tests.test_task_input_bindings import _prior_run, _v6_task

_SCHEMA_PREFIX = "task_input_authority_"


def test_cleanup_refuses_schema_outside_owned_namespace():
    class UnexpectedEngine:
        def begin(self):
            pytest.fail("cleanup must not connect for a non-owned schema")

    with pytest.raises(ValueError, match="outside this test's namespace"):
        _drop_owned_schema(UnexpectedEngine(), "public", created=True)


def _drop_owned_schema(engine, schema: str, *, created: bool) -> None:
    if created:
        if re.fullmatch(r"task_input_authority_[0-9a-f]{32}", schema) is None:
            raise ValueError("refusing to drop a schema outside this test's namespace")
        with engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))


def _run_bounded_workers(
    worker_ids,
    worker,
    finished,
    *,
    cancel,
    timeout=20,
    start_thread=None,
    join_thread=None,
    sessions_closed=None,
    authorize_cleanup=None,
    on_unterminated=None,
):
    """Bound worker cleanup; require each attempted worker's explicit exit ack."""
    completions = {worker_id: threading.Event() for worker_id in worker_ids}

    def acknowledged_worker(worker_id):
        try:
            worker(worker_id)
        finally:
            completions[worker_id].set()

    threads = [
        threading.Thread(target=acknowledged_worker, args=(worker_id,), daemon=True)
        for worker_id in worker_ids
    ]
    start = start_thread or (lambda thread: thread.start())
    join = join_thread or (lambda thread, wait: thread.join(timeout=wait))
    is_sessions_closed = sessions_closed or (lambda: True)
    attempted = []
    primary_error = None
    primary_traceback = None
    cleanup_errors = []

    def cancel_workers():
        try:
            cancel()
        except BaseException as error:  # noqa: BLE001
            cleanup_errors.append(error)

    def join_workers(candidates):
        for thread in candidates:
            try:
                join(thread, 12)
            except BaseException as error:  # noqa: BLE001
                cleanup_errors.append(error)

    def exit_proof():
        unacknowledged = [
            worker_id for worker_id in attempted if not completions[worker_id].is_set()
        ]
        try:
            closed = is_sessions_closed()
        except BaseException as error:  # noqa: BLE001
            cleanup_errors.append(error)
            closed = False
        return unacknowledged, closed

    try:
        for worker_id, thread in zip(worker_ids, threads, strict=True):
            # Include the worker before invoking start: a start callback can
            # raise after the OS thread has begun running.
            attempted.append(worker_id)
            start(thread)
        if not finished.wait(timeout=timeout):
            raise TimeoutError(f"workers did not finish within {timeout} seconds")
    except BaseException as error:  # noqa: BLE001
        primary_error = error
        primary_traceback = error.__traceback__
        cancel_workers()

    candidates = [threads[worker_ids.index(worker_id)] for worker_id in attempted]
    join_workers(candidates)
    unacknowledged, closed = exit_proof()
    if unacknowledged or not closed or cleanup_errors:
        cancel_workers()
        join_workers(candidates)
        unacknowledged, closed = exit_proof()

    if unacknowledged or not closed:
        blocker = None
        if on_unterminated is not None:
            try:
                blocker = on_unterminated(
                    [
                        threads[worker_ids.index(worker_id)]
                        for worker_id in unacknowledged
                    ]
                )
            except BaseException as error:  # noqa: BLE001
                cleanup_errors.append(error)
        names = ", ".join(unacknowledged) or "session context"
        detail = f"{names}; {blocker}" if blocker else names
        failure = RuntimeError(
            "could not prove owned worker/session exit; preserving schema and engine: "
            f"{detail}"
        )
        cause = primary_error or (cleanup_errors[0] if cleanup_errors else None)
        if cause is not None:
            for error in cleanup_errors:
                failure.add_note(f"cleanup operation also failed: {error!r}")
            raise failure from cause
        raise failure

    if authorize_cleanup is not None:
        authorize_cleanup()
    if primary_error is not None:
        for error in cleanup_errors:
            primary_error.add_note(f"worker cleanup retry observed: {error!r}")
        raise primary_error.with_traceback(primary_traceback)
    if cleanup_errors:
        failure = cleanup_errors[0]
        for error in cleanup_errors[1:]:
            failure.add_note(f"additional worker cleanup failure: {error!r}")
        raise failure
    return threads


@pytest.fixture
def authority_pg(tmp_path, monkeypatch):
    service_url = os.environ.get("TEST_POSTGRES_URL")
    if not service_url:
        pytest.skip("TEST_POSTGRES_URL is required for PostgreSQL authority evidence")
    parsed = make_url(bounded_postgres_url(service_url))
    schema = f"{_SCHEMA_PREFIX}{uuid.uuid4().hex}"
    admin = create_engine(parsed)
    created = False
    lane_engine = None
    old_database_url = settings.database_url
    try:
        with admin.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        created = True
        options = parsed.query.get("options", "")
        lane_url = parsed.update_query_dict(
            {"options": f"{options} -c search_path={schema}".strip()},
            append=False,
        ).render_as_string(hide_password=False)
        lane_engine = create_engine(lane_url)
        with lane_engine.begin() as connection:
            assert (
                connection.execute(text("SELECT current_schema()")).scalar_one()
                == schema
            )
            connection.execute(
                text(
                    f'CREATE TABLE "{schema}".alembic_version '
                    "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
                )
            )
        api_root = Path(__file__).parents[2]
        ini = tmp_path / "alembic.ini"
        ini.write_text(
            f"[alembic]\nscript_location = {api_root / 'alembic'}\n"
            f"sqlalchemy.url = {lane_url.replace('%', '%%')}\n"
            "[loggers]\nkeys = root,sqlalchemy,alembic\n"
            "[handlers]\nkeys = console\n[formatters]\nkeys = generic\n"
            "[logger_root]\nlevel = WARN\nhandlers = console\n"
            "[logger_sqlalchemy]\nlevel = WARN\nhandlers =\nqualname = sqlalchemy.engine\n"
            "[logger_alembic]\nlevel = WARN\nhandlers =\nqualname = alembic\n"
            "[handler_console]\nclass = StreamHandler\nargs = (sys.stderr,)\n"
            "[formatter_generic]\nformat = %(levelname)-5.5s [%(name)s] %(message)s\n"
        )
        migrated = subprocess.run(
            [sys.executable, "-m", "alembic", "-c", str(ini), "upgrade", "head"],
            cwd=api_root,
            env={**os.environ, "PYTHONPATH": f"{api_root / 'src'}:{api_root}"},
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        assert migrated.returncode == 0, migrated.stderr
        monkeypatch.setattr(settings, "database_url", lane_url)
        yield sessionmaker(bind=lane_engine, expire_on_commit=False), lane_engine
    finally:
        settings.database_url = old_database_url
        cleanup_safe = lane_engine is None or getattr(
            lane_engine, "_q3_worker_schema_cleanup_safe", True
        )
        if lane_engine is not None and cleanup_safe:
            lane_engine.dispose()
        if cleanup_safe:
            _drop_owned_schema(admin, schema, created=created)
        admin.dispose()


def test_worker_start_failure_waits_for_owned_session_exit():
    barrier = threading.Barrier(2)
    finished = threading.Event()
    session_exits = []
    worker_errors = []
    threads = []
    start_count = 0
    exit_lock = threading.Lock()

    @contextmanager
    def owned_session():
        try:
            yield
        finally:
            with exit_lock:
                session_exits.append(True)
                finished.set()

    def worker(_worker_id):
        try:
            with owned_session():
                barrier.wait(timeout=2)
        except BaseException as error:  # noqa: BLE001
            worker_errors.append(error)

    def start_thread(thread):
        nonlocal start_count
        threads.append(thread)
        start_count += 1
        thread.start()
        if start_count == 1:
            raise RuntimeError("injected partial-start failure after first start")

    with pytest.raises(RuntimeError, match="injected partial-start failure"):
        _run_bounded_workers(
            ("worker-a", "worker-b"),
            worker,
            finished,
            cancel=barrier.abort,
            start_thread=start_thread,
        )

    assert len(session_exits) == 1
    assert len(worker_errors) == 1
    assert isinstance(worker_errors[0], threading.BrokenBarrierError)
    assert len(threads) == 1
    assert all(thread.daemon for thread in threads)
    assert all(not thread.is_alive() for thread in threads)


def test_worker_timeout_cancels_and_joins_before_returning():
    entered = threading.Event()
    release = threading.Event()
    session_exited = threading.Event()
    finished = threading.Event()
    threads = []

    @contextmanager
    def owned_session():
        try:
            yield
        finally:
            session_exited.set()

    def worker(_worker_id):
        try:
            with owned_session():
                entered.set()
                release.wait(timeout=5)
        finally:
            finished.set()

    def cancel_owned_worker():
        release.set()

    def start_thread(thread):
        threads.append(thread)
        thread.start()

    with pytest.raises(TimeoutError, match="workers did not finish"):
        _run_bounded_workers(
            ("worker-a",),
            worker,
            finished,
            cancel=cancel_owned_worker,
            timeout=0.01,
            start_thread=start_thread,
        )

    assert entered.is_set()
    assert session_exited.is_set()
    assert len(threads) == 1
    assert threads[0].daemon
    assert not threads[0].is_alive()


def test_join_error_on_original_failure_proves_exit_before_authorizing_cleanup():
    barrier = threading.Barrier(2)
    finished = threading.Event()
    session_exited = threading.Event()
    cleanup_allowed = {"value": False}
    threads = []
    injected_join_error = {"pending": True}

    @contextmanager
    def owned_session():
        try:
            yield
        finally:
            session_exited.set()

    def worker(_worker_id):
        try:
            with owned_session():
                barrier.wait(timeout=2)
        except threading.BrokenBarrierError:
            pass
        finally:
            finished.set()

    def start_thread(thread):
        threads.append(thread)
        thread.start()
        if len(threads) == 1:
            raise RuntimeError("injected partial-start failure")

    def join_thread(thread, timeout):
        if injected_join_error["pending"]:
            injected_join_error["pending"] = False
            raise KeyboardInterrupt("injected join interruption")
        thread.join(timeout=timeout)

    def authorize_after_exit_proof():
        assert session_exited.is_set()
        assert all(not thread.is_alive() for thread in threads)
        cleanup_allowed["value"] = True

    with pytest.raises(RuntimeError, match="injected partial-start failure") as failure:
        _run_bounded_workers(
            ("worker-a", "worker-b"),
            worker,
            finished,
            cancel=barrier.abort,
            start_thread=start_thread,
            join_thread=join_thread,
            sessions_closed=session_exited.is_set,
            authorize_cleanup=authorize_after_exit_proof,
        )

    assert "injected join interruption" in " ".join(failure.value.__notes__)
    assert session_exited.is_set()
    assert all(not thread.is_alive() for thread in threads)
    assert cleanup_allowed["value"]


def test_join_error_after_completion_event_still_proves_exit():
    finished = threading.Event()
    session_exited = threading.Event()
    cleanup_allowed = {"value": False}
    threads = []
    interrupted = {"pending": True}

    @contextmanager
    def owned_session():
        try:
            yield
        finally:
            session_exited.set()

    def worker(_worker_id):
        try:
            with owned_session():
                pass
        finally:
            finished.set()

    def start_thread(thread):
        threads.append(thread)
        thread.start()

    def interrupted_join(thread, timeout):
        thread.join(timeout=timeout)
        if interrupted["pending"]:
            interrupted["pending"] = False
            raise KeyboardInterrupt("injected completion-path join interruption")

    def authorize_after_exit_proof():
        assert session_exited.is_set()
        assert all(not thread.is_alive() for thread in threads)
        cleanup_allowed["value"] = True

    with pytest.raises(KeyboardInterrupt, match="completion-path join interruption"):
        _run_bounded_workers(
            ("worker-a",),
            worker,
            finished,
            cancel=lambda: None,
            start_thread=start_thread,
            join_thread=interrupted_join,
            sessions_closed=session_exited.is_set,
            authorize_cleanup=authorize_after_exit_proof,
        )

    assert session_exited.is_set()
    assert len(threads) == 1
    assert not threads[0].is_alive()
    assert cleanup_allowed["value"]


def test_false_stopped_flag_with_empty_backend_map_does_not_authorize_cleanup():
    entered_session = threading.Event()
    release_session = threading.Event()
    session_exited = threading.Event()
    finished = threading.Event()
    active_backends = {}
    cleanup_allowed = {"value": False}
    threads = []

    @contextmanager
    def owned_session():
        try:
            entered_session.set()
            yield
        finally:
            session_exited.set()

    def worker(_worker_id):
        try:
            with owned_session():
                # Reproduce the vulnerable interval: Session exists, but the
                # backend-registration map is still empty.
                release_session.wait(timeout=5)
        finally:
            finished.set()

    def start_thread(thread):
        threads.append(thread)
        thread.start()

    def emulate_py311_interrupted_join(thread, _timeout):
        # CPython 3.11's interrupted join can set Thread._is_stopped while the
        # target still runs. Keep the real worker/context alive and emulate
        # only the resulting false is_alive() report.
        thread.is_alive = lambda: False

    def quarantine(unacknowledged):
        assert len(unacknowledged) == 1
        assert session_exited.is_set() is False
        assert not active_backends
        assert not cleanup_allowed["value"]

    try:
        with pytest.raises(RuntimeError, match="preserving schema and engine"):
            _run_bounded_workers(
                ("worker-a",),
                worker,
                finished,
                cancel=lambda: None,
                timeout=0.01,
                start_thread=start_thread,
                join_thread=emulate_py311_interrupted_join,
                sessions_closed=lambda: not active_backends,
                authorize_cleanup=lambda: cleanup_allowed.update(value=True),
                on_unterminated=quarantine,
            )
        assert entered_session.is_set()
        assert not session_exited.is_set()
        assert not active_backends
        assert not cleanup_allowed["value"]
        assert threads[0].is_alive() is False  # deliberately unreliable signal
    finally:
        release_session.set()
        assert finished.wait(timeout=2)
        del threads[0].is_alive
        threads[0].join(timeout=2)
    assert session_exited.is_set()
    assert not cleanup_allowed["value"]


def test_unterminated_worker_keeps_schema_cleanup_quarantined():
    entered = threading.Event()
    release = threading.Event()
    session_exited = threading.Event()
    finished = threading.Event()
    cleanup_allowed = {"value": False}
    schema_engine = SimpleNamespace(_q3_worker_schema_cleanup_safe=False)
    quarantine_observations = []
    threads = []

    @contextmanager
    def owned_session():
        try:
            yield
        finally:
            session_exited.set()

    def worker(_worker_id):
        try:
            with owned_session():
                entered.set()
                release.wait(timeout=5)
        finally:
            finished.set()

    def start_thread(thread):
        threads.append(thread)
        thread.start()

    def interrupted_join(_thread, _timeout):
        raise RuntimeError("injected owned-worker join failure")

    def quarantine(survivors):
        assert len(survivors) == 1
        assert not session_exited.is_set()
        assert not cleanup_allowed["value"]
        assert not schema_engine._q3_worker_schema_cleanup_safe
        quarantine_observations.append(True)

    try:
        with pytest.raises(RuntimeError, match="preserving schema and engine"):
            _run_bounded_workers(
                ("worker-a",),
                worker,
                finished,
                cancel=lambda: None,
                timeout=0.01,
                start_thread=start_thread,
                join_thread=interrupted_join,
                sessions_closed=session_exited.is_set,
                authorize_cleanup=lambda: setattr(
                    schema_engine, "_q3_worker_schema_cleanup_safe", True
                ),
                on_unterminated=quarantine,
            )
        assert entered.is_set()
        assert quarantine_observations == [True]
        assert not cleanup_allowed["value"]
        assert not session_exited.is_set()
        assert not schema_engine._q3_worker_schema_cleanup_safe
    finally:
        release.set()
        assert finished.wait(timeout=2)
        threads[0].join(timeout=2)
    assert session_exited.is_set()
    assert not cleanup_allowed["value"]
    assert not schema_engine._q3_worker_schema_cleanup_safe


@pytest.mark.postgres
@pytest.mark.parametrize("repeat", range(3))
def test_competing_queue_workers_have_one_persisted_session_owner(
    authority_pg, tmp_path, repeat
):
    del repeat
    factory, _engine = authority_pg
    lane = Lane(tmp_path, session_factory=factory)
    try:
        lane.run.status = "completed"
        session = ConversationSession(
            conversation_id=lane.conversation.id,
            project_id=lane.project.id,
            epoch=1,
            graph_version=6,
            state_version=STATE_VERSION,
            status="active",
        )
        lane.db.add(session)
        lane.db.flush()
        run = Run(
            conversation_id=lane.conversation.id,
            project_id=lane.project.id,
            session_id=session.id,
            client_request_id=str(uuid.uuid4()),
            status="queued",
            kind="chat",
            graph_version=6,
            fence=0,
        )
        lane.db.add(run)
        lane.db.flush()
        job = RunJob(run_id=run.id, available_at=datetime.now(UTC))
        lane.db.add(job)
        lane.db.flush()

        transport = lane.db.get(MessageTransportState, 1)
        assert transport is not None
        transport.active = True
        transport.execution_open = True
        generation = job.dispatch_generation
        epoch = transport.transport_epoch
        enqueue_run(lane.db, run.id, generation, epoch=epoch)
        lane.db.commit()

        barrier = threading.Barrier(2)
        finished = threading.Event()
        outcomes = []
        failures = []
        active_backends = {}
        outcome_lock = threading.Lock()
        application_prefix = f"q3a-{uuid.uuid4().hex}"

        def worker(worker_id):
            backend = None
            try:
                with factory() as db:
                    db.execute(text("SET statement_timeout = '10000ms'"))
                    application_name = f"{application_prefix}-{worker_id}"
                    db.execute(
                        text("SELECT set_config('application_name', :name, false)"),
                        {"name": application_name},
                    )
                    backend_pid = db.execute(
                        text("SELECT pg_backend_pid()")
                    ).scalar_one()
                    backend = (backend_pid, application_name)
                    with outcome_lock:
                        active_backends[backend_pid] = application_name
                    barrier.wait(timeout=10)
                    decision = claim_run(
                        db,
                        run_id=run.id,
                        generation=generation,
                        epoch=epoch,
                        worker_id=worker_id,
                        lease_seconds=300,
                    )
                    with outcome_lock:
                        outcomes.append((worker_id, backend_pid, decision))
            except BaseException as error:  # noqa: BLE001
                with outcome_lock:
                    failures.append(error)
                try:
                    barrier.abort()
                except threading.BrokenBarrierError:
                    pass
            finally:
                if backend is not None:
                    with outcome_lock:
                        active_backends.pop(backend[0], None)
                if len(outcomes) + len(failures) == 2:
                    finished.set()

        def cancel_owned_workers():
            if not finished.is_set():
                barrier.abort()
            with outcome_lock:
                owned_backends = tuple(active_backends.items())
            if owned_backends:
                with _engine.connect() as cancel_db:
                    cancel_db.execute(text("SET statement_timeout = '5000ms'"))
                    for backend_pid, application_name in owned_backends:
                        cancel_db.execute(
                            text(
                                "SELECT pg_cancel_backend(activity.pid) "
                                "FROM pg_stat_activity AS activity "
                                "WHERE activity.pid=:pid "
                                "AND activity.application_name=:application_name"
                            ),
                            {
                                "pid": backend_pid,
                                "application_name": application_name,
                            },
                        )

        def quarantine_schema_if_workers_survive(_survivors):
            _engine._q3_worker_schema_cleanup_safe = False
            with outcome_lock:
                owned_pids = tuple(active_backends)
            return f"active owned PostgreSQL backend PIDs={owned_pids}"

        # The fixture must preserve this UUID schema unless the worker helper
        # proves every started thread and its owned session context have exited.
        _engine._q3_worker_schema_cleanup_safe = False
        workers = _run_bounded_workers(
            ("q3a-worker-a", "q3a-worker-b"),
            worker,
            finished,
            cancel=cancel_owned_workers,
            timeout=20,
            sessions_closed=lambda: not active_backends,
            authorize_cleanup=lambda: setattr(
                _engine, "_q3_worker_schema_cleanup_safe", True
            ),
            on_unterminated=quarantine_schema_if_workers_survive,
        )
        assert all(thread.daemon for thread in workers)
        assert not failures, [repr(error) for error in failures]
        assert len(outcomes) == 2
        assert len({pid for _, pid, _ in outcomes}) == 2

        winners = [
            (worker_id, decision)
            for worker_id, _, decision in outcomes
            if decision.kind == "claimed"
        ]
        losers = [
            (worker_id, decision)
            for worker_id, _, decision in outcomes
            if decision.kind != "claimed"
        ]
        assert len(winners) == 1
        assert len(losers) == 1
        winner_id, winner = winners[0]
        loser_id, loser = losers[0]
        assert winner.claim is not None
        assert winner.claim.worker_id == winner_id
        assert loser_id != winner_id
        assert loser.kind == "defer"
        assert loser.code is None
        assert loser.claim is None

        with factory() as verify:
            persisted_run = verify.get(Run, run.id)
            persisted_job = verify.query(RunJob).filter_by(run_id=run.id).one()
            persisted_session = verify.get(ConversationSession, session.id)
            assert persisted_run.status == "running"
            assert persisted_run.fence == winner.claim.fence
            assert persisted_job.fence == winner.claim.fence
            assert persisted_job.owner_id == winner_id
            assert persisted_job.lease_until is not None
            persisted_lease = persisted_job.lease_until
            expected_lease = winner.claim.lease_until
            persisted_lease_utc = (
                persisted_lease.replace(tzinfo=UTC)
                if persisted_lease.tzinfo is None
                else persisted_lease.astimezone(UTC)
            )
            expected_lease_utc = (
                expected_lease.replace(tzinfo=UTC)
                if expected_lease.tzinfo is None
                else expected_lease.astimezone(UTC)
            )
            assert persisted_lease_utc == expected_lease_utc
            assert persisted_session.owner_run_id == run.id
            assert persisted_session.owner_fence == winner.claim.fence
            assert persisted_session.status == "active"
    finally:
        lane.db.close()


@pytest.mark.postgres
def test_direct_bind_commits_away_from_caller_state(
    authority_pg, tmp_path, monkeypatch
):
    factory, _engine = authority_pg
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", tmp_path / "store")
    lane = Lane(tmp_path, session_factory=factory)
    try:
        task = _v6_task(lane, monkeypatch)
        producer = _prior_run(lane)
        first = lane.store_artifact(b"direct binding success")
        refused_artifact = lane.store_artifact(b"direct binding refusal")
        first.originating_run_id = producer.id
        refused_artifact.originating_run_id = producer.id
        lane.db.commit()
        original_title = lane.conversation.title
        lane.conversation.title = "caller-owned pending edit"

        def reference(artifact):
            return ArtifactRef(
                id=artifact.id,
                sha256=artifact.sha256,
                size_bytes=artifact.size_bytes,
                media_type=artifact.media_type,
            )

        binding = bind_task_input(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=1,
            step_id="analyze",
            artifact=reference(first),
            purpose="data",
        )
        with factory() as fresh:
            persisted = fresh.get(TaskInputBinding, binding.id)
            assert persisted is not None
            assert persisted.artifact == reference(first)
            assert persisted.task_id == task.id
            assert persisted.plan_revision == 1
            assert persisted.plan_id is not None
            assert persisted.plan_digest == task.digest
            pinned_session = fresh.get(ConversationSession, persisted.session_id)
            assert pinned_session is not None
            assert persisted.session_epoch == pinned_session.epoch
            assert persisted.producer_run_id == producer.id
            assert persisted.artifact_sha256 == reference(first).sha256
            assert persisted.artifact_size_bytes == reference(first).size_bytes
            assert persisted.artifact_media_type == reference(first).media_type
            assert fresh.get(type(lane.conversation), lane.conversation.id).title == (
                original_title
            )
        assert lane.conversation.title == "caller-owned pending edit"
        assert lane.db.is_modified(lane.conversation)

        inputs = __import__(
            "src.openship.runs.tasks.inputs", fromlist=["_verify_artifact_bytes"]
        )
        verify_bytes = inputs._verify_artifact_bytes

        def change_plan_after_bytes(row, artifact_ref):
            verify_bytes(row, artifact_ref)
            with factory.begin() as concurrent:
                concurrent.execute(
                    text("UPDATE task_records SET digest=:digest WHERE id=:id"),
                    {"id": task.id, "digest": "f" * 64},
                )

        monkeypatch.setattr(inputs, "_verify_artifact_bytes", change_plan_after_bytes)
        with pytest.raises(HTTPException) as refused:
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                artifact=reference(refused_artifact),
                purpose="data",
            )
        assert refused.value.detail["error"]["code"] in {
            "task_input_authority_changed",
            "task_input_step_unapproved",
        }
        with factory() as fresh:
            assert (
                fresh.query(TaskInputBinding)
                .filter_by(task_id=task.id, artifact_id=refused_artifact.id)
                .count()
                == 0
            )
            assert fresh.get(type(lane.conversation), lane.conversation.id).title == (
                original_title
            )
        assert lane.db.is_active
        assert lane.conversation.title == "caller-owned pending edit"
        assert lane.db.is_modified(lane.conversation)
    finally:
        lane.db.close()


@pytest.mark.postgres
def test_plan_change_during_artifact_io_refuses_without_binding(
    authority_pg, tmp_path, monkeypatch
):
    factory, engine = authority_pg
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", tmp_path / "store")
    lane = Lane(tmp_path, session_factory=factory)
    try:
        task = _v6_task(lane, monkeypatch)
        producer = _prior_run(lane)
        artifact = lane.store_artifact(b"postgres staged bytes")
        artifact.originating_run_id = producer.id
        lane.db.commit()
        reference = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        original_verify = __import__(
            "src.openship.runs.tasks.inputs", fromlist=["_verify_artifact_bytes"]
        )._verify_artifact_bytes

        def mutate_plan_during_io(row, ref):
            original_verify(row, ref)
            with factory.begin() as concurrent:
                concurrent.execute(
                    text("UPDATE task_records SET digest=:digest WHERE id=:id"),
                    {"id": task.id, "digest": "f" * 64},
                )

        monkeypatch.setattr(
            "src.openship.runs.tasks.inputs._verify_artifact_bytes",
            mutate_plan_during_io,
        )
        with pytest.raises(HTTPException) as refused:
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                artifact=reference,
                purpose="data",
            )
        assert refused.value.detail.get("error", {}).get("code") in {
            "task_input_authority_changed",
            "task_input_step_unapproved",
        }
        with factory() as verify:
            assert (
                verify.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
            )
        with engine.connect() as connection:
            assert (
                connection.execute(text("SELECT current_schema()")).scalar_one()
                != "public"
            )
    finally:
        lane.db.close()


@pytest.mark.postgres
def test_session_epoch_change_during_byte_read_refuses_before_staging_returns(
    authority_pg, tmp_path, monkeypatch
):
    factory, _ = authority_pg
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", tmp_path / "store")
    lane = Lane(tmp_path, session_factory=factory)
    try:
        task = _v6_task(lane, monkeypatch)
        producer = _prior_run(lane)
        artifact = lane.store_artifact(b"epoch changed during read")
        artifact.originating_run_id = producer.id
        lane.db.commit()
        reference = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        session_id = (
            lane.db.query(ConversationSession.id)
            .filter_by(conversation_id=lane.conversation.id)
            .scalar()
        )
        lane.db.commit()
        original_verify = __import__(
            "src.openship.runs.tasks.inputs", fromlist=["_verify_artifact_bytes"]
        )._verify_artifact_bytes
        read_finished = []

        def change_epoch_during_read(row, ref):
            original_verify(row, ref)
            with factory.begin() as concurrent:
                concurrent.execute(
                    text(
                        "UPDATE conversation_sessions SET epoch=epoch + 1 WHERE id=:id"
                    ),
                    {"id": session_id},
                )
            read_finished.append(True)

        monkeypatch.setattr(
            "src.openship.runs.tasks.inputs._verify_artifact_bytes",
            change_epoch_during_read,
        )
        with pytest.raises(HTTPException) as refused:
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                artifact=reference,
                purpose="data",
            )
        assert read_finished
        assert refused.value.detail["error"]["code"] == "task_input_authority_changed"
        with factory() as verify:
            assert (
                verify.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
            )
    finally:
        lane.db.close()


@pytest.mark.postgres
def test_authority_rows_are_unlocked_during_artifact_byte_read(
    authority_pg, tmp_path, monkeypatch
):
    factory, _ = authority_pg
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", tmp_path / "store")
    lane = Lane(tmp_path, session_factory=factory)
    try:
        task = _v6_task(lane, monkeypatch)
        producer = _prior_run(lane)
        artifact = lane.store_artifact(b"inspect byte-read lock scope")
        artifact.originating_run_id = producer.id
        lane.db.commit()
        reference = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        original_verify = __import__(
            "src.openship.runs.tasks.inputs", fromlist=["_verify_artifact_bytes"]
        )._verify_artifact_bytes
        observed = []

        def inspect_locks_during_read(row, ref):
            binder_pid = lane.db.execute(text("SELECT pg_backend_pid()")).scalar_one()
            original_verify(row, ref)
            with factory() as observer:
                locks = observer.execute(
                    text(
                        "SELECT c.relname, l.locktype, l.mode FROM pg_locks l "
                        "JOIN pg_class c ON c.oid=l.relation "
                        "WHERE l.pid=:pid "
                        "AND c.relname IN ('task_records', 'task_plans', "
                        "'task_run_bindings', 'conversation_sessions') "
                        "AND (l.locktype='tuple' OR (l.locktype='relation' "
                        "AND l.mode IN ('RowShareLock', 'RowExclusiveLock', "
                        "'ShareRowExclusiveLock', 'ExclusiveLock', "
                        "'AccessExclusiveLock')))"
                    ),
                    {"pid": binder_pid},
                ).all()
                observed.extend(locks)

        monkeypatch.setattr(
            "src.openship.runs.tasks.inputs._verify_artifact_bytes",
            inspect_locks_during_read,
        )
        bind_task_input(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=1,
            step_id="analyze",
            artifact=reference,
            purpose="data",
        )
        assert observed == []
    finally:
        lane.db.close()


@pytest.mark.postgres
def test_populated_planning044_upgrade_preserves_bindings_and_downgrade_refuses_pins(
    authority_pg, tmp_path, monkeypatch
):
    factory, engine = authority_pg
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", tmp_path / "store")
    lane = Lane(tmp_path, session_factory=factory)
    api_root = Path(__file__).parents[2]
    ini = tmp_path / "alembic-migration.ini"
    ini.write_text(
        f"[alembic]\nscript_location = {api_root / 'alembic'}\n"
        f"sqlalchemy.url = {engine.url.render_as_string(hide_password=False).replace('%', '%%')}\n"
        "[loggers]\nkeys = root,sqlalchemy,alembic\n"
        "[handlers]\nkeys = console\n[formatters]\nkeys = generic\n"
        "[logger_root]\nlevel = WARN\nhandlers = console\n"
        "[logger_sqlalchemy]\nlevel = WARN\nhandlers =\nqualname = sqlalchemy.engine\n"
        "[logger_alembic]\nlevel = WARN\nhandlers =\nqualname = alembic\n"
        "[handler_console]\nclass = StreamHandler\nargs = (sys.stderr,)\n"
        "[formatter_generic]\nformat = %(levelname)-5.5s [%(name)s] %(message)s\n"
    )

    def alembic(*args):
        return subprocess.run(
            [sys.executable, "-m", "alembic", "-c", str(ini), *args],
            cwd=api_root,
            env={**os.environ, "PYTHONPATH": f"{api_root / 'src'}:{api_root}"},
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )

    try:
        task = _v6_task(lane, monkeypatch)
        producer = _prior_run(lane)
        artifact = lane.store_artifact(b"legacy populated binding")
        artifact.originating_run_id = producer.id
        lane.db.commit()
        reference = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        binding = bind_task_input(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=1,
            step_id="analyze",
            artifact=reference,
            purpose="data",
        )
        lane.db.commit()
        binding_id = binding.id
        plan_id, plan_digest = (
            lane.db.query(TaskPlanRecord.id, TaskPlanRecord.digest)
            .filter_by(task_id=task.id, revision=1)
            .one()
        )
        session_id = (
            lane.db.query(ConversationSession.id)
            .filter_by(conversation_id=lane.conversation.id)
            .scalar()
        )
        lane.db.commit()
        with engine.begin() as connection:
            # Model a planning044 legacy row: those columns did not exist yet,
            # so the immutable-identity trigger must be bypassed only to create
            # the pre-upgrade state. The populated-row migration guard below is
            # evaluated with the trigger enabled; the post-upgrade backfill and
            # downgrade refusal assertions are likewise performed with it on.
            connection.execute(
                text(
                    "ALTER TABLE task_input_bindings "
                    "DISABLE TRIGGER ck_task_input_bindings_identity_immutable"
                )
            )
            connection.execute(
                text(
                    "UPDATE task_input_bindings SET plan_id=NULL, plan_digest=NULL, "
                    "session_id=NULL, session_epoch=NULL WHERE id=:id"
                ),
                {"id": binding_id},
            )
            connection.execute(
                text(
                    "ALTER TABLE task_input_bindings "
                    "ENABLE TRIGGER ck_task_input_bindings_identity_immutable"
                )
            )
        downgraded = alembic("downgrade", "planning044")
        assert downgraded.returncode == 0, downgraded.stderr
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT count(*) FROM task_input_bindings WHERE id=:id"),
                    {"id": binding_id},
                ).scalar_one()
                == 1
            )
        upgraded = alembic("upgrade", "planning045")
        assert upgraded.returncode == 0, upgraded.stderr
        with engine.begin() as connection:
            row = connection.execute(
                text(
                    "SELECT plan_id, plan_digest, session_id, session_epoch "
                    "FROM task_input_bindings WHERE id=:id"
                ),
                {"id": binding_id},
            ).one()
            assert tuple(row) == (None, None, None, None)
            connection.execute(
                text(
                    "ALTER TABLE task_input_bindings "
                    "DISABLE TRIGGER ck_task_input_bindings_identity_immutable"
                )
            )
            connection.execute(
                text(
                    "UPDATE task_input_bindings SET plan_id=:plan, plan_digest=:digest, "
                    "session_id=:session, session_epoch=1 WHERE id=:id"
                ),
                {
                    "id": binding_id,
                    "plan": plan_id,
                    "digest": plan_digest,
                    "session": session_id,
                },
            )
            connection.execute(
                text(
                    "ALTER TABLE task_input_bindings "
                    "ENABLE TRIGGER ck_task_input_bindings_identity_immutable"
                )
            )
        refused = alembic("downgrade", "planning044")
        assert refused.returncode != 0
        assert (
            "cannot downgrade while plan/session identity pins exist" in refused.stderr
        )
    finally:
        lane.db.close()


@pytest.mark.postgres
def test_failure_after_flushed_binding_rolls_back_without_row(
    authority_pg, tmp_path, monkeypatch
):
    factory, _ = authority_pg
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", tmp_path / "store")
    lane = Lane(tmp_path, session_factory=factory)
    try:
        task = _v6_task(lane, monkeypatch)
        producer = _prior_run(lane)
        artifact = lane.store_artifact(b"rollback staged bytes")
        artifact.originating_run_id = producer.id
        lane.db.commit()
        reference = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        from sqlalchemy.orm import Session

        original_flush = Session.flush
        injected = []

        def flush_then_fail(session, *args, **kwargs):
            has_binding = any(
                isinstance(item, TaskInputBinding) for item in session.new
            )
            original_flush(session, *args, **kwargs)
            if has_binding:
                injected.append(True)
                raise RuntimeError("injected after binding flush")

        monkeypatch.setattr(Session, "flush", flush_then_fail)
        with pytest.raises(RuntimeError, match="injected after binding flush"):
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                artifact=reference,
                purpose="data",
            )
        assert injected
        lane.db.rollback()
        with factory() as verify:
            assert (
                verify.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
            )
    finally:
        lane.db.close()


@pytest.mark.postgres
def test_lease_check_does_not_autoflush_pending_binding(
    authority_pg, tmp_path, monkeypatch
):
    factory, _ = authority_pg
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", tmp_path / "store")
    lane = Lane(tmp_path, session_factory=factory)
    try:
        task = _v6_task(lane, monkeypatch)
        producer = _prior_run(lane)
        artifact = lane.store_artifact(b"check lease before binding insert")
        artifact.originating_run_id = producer.id
        lane.db.commit()
        reference = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        from src.openship.execution import admission

        original_check = admission.require_live_claim_at_db_clock
        pending_binding_at_check = []

        def inspect_before_check(db, claim):
            pending_binding_at_check.extend(
                item for item in db.new if isinstance(item, TaskInputBinding)
            )
            return original_check(db, claim)

        monkeypatch.setattr(
            admission, "require_live_claim_at_db_clock", inspect_before_check
        )
        bind_task_input(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=1,
            step_id="analyze",
            artifact=reference,
            purpose="data",
        )
        assert pending_binding_at_check == []
    finally:
        lane.db.close()


@pytest.mark.postgres
def test_claim_ownership_change_during_artifact_io_is_not_reported_as_expiry(
    authority_pg, tmp_path, monkeypatch
):
    factory, _ = authority_pg
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", tmp_path / "store")
    lane = Lane(tmp_path, session_factory=factory)
    try:
        task = _v6_task(lane, monkeypatch)
        producer = _prior_run(lane)
        artifact = lane.store_artifact(b"takeover staged bytes")
        artifact.originating_run_id = producer.id
        lane.db.commit()
        reference = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        original_verify = __import__(
            "src.openship.runs.tasks.inputs", fromlist=["_verify_artifact_bytes"]
        )._verify_artifact_bytes

        def takeover_during_io(row, ref):
            original_verify(row, ref)
            with factory.begin() as concurrent:
                concurrent.execute(
                    text(
                        "UPDATE run_jobs SET owner_id='replacement-worker' "
                        "WHERE run_id=:id"
                    ),
                    {"id": lane.claim.run_id},
                )

        monkeypatch.setattr(
            "src.openship.runs.tasks.inputs._verify_artifact_bytes",
            takeover_during_io,
        )
        with pytest.raises(HTTPException) as refused:
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                artifact=reference,
                purpose="data",
            )
        assert refused.value.detail["error"]["code"] == "task_input_authority_changed"
        lane.db.rollback()
        with factory() as verify:
            assert (
                verify.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
            )
    finally:
        lane.db.close()


@pytest.mark.postgres
@pytest.mark.parametrize("repeat", range(3))
def test_maintained_takeover_during_artifact_read_fences_stale_binder(
    authority_pg, tmp_path, monkeypatch, repeat
):
    del repeat
    factory, engine = authority_pg
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", tmp_path / "store")
    lane = Lane(tmp_path, session_factory=factory)
    entered_read = threading.Event()
    resume_read = threading.Event()
    finished = threading.Event()
    outcomes = []
    active_backends = {}
    backend_lock = threading.Lock()
    application_name = f"q3b-{uuid.uuid4().hex}"
    read_started = []
    engine._q3_worker_schema_cleanup_safe = False
    try:
        task = _v6_task(lane, monkeypatch)
        producer = _prior_run(lane)
        committed_artifact = lane.store_artifact(b"pre-existing committed evidence")
        stale_artifact = lane.store_artifact(b"stale binder target" * 4096)
        committed_artifact.originating_run_id = producer.id
        stale_artifact.originating_run_id = producer.id
        read_manifest = next(
            item
            for item in list_capability_manifests()
            if item.id == "workspace_read_file"
        )
        read_ref = CapabilityRef(
            id=read_manifest.id,
            version=read_manifest.version,
            manifest_digest=read_manifest.manifest_digest,
        )
        plan_row = lane.db.query(TaskPlanRecord).filter_by(task_id=task.id).one()
        plan = TaskPlan.model_validate_json(plan_row.plan_json).model_copy(
            update={
                "steps": (
                    TaskStep(
                        id="analyze",
                        intent="Read and analyze the committed evidence.",
                        capability=read_ref,
                        completion_checks=("the read completes",),
                    ),
                ),
                "available_capabilities": (read_ref,),
            }
        )
        plan_row.plan_json = plan.model_dump_json()
        plan_row.digest = plan.digest
        task.digest = plan.digest
        lane.db.commit()

        def ref(artifact):
            return ArtifactRef(
                id=artifact.id,
                sha256=artifact.sha256,
                size_bytes=artifact.size_bytes,
                media_type=artifact.media_type,
            )

        existing_binding = bind_task_input(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=1,
            step_id="analyze",
            artifact=ref(committed_artifact),
            purpose="data",
        )
        from src.openship.runs.tasks.v6_state import bind_task_run

        task_run_binding = bind_task_run(lane.db, task_id=task.id, run_id=producer.id)
        execution = ExecutionConfig(
            graph_kind="chat",
            graph_version=6,
            allowed_capabilities=(read_ref,),
            selected_artifacts=(ref(committed_artifact),),
        )
        lane.run.execution_configuration = execution.model_dump_json()
        monkeypatch.setattr(settings, "tool_enabled_ids", "workspace_read_file")
        lane.db.commit()
        context = lane.context()
        context.execution = execution
        read_result = asyncio.run(
            ToolGateway(lane.session_factory).execute_tool(
                claim=lane.claim,
                context=context,
                logical_call_id=f"q3b:{uuid.uuid4()}",
                ref=read_ref,
                arguments={
                    "artifact_id": str(committed_artifact.id),
                    "offset": 0,
                    "max_bytes": 4096,
                },
                control=InvocationControl(),
            )
        )
        assert read_result.status == "succeeded"
        lane.db.add(
            TaskStepAttempt(
                task_id=task.id,
                run_id=lane.run.id,
                plan_revision=1,
                step_id="analyze",
                ordinal=1,
                graph_version=6,
                status="succeeded",
                operation_id=read_result.operation_id,
            )
        )
        lane.db.commit()
        task_id = task.id
        run_id = lane.claim.run_id
        old_claim = lane.claim
        session_id = (
            lane.db.query(ConversationSession.id)
            .filter_by(conversation_id=lane.conversation.id)
            .scalar()
        )
        transport = lane.db.get(MessageTransportState, 1)
        transport.active = True
        transport.execution_open = True
        epoch = transport.transport_epoch
        job = lane.db.query(RunJob).filter_by(run_id=run_id).one()
        lane.db.commit()

        # Capture complete persisted rows for the evidence and task history
        # that the stale bind must not mutate.
        def rows(session, model):
            return tuple(
                tuple(getattr(row, column.name) for column in model.__table__.columns)
                for row in session.query(model)
                .filter(
                    *(
                        [model.id == task_id]
                        if model is TaskRecord
                        else [model.task_id == task_id]
                    )
                )
                .order_by(model.id)
            )

        def full_row(session, model, row_id):
            row = session.get(model, row_id)
            assert row is not None
            return tuple(
                getattr(row, column.name) for column in model.__table__.columns
            )

        def assert_successor_state(session, claim):
            persisted_run = session.get(Run, run_id)
            persisted_job = session.query(RunJob).filter_by(run_id=run_id).one()
            persisted_session = session.get(ConversationSession, session_id)
            assert persisted_run.status == "running"
            assert persisted_run.fence == claim.fence
            assert persisted_job.owner_id == claim.worker_id
            assert persisted_job.fence == claim.fence
            persisted_lease = persisted_job.lease_until
            persisted_lease_utc = (
                persisted_lease.replace(tzinfo=UTC)
                if persisted_lease.tzinfo is None
                else persisted_lease.astimezone(UTC)
            )
            expected_lease = claim.lease_until
            expected_lease_utc = (
                expected_lease.replace(tzinfo=UTC)
                if expected_lease.tzinfo is None
                else expected_lease.astimezone(UTC)
            )
            assert persisted_lease_utc == expected_lease_utc
            assert persisted_session.owner_run_id == run_id
            assert persisted_session.owner_fence == claim.fence
            return {
                "run": full_row(session, Run, run_id),
                "job": full_row(session, RunJob, persisted_job.id),
                "session": full_row(session, ConversationSession, session_id),
            }

        with factory() as before:
            evidence_before = rows(before, TaskInputBinding)
            tasks_before = rows(before, TaskRecord)
            plans_before = rows(before, TaskPlanRecord)
            run_bindings_before = rows(before, TaskRunBinding)
            attempts_before = rows(before, TaskStepAttempt)
            committed_artifact_before = tuple(
                getattr(
                    before.get(type(committed_artifact), committed_artifact.id), c.name
                )
                for c in type(committed_artifact).__table__.columns
            )
            assert len(evidence_before) == 1
            assert evidence_before[0][0] == existing_binding.id
            assert len(run_bindings_before) == 1
            assert run_bindings_before[0][0] == task_run_binding.id
            assert len(attempts_before) == 1
            attempt_operation_index = TaskStepAttempt.__table__.columns.keys().index(
                "operation_id"
            )
            assert (
                attempts_before[0][attempt_operation_index] == read_result.operation_id
            )

        from src.openship.artifacts.filesystem import LocalArtifactStore

        original_open = LocalArtifactStore.open_verified

        class ReadGate:
            def __init__(self, stream):
                self.stream = stream
                self.first = True

            def __enter__(self):
                self.stream.__enter__()
                return self

            def __exit__(self, *args):
                return self.stream.__exit__(*args)

            def read(self, size=-1):
                data = self.stream.read(size)
                if self.first:
                    self.first = False
                    read_started.append(time.monotonic())
                    entered_read.set()
                    if not resume_read.wait(timeout=15):
                        raise TimeoutError("read takeover gate timed out")
                return data

        def gate_open(store, artifact_row):
            return ReadGate(original_open(store, artifact_row))

        monkeypatch.setattr(LocalArtifactStore, "open_verified", gate_open)

        def bind_worker():
            try:
                with factory() as binder:
                    binder.execute(text("SET statement_timeout = '10000ms'"))
                    binder.execute(
                        text("SELECT set_config('application_name', :name, false)"),
                        {"name": application_name},
                    )
                    pid = binder.execute(text("SELECT pg_backend_pid()")).scalar_one()
                    with backend_lock:
                        active_backends[pid] = application_name
                    bind_task_input(
                        binder,
                        claim=old_claim,
                        task_id=task_id,
                        plan_revision=1,
                        step_id="analyze",
                        artifact=ref(stale_artifact),
                        purpose="data",
                    )
                    binder.commit()
                    outcomes.append(("bound", pid, None))
            except BaseException as error:  # noqa: BLE001
                outcomes.append(("refused", None, error))
            finally:
                with backend_lock:
                    active_backends.clear()
                finished.set()

        worker = threading.Thread(target=bind_worker, daemon=True)
        worker.start()
        assert entered_read.wait(timeout=10), "binder never reached real artifact read"
        with backend_lock:
            assert len(active_backends) == 1
            binder_pid = next(iter(active_backends))

        # Fixture-only lease aging makes the maintained expiry path reachable.
        with factory.begin() as setup:
            setup.execute(
                text(
                    "UPDATE run_jobs SET lease_until=clock_timestamp() "
                    "- INTERVAL '1 second' WHERE run_id=:run_id"
                ),
                {"run_id": run_id},
            )
        with factory.begin() as lifecycle:
            assert reconcile_expired(lifecycle) == 1
        with factory() as queue:
            refreshed_job = queue.query(RunJob).filter_by(run_id=run_id).one()
            successor_generation = refreshed_job.dispatch_generation
            decision = claim_run(
                queue,
                run_id=run_id,
                generation=successor_generation,
                epoch=epoch,
                worker_id="q3b-successor",
                lease_seconds=300,
            )
        assert decision.kind == "claimed", f"{decision.kind}: {decision.code}"
        assert decision.claim is not None
        assert decision.claim.fence > old_claim.fence
        with factory() as owner_check:
            successor_snapshot = assert_successor_state(owner_check, decision.claim)

        takeover_finished = time.monotonic()
        resume_read.set()
        assert finished.wait(timeout=15), "stale binder did not finish"
        worker.join(timeout=12)
        assert not worker.is_alive()
        assert outcomes and outcomes[0][0] == "refused"
        refusal = outcomes[0][2]
        assert isinstance(refusal, HTTPException)
        assert refusal.detail["error"]["code"] == "task_input_authority_changed"
        with factory() as after:
            successor_after = assert_successor_state(after, decision.claim)
            assert successor_after == successor_snapshot
            assert rows(after, TaskInputBinding) == evidence_before
            assert rows(after, TaskRecord) == tasks_before
            assert rows(after, TaskPlanRecord) == plans_before
            assert rows(after, TaskRunBinding) == run_bindings_before
            assert rows(after, TaskStepAttempt) == attempts_before
            committed_artifact_after_row = after.get(
                type(committed_artifact), committed_artifact.id
            )
            committed_artifact_after = tuple(
                getattr(committed_artifact_after_row, c.name)
                for c in type(committed_artifact).__table__.columns
            )
            assert committed_artifact_after == committed_artifact_before
            assert (
                after.query(TaskInputBinding)
                .filter_by(task_id=task_id, artifact_id=stale_artifact.id)
                .count()
                == 0
            )
        with engine.connect() as observer:
            assert (
                observer.execute(
                    text(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE pid=:pid AND application_name=:name"
                    ),
                    {"pid": binder_pid, "name": application_name},
                ).scalar_one()
                == 0
            )
        print(
            "Q3B evidence "
            f"binder_pid={binder_pid} read_gate_to_successor_ms="
            f"{(takeover_finished - read_started[0]) * 1000:.3f} "
            f"fence={old_claim.fence}->{decision.claim.fence}"
        )
    finally:
        resume_read.set()
        if "worker" in locals():
            worker.join(timeout=12)
            if worker.is_alive() or not finished.is_set():
                engine._q3_worker_schema_cleanup_safe = False
            else:
                engine._q3_worker_schema_cleanup_safe = True
        lane.db.close()


@pytest.mark.postgres
def test_binding_revocation_during_byte_read_refuses_without_recreating_binding(
    authority_pg, tmp_path, monkeypatch
):
    factory, _ = authority_pg
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", tmp_path / "store")
    lane = Lane(tmp_path, session_factory=factory)
    try:
        task = _v6_task(lane, monkeypatch)
        producer = _prior_run(lane)
        artifact = lane.store_artifact(b"binding revoked during byte read")
        artifact.originating_run_id = producer.id
        lane.db.commit()
        reference = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        binding = bind_task_input(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=1,
            step_id="analyze",
            artifact=reference,
            purpose="data",
        )
        lane.db.commit()
        original_verify = __import__(
            "src.openship.runs.tasks.inputs", fromlist=["_verify_artifact_bytes"]
        )._verify_artifact_bytes
        reads = []

        def revoke_after_read(row, ref):
            original_verify(row, ref)
            reads.append(ref.id)
            with factory.begin() as concurrent:
                concurrent.execute(
                    text("DELETE FROM task_input_bindings WHERE id=:id"),
                    {"id": binding.id},
                )

        monkeypatch.setattr(
            "src.openship.runs.tasks.inputs._verify_artifact_bytes", revoke_after_read
        )
        with pytest.raises(HTTPException) as refused:
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                artifact=reference,
                purpose="data",
            )
        assert reads == [artifact.id]
        assert refused.value.detail["error"]["code"] == "task_input_authority_changed"
        with factory() as verify:
            assert (
                verify.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
            )
    finally:
        lane.db.close()


@pytest.mark.postgres
def test_binding_revoked_before_byte_read_refuses_without_recreating_binding(
    authority_pg, tmp_path, monkeypatch
):
    factory, _ = authority_pg
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", tmp_path / "store")
    lane = Lane(tmp_path, session_factory=factory)
    try:
        task = _v6_task(lane, monkeypatch)
        producer = _prior_run(lane)
        artifact = lane.store_artifact(b"revoked before read")
        artifact.originating_run_id = producer.id
        lane.db.commit()
        reference = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        binding = bind_task_input(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=1,
            step_id="analyze",
            artifact=reference,
            purpose="data",
        )
        lane.db.commit()
        inputs_module = __import__(
            "src.openship.runs.tasks.inputs", fromlist=["_task_input_binding_id"]
        )
        original_lookup = inputs_module._task_input_binding_id
        lookups = 0

        def revoke_between_admission_and_read(db, **identity):
            nonlocal lookups
            result = original_lookup(db, **identity)
            lookups += 1
            if lookups == 1:
                with factory.begin() as concurrent:
                    concurrent.execute(
                        text("DELETE FROM task_input_bindings WHERE id=:id"),
                        {"id": binding.id},
                    )
            return result

        monkeypatch.setattr(
            inputs_module, "_task_input_binding_id", revoke_between_admission_and_read
        )
        reads = []
        monkeypatch.setattr(
            "src.openship.runs.tasks.inputs._verify_artifact_bytes",
            lambda row, ref: reads.append(ref.id),
        )
        with pytest.raises(HTTPException) as refused:
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                artifact=reference,
                purpose="data",
            )
        assert refused.value.detail["error"]["code"] == "task_input_authority_changed"
        assert reads == []
        with factory() as verify:
            assert (
                verify.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
            )
    finally:
        lane.db.close()


@pytest.mark.postgres
def test_staging_rechecks_revocation_and_scope_around_byte_read(
    authority_pg, tmp_path, monkeypatch
):
    from src.openship.execution.admission import resolve_operation_input_pins

    factory, engine = authority_pg
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", tmp_path / "store")
    lane = Lane(tmp_path, session_factory=factory)
    try:
        task = _v6_task(lane, monkeypatch)
        producer = _prior_run(lane)
        source = lane.store_artifact(b"source bytes")
        candidate = lane.store_artifact(b"staging bytes")
        candidate.originating_run_id = producer.id
        lane.db.commit()
        ref = ArtifactRef(
            id=candidate.id,
            sha256=candidate.sha256,
            size_bytes=candidate.size_bytes,
            media_type=candidate.media_type,
        )
        bind_task_input(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=1,
            step_id="analyze",
            artifact=ref,
            purpose="data",
        )
        pin = resolve_operation_input_pins(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            step_id="analyze",
            artifacts=(ref,),
        )[0]
        session_id = pin.session_id
        original_epoch = pin.session_epoch
        request = SimpleNamespace(
            root_run_id=lane.run.id,
            source=ArtifactRef(
                id=source.id,
                sha256=source.sha256,
                size_bytes=source.size_bytes,
                media_type=source.media_type,
            ),
            inputs=(SimpleNamespace(alias="data", artifact=ref),),
            task_input_pins=(pin,),
        )
        lane.db.commit()

        # A previously dispatched pin revoked before staging's pre-read
        # validation must fail before the store is entered.
        with factory.begin() as revoke:
            revoke.execute(
                text("DELETE FROM task_input_bindings WHERE id=:id"),
                {"id": pin.binding_id},
            )
        read_attempts = []
        original_open = lane.store.open_verified

        def count_read(row):
            read_attempts.append(row.id)
            return original_open(row)

        monkeypatch.setattr(lane.store, "open_verified", count_read)
        with pytest.raises(ToolPublicationError) as pre_read:
            prepare_execution(
                lane.db, claim=lane.claim, request=request, store=lane.store
            )
        assert pre_read.value.code == "task_input_binding_revoked"
        assert read_attempts == []

        # Recreate the binding and dispatched pin. Revoke authority while the
        # staging read is blocked; staging must refuse after I/O and publish no
        # PreparedFiles. Updates succeeding here also prove this staging
        # connection does not hold row locks on the authority rows.
        binding = bind_task_input(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=1,
            step_id="analyze",
            artifact=ref,
            purpose="data",
        )
        lane.db.commit()
        pin = resolve_operation_input_pins(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            step_id="analyze",
            artifacts=(ref,),
        )[0]
        request = (
            request.model_copy(update={"task_input_pins": (pin,)})
            if hasattr(request, "model_copy")
            else SimpleNamespace(
                root_run_id=request.root_run_id,
                source=request.source,
                inputs=request.inputs,
                task_input_pins=(pin,),
            )
        )
        entered = threading.Event()
        release = threading.Event()
        stage_error = []
        stage_result = []
        connection_pid = []

        @contextmanager
        def blocked_open(row):
            with original_open(row) as handle:
                if row.id != candidate.id:
                    yield handle
                    return
                read_attempts.append(row.id)
                connection_pid.append(
                    lane.db.execute(text("SELECT pg_backend_pid()")).scalar_one()
                )

                def read_then_wait():
                    data = handle.read()
                    entered.set()
                    assert release.wait(timeout=10)
                    return data

                yield SimpleNamespace(read=read_then_wait)

        monkeypatch.setattr(lane.store, "open_verified", blocked_open)

        def stage():
            try:
                stage_result.append(
                    prepare_execution(
                        lane.db, claim=lane.claim, request=request, store=lane.store
                    )
                )
            except Exception as error:  # noqa: BLE001
                stage_error.append(error)

        worker = threading.Thread(target=stage)
        worker.start()
        assert entered.wait(timeout=10)
        with engine.connect() as observer:
            locked_authority_rows = (
                observer.execute(
                    text(
                        "SELECT relation.relname FROM pg_locks locks "
                        "JOIN pg_class relation ON relation.oid=locks.relation "
                        "WHERE locks.pid=:pid AND locks.locktype='relation' "
                        "AND relation.relname IN ('task_records','run_jobs',"
                        "'conversation_sessions','tool_operations','task_input_bindings') "
                        "AND locks.mode IN ('RowShareLock','RowExclusiveLock',"
                        "'ShareRowExclusiveLock','ExclusiveLock','AccessExclusiveLock')"
                    ),
                    {"pid": connection_pid[0]},
                )
                .scalars()
                .all()
            )
        assert locked_authority_rows == []
        with factory.begin() as concurrent:
            concurrent.execute(
                text("UPDATE conversation_sessions SET epoch=epoch+1 WHERE id=:id"),
                {
                    "id": lane.db.query(ConversationSession.id)
                    .filter_by(conversation_id=lane.run.conversation_id)
                    .scalar()
                },
            )
        release.set()
        worker.join(timeout=15)
        assert not worker.is_alive()
        assert not stage_result
        assert len(stage_error) == 1
        assert isinstance(stage_error[0], ToolPublicationError)
        assert stage_error[0].code == "task_input_session_changed"
        assert read_attempts.count(candidate.id) == 1
        assert connection_pid
        with factory() as verify:
            assert verify.query(TaskInputBinding).filter_by(id=binding.id).count() == 1
        lane.db.rollback()

        # A separate read-window revocation cannot prevent the already-started
        # read, but the locked post-read validation must refuse to return files.
        with factory.begin() as restore:
            restore.execute(
                text("UPDATE conversation_sessions SET epoch=:epoch WHERE id=:id"),
                {"epoch": original_epoch, "id": session_id},
            )
        lane.db.expire_all()
        pin = resolve_operation_input_pins(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            step_id="analyze",
            artifacts=(ref,),
        )[0]
        request = SimpleNamespace(
            root_run_id=lane.run.id,
            source=request.source,
            inputs=request.inputs,
            task_input_pins=(pin,),
        )
        entered.clear()
        release.clear()
        stage_error.clear()
        stage_result.clear()
        connection_pid.clear()

        @contextmanager
        def revoke_during_read(row):
            with original_open(row) as handle:
                if row.id != candidate.id:
                    yield handle
                    return
                read_attempts.append(row.id)
                connection_pid.append(
                    lane.db.execute(text("SELECT pg_backend_pid()")).scalar_one()
                )

                def read_then_wait():
                    data = handle.read()
                    entered.set()
                    assert release.wait(timeout=10)
                    return data

                yield SimpleNamespace(read=read_then_wait)

        monkeypatch.setattr(lane.store, "open_verified", revoke_during_read)
        worker = threading.Thread(target=stage)
        worker.start()
        assert entered.wait(timeout=10)
        with factory.begin() as revoke:
            revoke.execute(
                text("DELETE FROM task_input_bindings WHERE id=:id"),
                {"id": pin.binding_id},
            )
        release.set()
        worker.join(timeout=15)
        assert not worker.is_alive()
        assert not stage_result
        assert len(stage_error) == 1
        assert isinstance(stage_error[0], ToolPublicationError)
        assert stage_error[0].code == "task_input_binding_revoked"
        assert read_attempts.count(candidate.id) == 2
    finally:
        lane.db.close()


@pytest.mark.postgres
def test_owned_workspace_binding_rechecks_expired_lease_before_commit(
    authority_pg, tmp_path, monkeypatch
):
    from src.openship.runs.tasks import inputs as inputs_module

    factory, _ = authority_pg
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", tmp_path / "store")
    lane = Lane(tmp_path, session_factory=factory)
    try:
        task = _v6_task(lane, monkeypatch)
        producer = _prior_run(lane)
        artifact = lane.store_artifact(b"owned commit lease bytes")
        artifact.originating_run_id = producer.id
        lane.db.commit()
        ref = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        read_manifest = next(
            item
            for item in list_capability_manifests()
            if item.id == "workspace_read_file"
        )
        read_ref = CapabilityRef(
            id=read_manifest.id,
            version=read_manifest.version,
            manifest_digest=read_manifest.manifest_digest,
        )
        plan_row = lane.db.query(TaskPlanRecord).filter_by(task_id=task.id).one()
        plan = TaskPlan.model_validate_json(plan_row.plan_json).model_copy(
            update={
                "steps": (
                    TaskStep(
                        id="analyze",
                        intent="Read the committed lease-test evidence.",
                        capability=read_ref,
                        completion_checks=("the read completes",),
                    ),
                ),
                "available_capabilities": (read_ref,),
            }
        )
        plan_row.plan_json = plan.model_dump_json()
        plan_row.digest = plan.digest
        task.digest = plan.digest
        execution = ExecutionConfig(
            graph_kind="chat",
            graph_version=6,
            allowed_capabilities=(read_ref,),
            selected_artifacts=(ref,),
        )
        lane.run.execution_configuration = execution.model_dump_json()
        monkeypatch.setattr(settings, "tool_enabled_ids", "workspace_read_file")
        from src.openship.runs.tasks.v6_state import bind_task_run

        bind_task_run(lane.db, task_id=task.id, run_id=producer.id)
        lane.db.commit()
        context = lane.context()
        context.execution = execution
        read_result = asyncio.run(
            ToolGateway(lane.session_factory).execute_tool(
                claim=lane.claim,
                context=context,
                logical_call_id=f"lease-check:{uuid.uuid4()}",
                ref=read_ref,
                arguments={
                    "artifact_id": str(artifact.id),
                    "offset": 0,
                    "max_bytes": 4096,
                },
                control=InvocationControl(),
            )
        )
        assert read_result.status == "succeeded"
        lane.db.add(
            TaskStepAttempt(
                task_id=task.id,
                run_id=lane.run.id,
                plan_revision=1,
                step_id="analyze",
                ordinal=1,
                graph_version=6,
                status="succeeded",
                operation_id=read_result.operation_id,
            )
        )
        lane.db.commit()
        with factory.begin() as shorten:
            shorten.execute(
                text(
                    "UPDATE run_jobs SET lease_until=clock_timestamp() + interval '1 second' "
                    "WHERE run_id=:run_id"
                ),
                {"run_id": lane.claim.run_id},
            )

        original_bind = inputs_module._bind_workspace_read_input

        def insert_then_wait(db, **_kwargs):
            binding = inputs_module._bind_task_input(
                db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                artifact=ref,
                purpose="data",
                bytes_verified=False,
            )
            time.sleep(1.2)
            return binding

        monkeypatch.setattr(
            inputs_module, "_bind_workspace_read_input", insert_then_wait
        )
        with pytest.raises(HTTPException) as refused:
            inputs_module.bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                operation_id=read_result.operation_id,
            )
        assert refused.value.detail["error"]["code"] == "lease_lost"
        with factory() as verify:
            assert (
                verify.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
            )
        monkeypatch.setattr(inputs_module, "_bind_workspace_read_input", original_bind)
    finally:
        lane.db.close()


@pytest.mark.postgres
def test_absent_workspace_operation_refuses_before_binding(
    authority_pg, tmp_path, monkeypatch
):
    from src.openship.runs.tasks import inputs as inputs_module

    factory, _ = authority_pg
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", tmp_path / "store")
    lane = Lane(tmp_path, session_factory=factory)
    try:
        task = _v6_task(lane, monkeypatch)
        operation_id = uuid.uuid4()
        with factory() as before:
            bindings_before = (
                before.query(TaskInputBinding).filter_by(task_id=task.id).count()
            )
            attempts_before = (
                before.query(TaskStepAttempt).filter_by(task_id=task.id).count()
            )

        binder_calls = []
        original_bind = inputs_module._bind_workspace_read_input

        def record_bind(*args, **kwargs):
            binder_calls.append(kwargs.get("operation_id"))
            return original_bind(*args, **kwargs)

        monkeypatch.setattr(inputs_module, "_bind_workspace_read_input", record_bind)
        with pytest.raises(HTTPException) as refused:
            inputs_module.bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                operation_id=operation_id,
            )
        assert refused.value.detail["error"]["code"] == (
            "task_input_workspace_read_required"
        )
        assert binder_calls == []
        with factory() as verify:
            assert (
                verify.query(TaskInputBinding).filter_by(task_id=task.id).count()
                == bindings_before
            )
            assert (
                verify.query(TaskStepAttempt).filter_by(task_id=task.id).count()
                == attempts_before
            )
    finally:
        lane.db.close()


@pytest.mark.postgres
def test_unavailable_artifact_before_bind_refuses_without_byte_read(
    authority_pg, tmp_path, monkeypatch
):
    factory, _ = authority_pg
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", tmp_path / "store")
    lane = Lane(tmp_path, session_factory=factory)
    try:
        task = _v6_task(lane, monkeypatch)
        producer = _prior_run(lane)
        artifact = lane.store_artifact(b"revoked binding bytes")
        artifact.originating_run_id = producer.id
        lane.db.commit()
        reference = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        with factory.begin() as concurrent:
            concurrent.execute(
                text("UPDATE artifacts SET status='unavailable' WHERE id=:id"),
                {"id": artifact.id},
            )
        reads = []
        monkeypatch.setattr(
            "src.openship.runs.tasks.inputs._verify_artifact_bytes",
            lambda row, ref: reads.append(ref),
        )
        with pytest.raises(HTTPException) as refused:
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                artifact=reference,
                purpose="data",
            )
        assert refused.value.detail["error"]["code"] == "task_input_unavailable"
        assert reads == []
        with factory() as verify:
            assert (
                verify.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
            )
    finally:
        lane.db.close()


@pytest.mark.postgres
def test_stale_task_identity_map_does_not_mask_concurrent_status_change(
    authority_pg, tmp_path, monkeypatch
):
    factory, _ = authority_pg
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", tmp_path / "store")
    lane = Lane(tmp_path, session_factory=factory)
    try:
        task = _v6_task(lane, monkeypatch)
        producer = _prior_run(lane)
        artifact = lane.store_artifact(b"stale task bytes")
        artifact.originating_run_id = producer.id
        lane.db.commit()
        task_id = task.id
        lane.db.expire_all()
        stale_task = lane.db.get(TaskRecord, task_id)
        assert stale_task.status == "planned"
        reference = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        original_verify = __import__(
            "src.openship.runs.tasks.inputs", fromlist=["_verify_artifact_bytes"]
        )._verify_artifact_bytes

        def fail_task_during_io(row, ref):
            original_verify(row, ref)
            with factory.begin() as concurrent:
                concurrent.execute(
                    text("UPDATE task_records SET status='completed' WHERE id=:id"),
                    {"id": task_id},
                )

        monkeypatch.setattr(
            "src.openship.runs.tasks.inputs._verify_artifact_bytes", fail_task_during_io
        )
        with pytest.raises(HTTPException) as refused:
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task_id,
                plan_revision=1,
                step_id="analyze",
                artifact=reference,
                purpose="data",
            )
        assert refused.value.detail["error"]["code"] == "task_input_authority_changed"
        with factory() as verify:
            assert (
                verify.query(TaskInputBinding).filter_by(task_id=task_id).count() == 0
            )
    finally:
        lane.db.close()


@pytest.mark.postgres
@pytest.mark.parametrize("repeat", range(3))
@pytest.mark.parametrize("boundary", ("task_records", "task_plans"))
@pytest.mark.parametrize("expire_during_wait", (True, False))
def test_lease_expiry_for_owned_writer_at_task_and_plan_lock_boundaries(
    authority_pg, tmp_path, monkeypatch, repeat, boundary, expire_during_wait
):
    del repeat
    factory, engine = authority_pg
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", tmp_path / "store")
    lane = Lane(tmp_path, session_factory=factory)
    finished = threading.Event()
    attempting_bind = threading.Event()
    result = []
    worker_error = []
    active_backends = {}
    owned_commits = []
    backend_lock = threading.Lock()
    application_name = f"q3c-{uuid.uuid4().hex}"
    engine._q3_worker_schema_cleanup_safe = False

    def record_owned_commit(connection):
        if connection.info.get("q3c_writer_pid") is not None:
            owned_commits.append(connection.info["q3c_writer_pid"])

    event.listen(engine, "commit", record_owned_commit)
    holder = None
    try:
        monkeypatch.setattr(settings, "planning_v2_enabled", True)
        monkeypatch.setattr(settings, "artifact_root", lane.store.root)
        monkeypatch.setattr(settings, "artifact_storage_id", lane.store.storage_id)

        # Leave Lane's original tool-run scaffolding behind. This Q3C binder
        # uses a distinct v6 chat run whose claim and session owner are acquired
        # by the maintained command/queue path, not Lane's direct test claim.
        lane.run.status = "completed"
        producer = _prior_run(lane)
        transport = lane.db.get(MessageTransportState, 1)
        assert transport is not None
        transport.active = True
        transport.execution_open = True
        session = ConversationSession(
            conversation_id=lane.conversation.id,
            project_id=lane.project.id,
            epoch=1,
            graph_version=6,
            state_version=STATE_VERSION,
            status="active",
        )
        lane.db.add(session)
        lane.db.flush()
        run = Run(
            conversation_id=lane.conversation.id,
            project_id=lane.project.id,
            session_id=session.id,
            client_request_id=str(uuid.uuid4()),
            status="queued",
            kind="chat",
            graph_version=6,
            fence=0,
        )
        lane.db.add(run)
        lane.db.flush()
        job = RunJob(run_id=run.id, available_at=datetime.now(UTC))
        lane.db.add(job)
        lane.db.flush()
        generation = job.dispatch_generation
        epoch = transport.transport_epoch
        enqueue_run(lane.db, run.id, generation, epoch=epoch)
        lane.db.commit()

        lease_seconds = 5 if expire_during_wait else 60
        decision = claim_run(
            lane.db,
            run_id=run.id,
            generation=generation,
            epoch=epoch,
            worker_id=f"q3c-{uuid.uuid4().hex[:16]}",
            lease_seconds=lease_seconds,
        )
        assert decision.kind == "claimed", f"{decision.kind}: {decision.code}"
        assert decision.claim is not None
        lane.run = run
        lane.job = job
        lane.claim = decision.claim
        with factory() as claimed:
            persisted_job = claimed.query(RunJob).filter_by(run_id=run.id).one()
            persisted_session = claimed.get(ConversationSession, session.id)
            assert persisted_job.fence == decision.claim.fence
            assert persisted_job.owner_id == decision.claim.worker_id
            persisted_lease = persisted_job.lease_until
            if persisted_lease.tzinfo is None:
                persisted_lease = persisted_lease.replace(tzinfo=UTC)
            assert persisted_lease == decision.claim.lease_until
            assert run.fence == decision.claim.fence
            assert persisted_session.owner_run_id == run.id
            assert persisted_session.owner_fence == decision.claim.fence

        task = TaskRecord(
            run_id=run.id,
            project_id=lane.project.id,
            conversation_id=lane.conversation.id,
            initiator_id=lane.user.id,
            graph_version=6,
            current_revision=1,
            status="planned",
        )
        plan = TaskPlan(
            revision=1,
            intent="Analyze the approved workspace artifact.",
            steps=(
                TaskStep(
                    id="analyze",
                    intent="Analyze the selected data.",
                    completion_checks=("Produce a verified analysis.",),
                ),
            ),
            status="validated",
        )
        lane.db.add(task)
        lane.db.flush()
        plan_row = TaskPlanRecord(
            task_id=task.id,
            run_id=run.id,
            revision=1,
            digest=plan.digest,
            status="validated",
            plan_json=plan.model_dump_json(),
        )
        lane.db.add(plan_row)
        task.digest = plan.digest
        lane.db.commit()

        artifact = lane.store_artifact(b"new binding bytes")
        committed_artifact = lane.store_artifact(b"pre-existing evidence bytes")
        artifact.originating_run_id = producer.id
        committed_artifact.originating_run_id = producer.id
        lane.db.commit()
        reference = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        # Seed nonempty, already-committed evidence before recording the race snapshot.
        committed_reference = ArtifactRef(
            id=committed_artifact.id,
            sha256=committed_artifact.sha256,
            size_bytes=committed_artifact.size_bytes,
            media_type=committed_artifact.media_type,
        )
        existing = bind_task_input(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=1,
            step_id="analyze",
            artifact=committed_reference,
            purpose="data",
        )
        lane.db.commit()

        def full_rows(session, model, identity):
            return tuple(
                tuple(getattr(row, column.name) for column in model.__table__.columns)
                for row in session.query(model).filter(identity).order_by(model.id)
            )

        with factory() as before:
            bindings_before = full_rows(
                before, TaskInputBinding, TaskInputBinding.task_id == task.id
            )
            task_before = full_rows(before, TaskRecord, TaskRecord.id == task.id)
            plan_before = full_rows(
                before, TaskPlanRecord, TaskPlanRecord.task_id == task.id
            )
            evidence_artifact_before = full_rows(
                before, Artifact, Artifact.id == committed_artifact.id
            )
        assert bindings_before and bindings_before[0][0] == existing.id
        holder = engine.connect()
        transaction = holder.begin()
        holder.execute(
            text(
                f"SELECT id FROM {boundary} WHERE "
                + ("id=:id" if boundary == "task_records" else "task_id=:id")
                + " FOR UPDATE"
            ),
            {"id": task.id},
        )
        original_verify = __import__(
            "src.openship.runs.tasks.inputs", fromlist=["_verify_artifact_bytes"]
        )._verify_artifact_bytes

        inputs_module = __import__(
            "src.openship.runs.tasks.inputs", fromlist=["_bind_task_input"]
        )
        original_bind = inputs_module._bind_task_input

        def identify_owned_writer(db, **kwargs):
            db.execute(text("SET statement_timeout = '15000ms'"))
            db.execute(text("SET lock_timeout = '15000ms'"))
            db.execute(
                text("SELECT set_config('application_name', :name, false)"),
                {"name": application_name},
            )
            pid = db.execute(text("SELECT pg_backend_pid()")).scalar_one()
            db.connection().info["q3c_writer_pid"] = pid
            with backend_lock:
                active_backends[pid] = application_name
            attempting_bind.set()
            return original_bind(db, **kwargs)

        monkeypatch.setattr(inputs_module, "_bind_task_input", identify_owned_writer)

        def run_waiting_bind():
            try:
                with factory() as contender:
                    original_verify(artifact, reference)
                    result.append(
                        bind_task_input(
                            contender,
                            claim=lane.claim,
                            task_id=task.id,
                            plan_revision=1,
                            step_id="analyze",
                            artifact=reference,
                            purpose="data",
                        )
                    )
                    contender.commit()
            except Exception as error:  # noqa: BLE001
                worker_error.append(error)
            finally:
                with backend_lock:
                    active_backends.clear()
                finished.set()

        worker = threading.Thread(target=run_waiting_bind, daemon=True)
        worker.start()
        assert attempting_bind.wait(timeout=10)
        with backend_lock:
            assert len(active_backends) == 1
            writer_pid = next(iter(active_backends))
        deadline = time.monotonic() + 10
        wait_evidence = None
        while time.monotonic() < deadline:
            with engine.connect() as observer:
                wait_evidence = observer.execute(
                    text(
                        "SELECT activity.pid, activity.wait_event_type, activity.wait_event, "
                        "pg_blocking_pids(activity.pid), activity.query, "
                        "clock_timestamp(), job.lease_until "
                        "FROM pg_stat_activity AS activity JOIN run_jobs AS job "
                        "ON job.run_id=:run "
                        "WHERE activity.pid=:pid AND activity.datname=current_database()"
                    ),
                    {"pid": writer_pid, "run": lane.claim.run_id},
                ).first()
            if wait_evidence and wait_evidence.wait_event_type == "Lock":
                break
            time.sleep(0.05)
        else:
            pytest.fail(f"owned writer PID {writer_pid} never waited at {boundary}")
        blocker_pid = holder.execute(text("SELECT pg_backend_pid()")).scalar_one()
        assert blocker_pid in wait_evidence[3], (writer_pid, wait_evidence)
        clock_sample = None
        if expire_during_wait:
            expiry_deadline = time.monotonic() + 10
            while time.monotonic() < expiry_deadline:
                with engine.connect() as clock:
                    evidence = clock.execute(
                        text(
                            "SELECT clock_timestamp(), job.lease_until, "
                            "clock_timestamp() >= job.lease_until, "
                            "activity.wait_event_type, pg_blocking_pids(activity.pid) "
                            "FROM run_jobs AS job CROSS JOIN pg_stat_activity AS activity "
                            "WHERE job.run_id=:run AND activity.pid=:pid"
                        ),
                        {"run": lane.claim.run_id, "pid": writer_pid},
                    ).first()
                    if evidence and evidence[2]:
                        assert evidence[3] == "Lock" and blocker_pid in evidence[4]
                        clock_sample = (evidence[0], evidence[1])
                        break
                time.sleep(0.05)
            assert clock_sample is not None, (
                "database clock never proved expiry during lock wait"
            )
        else:
            with engine.connect() as clock:
                evidence = clock.execute(
                    text(
                        "SELECT clock_timestamp(), job.lease_until, "
                        "clock_timestamp() < job.lease_until, activity.wait_event_type, "
                        "pg_blocking_pids(activity.pid) "
                        "FROM run_jobs AS job CROSS JOIN pg_stat_activity AS activity "
                        "WHERE job.run_id=:run AND activity.pid=:pid"
                    ),
                    {"run": lane.claim.run_id, "pid": writer_pid},
                ).first()
            assert evidence and evidence[2]
            assert evidence[3] == "Lock" and blocker_pid in evidence[4]
            clock_sample = (evidence[0], evidence[1])
        transaction.commit()
        holder.close()
        holder = None
        assert finished.wait(timeout=15)
        worker.join(timeout=15)
        assert not worker.is_alive() and finished.is_set()
        if expire_during_wait:
            assert not result
            assert writer_pid not in owned_commits
            assert len(worker_error) == 1
            assert isinstance(worker_error[0], HTTPException)
            assert worker_error[0].detail["error"]["code"] == "lease_lost"
        else:
            assert len(result) == 1 and not worker_error
            assert owned_commits == [writer_pid]
        with factory() as verify:
            bindings_after = full_rows(
                verify, TaskInputBinding, TaskInputBinding.task_id == task.id
            )
            assert (
                bindings_after == bindings_before
                if expire_during_wait
                else len(bindings_after) == len(bindings_before) + 1
            )
            assert (
                full_rows(verify, TaskRecord, TaskRecord.id == task.id) == task_before
            )
            assert (
                full_rows(verify, TaskPlanRecord, TaskPlanRecord.task_id == task.id)
                == plan_before
            )
            assert (
                full_rows(verify, Artifact, Artifact.id == committed_artifact.id)
                == evidence_artifact_before
            )
        print(
            f"Q3C boundary={boundary} expiry={expire_during_wait} writer_pid={writer_pid} "
            f"blocker_pid={blocker_pid} blocker_table={boundary} wait_event={wait_evidence.wait_event} "
            f"database_clock={clock_sample[0]} persisted_lease_until={clock_sample[1]}"
        )
    finally:
        event.remove(engine, "commit", record_owned_commit)
        if holder is not None:
            holder.close()
        if "worker" in locals() and worker.is_alive():
            worker.join(timeout=15)
        if "worker" in locals():
            worker_acknowledged = finished.is_set() and not worker.is_alive()
            with backend_lock:
                tracker_empty = not active_backends
            if worker_acknowledged and tracker_empty:
                engine._q3_worker_schema_cleanup_safe = True
            else:
                engine._q3_worker_schema_cleanup_safe = False
            if worker_acknowledged:
                assert tracker_empty, (
                    "worker acknowledged exit with owned PID still tracked"
                )
        lane.db.close()
