"""Lifecycle integration for parked task decisions."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from src.openship.messaging.recovery import _RecoveryResource
from src.openship.runs.models import Outbox, Run, RunJob
from src.openship.runs.service import request_cancel
from src.openship.runs.tasks.decisions import park_task_wait
from src.openship.runs.tasks.models import TaskDecisionRecord, TaskRecord
from tests.conftest import TestSessionLocal
from tests.test_messaging_command_claim import _body, _command
from tests.test_messaging_consumer import _prepare, _settle
from tests.test_task_state import _identity


def test_exhausted_parked_delivery_settles_without_requeue():
    from src.openship.messaging.exhaustion import record_exhaustion_observation
    from src.openship.messaging.failure import JetStreamSourceIdentity

    with TestSessionLocal() as db:
        run_id, _, row_id = _command(db)
        db.get(Run, run_id).graph_version = 5
        db.commit()
        body, subject = _body(db, row_id)
        prepared = _prepare(db, body, subject)
        with TestSessionLocal() as execution:
            park_task_wait(
                execution,
                prepared.decision.claim,
                kind="clarification",
                prompt="Question?",
                now=datetime.now(UTC),
            )
            execution.commit()
        receipt = record_exhaustion_observation(
            db,
            body=body,
            subject=subject,
            source_identity=JetStreamSourceIdentity(
                "OS_RUNS", 99181, datetime.now(UTC)
            ),
            delivery_count=10,
        )
        assert receipt.state == "settling"
        assert db.get(Run, run_id).status == "waiting_input"
        assert (
            db.query(Outbox).filter_by(run_id=run_id, destination="command").count()
            == 1
        )


def test_cutover_preserves_durable_task_wait():
    from src.openship.messaging.migration import _classify_runs
    from src.openship.messaging.models import MessageTransportState

    with TestSessionLocal() as db:
        _, _, _, run, claim = _identity(db)
        park_task_wait(
            db, claim, kind="clarification", prompt="Question?", now=datetime.now(UTC)
        )
        db.commit()
        counts, blocked, _, _ = _classify_runs(
            db,
            schema_stage="phase6a",
            state=db.get(MessageTransportState, 1),
            only_run_ids=[run.id],
            lock_rows=True,
        )
        assert blocked == 0
        assert counts == {"waiting_preserved": 1}


def test_worker_never_starts_graph_for_parked_claim(monkeypatch):
    from src.openship.runs import worker

    with TestSessionLocal() as db:
        _, _, _, _, claim = _identity(db)
        park_task_wait(
            db, claim, kind="clarification", prompt="Question?", now=datetime.now(UTC)
        )
        db.commit()
    instance = object.__new__(worker.Worker)
    instance.worker_id = "stale-worker"
    instance.Session = TestSessionLocal
    called = []

    def forbidden(*args):
        called.append(True)
        raise AssertionError("parked claim reached graph resolution")

    monkeypatch.setattr(worker, "resolve_graph", forbidden)
    assert instance.process_job(claim) is False
    assert not called


def test_decision_event_rejects_invalid_payload():
    import pytest
    from pydantic import ValidationError

    from src.openship.events.service import append_event

    with TestSessionLocal() as db:
        _, _, conversation, run, _ = _identity(db)
        with pytest.raises(ValidationError):
            append_event(
                db, conversation.id, run.id, "task.decision_resolved", {"state": "open"}
            )


@pytest.mark.parametrize(
    "event_type", ["task.decision_requested", "task.decision_resolved"]
)
def test_decision_event_extras_never_reach_public_reads(event_type):
    import uuid

    from pydantic import ValidationError

    from src.openship.events.routes import _sse_envelope, _sse_format
    from src.openship.events.service import append_event, read_snapshot, stream_events

    with TestSessionLocal() as db:
        user, _, conversation, run, _ = _identity(db)
        payload = {
            "schema_version": 1,
            "run_id": str(run.id),
            "revision": 0,
            "request_id": str(uuid.uuid4()),
        }
        if event_type.endswith("requested"):
            payload.update(
                kind="clarification",
                prompt="Question?",
                expires_at=datetime.now(UTC).isoformat(),
            )
        else:
            payload.update(state="answered")
        payload.update(
            answer="private-answer", configuration={"credential": "private-value"}
        )
        with pytest.raises(ValidationError):
            append_event(db, conversation.id, run.id, event_type, payload)
        del payload["answer"], payload["configuration"]
        event = append_event(db, conversation.id, run.id, event_type, payload)
        db.commit()
        snapshot = read_snapshot(db, user.id, str(conversation.id))
        stream = stream_events(db, user.id, str(conversation.id), after_sequence=-1)
        sse = _sse_format(str(event.id), event.type, _sse_envelope(event))
        for public in (snapshot.model_dump_json(), stream.model_dump_json(), sse):
            assert "private-answer" not in public
            assert "private-value" not in public
            assert event_type in public


def test_wait_ack_releases_slot_without_terminal_message():
    with TestSessionLocal() as db:
        run_id, job_id, row_id = _command(db)
        db.get(Run, run_id).graph_version = 5
        db.commit()
        body, subject = _body(db, row_id)
        prepared = _prepare(db, body, subject)
        with TestSessionLocal() as execution:
            park_task_wait(
                execution,
                prepared.decision.claim,
                kind="clarification",
                prompt="Question?",
                now=datetime.now(UTC),
            )
            execution.commit()
        result = _settle(db, prepared)
        assert (result.action, result.code) == ("ack", "task_wait")
        assert db.get(Run, run_id).ended_at is None
        assert db.get(RunJob, job_id).owner_id is None


def test_stale_delivery_cannot_claim_waiting_task():
    with TestSessionLocal() as db:
        run_id, _, row_id = _command(db)
        db.get(Run, run_id).graph_version = 5
        db.commit()
        body, subject = _body(db, row_id)
        prepared = _prepare(db, body, subject)
        with TestSessionLocal() as execution:
            park_task_wait(
                execution,
                prepared.decision.claim,
                kind="clarification",
                prompt="Question?",
                now=datetime.now(UTC),
            )
            execution.commit()
        # A stale, independently identified command must not acquire the parked run.
        from src.openship.runs.queue import claim_run

        result = claim_run(
            db,
            run_id=run_id,
            generation=prepared.command.dispatch_generation,
            epoch=prepared.command.transport_epoch,
            worker_id="stale",
            lease_seconds=30,
        )
        assert result.kind == "disposed"


def test_cancel_supersedes_pending_decision():
    with TestSessionLocal() as db:
        user, _, _, run, claim = _identity(db)
        request = park_task_wait(
            db, claim, kind="clarification", prompt="Question?", now=datetime.now(UTC)
        ).pending_decision
        db.commit()
        request_cancel(db, user.id, str(run.id))
        decision = (
            db.query(TaskDecisionRecord).filter_by(request_id=request.request_id).one()
        )
        task = db.query(TaskRecord).filter_by(run_id=run.id).one()
        assert decision.state == "cancelled"
        assert task.status == "cancelled"
        assert (
            db.query(Outbox).filter_by(run_id=run.id, destination="command").count()
            == 0
        )


def test_expiry_runs_without_worker_slot():
    with TestSessionLocal() as db:
        _, _, _, run, claim = _identity(db)
        now = datetime.now(UTC)
        request = park_task_wait(
            db, claim, kind="clarification", prompt="Question?", now=now
        ).pending_decision
        decision = (
            db.query(TaskDecisionRecord).filter_by(request_id=request.request_id).one()
        )
        decision.expires_at = now - timedelta(seconds=1)
        run_id = run.id
        db.commit()
    _RecoveryResource("maintenance", TestSessionLocal).expire_task_decisions()
    with TestSessionLocal() as db:
        decision = db.query(TaskDecisionRecord).filter_by(run_id=run_id).one()
        assert decision.state == "expired"


def test_task_decision_http_commits_owned_choice(client):
    import uuid
    from types import SimpleNamespace

    from src.openship.auth.routes import require_jwt

    with TestSessionLocal() as db:
        user, _, _, run, claim = _identity(db)
        request = park_task_wait(
            db, claim, kind="clarification", prompt="Question?", now=datetime.now(UTC)
        ).pending_decision
        user_id, run_id = user.id, run.id
        db.commit()
    client.app.dependency_overrides[require_jwt] = lambda: SimpleNamespace(id=user_id)
    try:
        response = client.post(
            f"/api/runs/{run_id}/task-decisions",
            json={
                "client_request_id": str(uuid.uuid4()),
                "request_id": str(request.request_id),
                "plan_revision": request.plan_revision,
                "expected_digest": request.expected_digest,
                "action": "answer",
                "answer": "Answer",
            },
        )
        # Unpinned test runs cannot resume; the route must preserve the service's conflict.
        assert response.status_code == 409
    finally:
        client.app.dependency_overrides.pop(require_jwt, None)


def test_http_reject_commits_replays_and_hides_from_other_user(client):
    import uuid
    from types import SimpleNamespace

    from src.openship.auth.routes import require_jwt
    from src.openship.runs.tasks.state import save_plan
    from tests.test_task_state import _plan

    with TestSessionLocal() as db:
        user, _, _, run, claim = _identity(db)
        save_plan(db, claim, _plan(), expected_revision=0)
        request = park_task_wait(
            db,
            claim,
            kind="plan_confirmation",
            prompt="Approve?",
            now=datetime.now(UTC),
        ).pending_decision
        user_id, run_id = user.id, run.id
        db.commit()
    payload = {
        "client_request_id": str(uuid.uuid4()),
        "request_id": str(request.request_id),
        "plan_revision": request.plan_revision,
        "expected_digest": request.expected_digest,
        "action": "reject",
    }
    try:
        client.app.dependency_overrides[require_jwt] = lambda: SimpleNamespace(
            id=uuid.uuid4()
        )
        assert (
            client.post(f"/api/runs/{run_id}/task-decisions", json=payload).status_code
            == 404
        )
        client.app.dependency_overrides[require_jwt] = lambda: SimpleNamespace(
            id=user_id
        )
        first = client.post(f"/api/runs/{run_id}/task-decisions", json=payload)
        assert first.status_code == 200
        assert first.json()["status"] == "cancelled"
        assert (
            client.post(f"/api/runs/{run_id}/task-decisions", json=payload).json()
            == first.json()
        )
        with TestSessionLocal() as db:
            assert (
                db.query(TaskDecisionRecord)
                .filter_by(request_id=request.request_id)
                .one()
                .state
                == "rejected"
            )
            assert (
                db.query(Outbox).filter_by(run_id=run_id, destination="command").count()
                == 0
            )
    finally:
        client.app.dependency_overrides.pop(require_jwt, None)


def test_http_decision_requires_authentication(client):
    import uuid

    with TestSessionLocal() as db:
        _, _, _, run, claim = _identity(db)
        request = park_task_wait(
            db, claim, kind="clarification", prompt="Question?", now=datetime.now(UTC)
        ).pending_decision
        run_id = run.id
        db.commit()
    response = client.post(
        f"/api/runs/{run_id}/task-decisions",
        json={
            "client_request_id": str(uuid.uuid4()),
            "request_id": str(request.request_id),
            "plan_revision": request.plan_revision,
            "expected_digest": request.expected_digest,
            "action": "answer",
            "answer": "test answer",
        },
    )
    assert response.status_code == 401
    with TestSessionLocal() as db:
        assert (
            db.query(TaskDecisionRecord)
            .filter_by(request_id=request.request_id)
            .one()
            .state
            == "open"
        )
        assert (
            db.query(Outbox).filter_by(run_id=run_id, destination="command").count()
            == 0
        )


def test_http_confirmation_commits_one_outbox_intent(client, monkeypatch):
    import uuid
    from types import SimpleNamespace

    from src.openship.auth.routes import require_jwt
    from src.openship.config import settings
    from src.openship.runs.tasks.state import save_plan
    from src.openship.sandboxes.profiles import reset_runtime_catalog
    from tests.test_task_decisions import _pinned_execution
    from tests.test_task_state import _plan

    monkeypatch.setattr(settings, "sandbox_endpoint", "http://sandbox.test")
    monkeypatch.setattr(settings, "sandbox_deployment_id", "test-deployment")
    try:
        with TestSessionLocal() as db:
            user, project, conversation, run, claim = _identity(db)
            _pinned_execution(run, user, project, conversation)
            db.flush()
            save_plan(db, claim, _plan(), expected_revision=0)
            request = park_task_wait(
                db,
                claim,
                kind="plan_confirmation",
                prompt="Approve?",
                now=datetime.now(UTC),
            ).pending_decision
            user_id, run_id = user.id, run.id
            db.commit()
        payload = {
            "client_request_id": str(uuid.uuid4()),
            "request_id": str(request.request_id),
            "plan_revision": request.plan_revision,
            "expected_digest": request.expected_digest,
            "action": "confirm",
        }
        client.app.dependency_overrides[require_jwt] = lambda: SimpleNamespace(
            id=user_id
        )
        first = client.post(f"/api/runs/{run_id}/task-decisions", json=payload)
        assert first.status_code == 200
        assert (
            client.post(f"/api/runs/{run_id}/task-decisions", json=payload).json()
            == first.json()
        )
        with TestSessionLocal() as db:
            assert db.get(Run, run_id).status == "queued"
            assert (
                db.query(Outbox).filter_by(run_id=run_id, destination="command").count()
                == 1
            )
    finally:
        reset_runtime_catalog()
        client.app.dependency_overrides.pop(require_jwt, None)


def test_incomplete_parking_never_authorizes_delivery_ack():
    with TestSessionLocal() as db:
        run_id, job_id, row_id = _command(db)
        body, subject = _body(db, row_id)
        prepared = _prepare(db, body, subject)
        with TestSessionLocal() as execution:
            run = execution.get(Run, run_id)
            job = execution.get(RunJob, job_id)
            run.status = "waiting_input"
            run.fence += 1
            job.fence = run.fence
            job.owner_id = job.lease_until = None
            execution.commit()
        disposition = _settle(db, prepared)
        assert (disposition.action, disposition.code) == (
            "reconcile",
            "task_wait_incomplete",
        )


def test_unclaimed_incomplete_wait_is_not_acknowledged():
    with TestSessionLocal() as db:
        run_id, _, row_id = _command(db)
        db.get(Run, run_id).status = "waiting_input"
        db.commit()
        body, subject = _body(db, row_id)
        result = _prepare(db, body, subject)
        assert result.disposition.action == "reconcile"


@pytest.mark.asyncio
async def test_parked_delivery_returns_execution_pool_capacity():
    import asyncio

    from src.openship.messaging.executor import ExecutionPool

    def park(db, claim):
        park_task_wait(
            db, claim, kind="clarification", prompt="Question?", now=datetime.now(UTC)
        )
        db.commit()

    with TestSessionLocal() as db:
        _, _, _, _, claim = _identity(db)
        db.commit()
    pool = ExecutionPool(1, TestSessionLocal)
    try:
        async with pool.reserve() as slot:
            await slot.run(park, claim)
        async with asyncio.timeout(1):
            async with pool.reserve() as slot:
                assert await slot.run(lambda db: db.is_active)
    finally:
        await pool.close()


# --- Slice 6C: the parked-wait doors over the whole v6 wait surface ---


def _parked_wait(db, kind: str, status: str, *, expires_in: timedelta):
    """One committed parking transaction, restated as the maintained park door's
    record: a v6 run at the exact waiting status the open request names, its
    task and job fences moved with the run, and the claim already released.
    ``expires_in`` is the request's wall-clock deadline from now."""
    from src.openship.runs.models import RunJob
    from src.openship.runs.sessions.models import ConversationSession
    from src.openship.runs.tasks.models import TaskDecisionRecord, TaskRecord
    from tests.test_task_state import _identity

    user, project, conversation, run, _claim = _identity(db)
    run.graph_version = 6
    run.status = status
    session = ConversationSession(
        conversation_id=conversation.id,
        project_id=project.id,
        epoch=1,
        graph_version=6,
        state_version=1,
        owner_run_id=run.id,
        owner_fence=run.fence,
        status="active",
    )
    db.add(session)
    db.flush()
    run.session_id = session.id
    task = TaskRecord(
        run_id=run.id,
        project_id=project.id,
        conversation_id=conversation.id,
        initiator_id=user.id,
        graph_version=6,
        status="waiting",
        fence=run.fence,
    )
    db.add(task)
    db.flush()
    db.add(
        TaskDecisionRecord(
            task_id=task.id,
            run_id=run.id,
            request_id=uuid.uuid4(),
            kind=kind,
            plan_revision=1,
            expected_digest="f" * 64,
            state="open",
            schema_version=2,
            expires_at=datetime.now(UTC) + expires_in,
        )
    )
    job = db.query(RunJob).filter_by(run_id=run.id).one()
    job.fence = run.fence
    job.owner_id = job.lease_until = None
    db.commit()
    return run, task


@pytest.mark.parametrize(
    "kind,status,acknowledged",
    [
        ("plan_confirmation", "waiting_plan", True),
        ("configuration", "waiting_config", True),
        ("clarification", "waiting_input", True),
        ("recovery", "waiting_input", True),
        ("execution_continuation", "waiting_input", False),
        ("repair_cycle", "waiting_input", False),
        ("combined_continuation", "waiting_input", False),
    ],
)
def test_parked_wait_pairs_run_status_with_request_kind(kind, status, acknowledged):
    """All 7 wait kinds park at the exact status ``_park_v6_interrupt`` now
    writes, and the delivery door recognizes the parked transaction for each
    of them only when the run's status names that kind: the four human-facing
    kinds ack the wait, the three continuation kinds stay governed by the
    resolution hook, so an open one keeps ``task_wait_incomplete``."""
    from src.openship.messaging.delivery import durable_task_wait
    from src.openship.runs.models import RunJob

    with TestSessionLocal() as db:
        run, _task = _parked_wait(db, kind, status, expires_in=timedelta(hours=1))
        job = db.query(RunJob).filter_by(run_id=run.id).one()
        assert durable_task_wait(db, run, job) is acknowledged


@pytest.mark.parametrize(
    "kind",
    ["execution_continuation", "repair_cycle", "combined_continuation"],
)
def test_continuation_wait_resolves_only_after_the_wall_clock_passes(kind):
    """The three continuation kinds are governed by ``resolved_wait_reconciliation``
    through the wait-to-END door: an OPEN request before its deadline reconciles
    nothing (the delivery side never auto-resolves), the same request past its
    deadline writes the durable ``expired`` word and times the run out."""
    from src.openship.messaging.delivery import resolved_wait_reconciliation
    from src.openship.runs.models import Run
    from src.openship.runs.tasks.models import TaskDecisionRecord

    with TestSessionLocal() as db:
        run, _task = _parked_wait(
            db, kind, "waiting_input", expires_in=timedelta(hours=1)
        )
        assert resolved_wait_reconciliation(db, run) is False
        decision = db.query(TaskDecisionRecord).filter_by(run_id=run.id).one()
        decision.expires_at = datetime.now(UTC) - timedelta(days=1)
        db.commit()
        assert resolved_wait_reconciliation(db, run) is True
        assert decision.state == "expired"
        assert db.get(Run, run.id).status == "timed_out"


def test_successor_run_parking_a_second_wait_passes_both_doors():
    """A successor run owns no TaskRecord of its own: the second wait it parked
    belongs to the task its continuation binding names, so both doors resolve
    the task through ``task_for_run`` instead of missing the park. The task's
    ledger now records the origin's settled wait as a schema-2 row this run
    does not own plus this run's open schema-2 row, and the hook resolves the
    wait by the run: the multi-wait ledger neither crashes nor lets the
    settled history hijack the later wait-to-END."""
    from src.openship.messaging.delivery import (
        durable_task_wait,
        resolved_wait_reconciliation,
    )
    from src.openship.runs.models import Run, RunJob
    from src.openship.runs.sessions.models import ConversationSession
    from src.openship.runs.tasks.models import (
        TaskDecisionRecord,
        TaskRecord,
        TaskRunBinding,
    )
    from tests.test_task_state import _identity

    with TestSessionLocal() as db:
        user, project, conversation, origin_run, claim = _identity(db)
        origin_run.graph_version = 6
        session = ConversationSession(
            conversation_id=conversation.id,
            project_id=project.id,
            epoch=1,
            graph_version=6,
            state_version=1,
            status="active",
        )
        db.add(session)
        db.flush()
        origin_run.session_id = session.id
        task = TaskRecord(
            run_id=origin_run.id,
            project_id=project.id,
            conversation_id=conversation.id,
            initiator_id=user.id,
            graph_version=6,
            status="waiting",
            fence=claim.fence,
        )
        db.add(task)
        db.flush()
        successor = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            session_id=session.id,
            graph_thread_id=str(session.id),
            status="waiting_input",
            kind="chat",
            graph_version=6,
            fence=claim.fence + 1,
        )
        db.add(successor)
        db.flush()
        session.owner_run_id = successor.id
        session.owner_fence = successor.fence
        task.fence = successor.fence
        db.add(
            RunJob(
                run_id=successor.id,
                fence=successor.fence,
                owner_id=None,
                lease_until=None,
            )
        )
        db.add(TaskRunBinding(task_id=task.id, run_id=successor.id))
        db.flush()
        # The origin's wait already settled as a schema-2 row this run does
        # not own: multi-wait history the later wait-to-END must ignore.
        db.add(
            TaskDecisionRecord(
                task_id=task.id,
                run_id=origin_run.id,
                request_id=uuid.uuid4(),
                kind="plan_confirmation",
                plan_revision=1,
                expected_digest="f" * 64,
                state="confirmed",
                schema_version=2,
                expires_at=datetime.now(UTC) - timedelta(days=1),
            )
        )
        # This run parked its own second wait, still open.
        db.add(
            TaskDecisionRecord(
                task_id=task.id,
                run_id=successor.id,
                request_id=uuid.uuid4(),
                kind="clarification",
                plan_revision=1,
                expected_digest="f" * 64,
                state="open",
                schema_version=2,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
        db.commit()
        successor_job = db.query(RunJob).filter_by(run_id=successor.id).one()
        assert durable_task_wait(db, successor, successor_job) is True
        assert resolved_wait_reconciliation(db, successor) is False
        open_row = db.query(TaskDecisionRecord).filter_by(run_id=successor.id).one()
        open_row.expires_at = datetime.now(UTC) - timedelta(days=1)
        db.commit()
        assert resolved_wait_reconciliation(db, successor) is True
        assert open_row.state == "expired"
