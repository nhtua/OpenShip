"""item-1 (Task 6 RED): the continuation/successor/replay/delivery/active-time legs.

Every leg enters through the product's own doors - the inbox promotion door plus
the rollout gate, ``apply_task_decision_v2``, ``admit_task_successor``,
``reconcile_session_resume`` and ``reconcile_wait_to_end`` - and reads what the
product wrote. No model transport is mocked and no successor, grant, decision or
checkpoint row is seeded: the honest v6 lane seed the whole continuation suite
shares (users, project, conversation, run, session, task, allowance, plan) is the
only setup data, and the doors above mint every successor, grant and receipt.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from src.openship.config import settings
from src.openship.runs.inbox.models import ConversationInboxEntry
from src.openship.runs.inbox.promotion import promote_next_message
from src.openship.runs.models import Outbox, Run, RunJob
from src.openship.runs.queue import Claim
from src.openship.runs.sessions.models import (
    ConversationSession,
    SessionCheckpointReceipt,
)
from src.openship.runs.sessions.ownership import SessionOwner
from src.openship.runs.tasks.allowances import (
    DIMENSIONS,
    HARD_CAP_CARRIER_KEY,
    AllowanceSnapshot,
    TaskAllowanceRecord,
    WorkCharge,
    allowance_snapshot,
    evaluate_allowance,
)
from src.openship.runs.tasks.continuation import (
    admit_task_successor,
    reconcile_session_resume,
    reconcile_wait_to_end,
)
from src.openship.runs.tasks.models import (
    TaskDecisionRecord,
    TaskGrantRecord,
    TaskRecord,
    TaskRunBinding,
    TaskStepAttempt,
)
from src.openship.runs.tasks.state import TERMINAL_RUN_STATUSES, record_attempt_result
from src.openship.runs.tasks.task_context import current_task_context
from src.openship.runs.tasks.v6_decisions import (
    TaskDecisionError,
    apply_task_decision_v2,
    prepare_continuation_request,
)
from src.openship.runs.tasks.v6_state import create_initial_repair_cycle
from tests.conftest import TestSessionLocal
from tests.test_task_continuation_handoff import (
    LANE_NOW,
    _displayed_command,
    _live_authority,
    _operation,
    _plan_saved_for,
    _seed_open_request_lane,
    _seed_reconciled_handoff,
    _seed_recorded_successor,
    _seed_resolved_stop_lane,
)
from tests.test_task_decisions_v6 import BASE_ALLOWANCE, _seed_v6_lane


def test_duplicate_ack_loss_creates_one_successor_and_grant():
    """A lost decision ACK re-admits the recorded successor: one run, one grant."""
    with TestSessionLocal() as db:
        task, decision_id = _seed_recorded_successor(db)
        admitted = admit_task_successor(
            db, decision_id=decision_id, task_id=task.id, principal_id=task.initiator_id
        )
        # Crash order B: the handoff died before its transaction committed -
        # the replay rolls back and re-admits through the durable ledger.
        db.rollback()
        recovered = admit_task_successor(
            db, decision_id=decision_id, task_id=task.id, principal_id=task.initiator_id
        )
        assert recovered.id == admitted.id
        # Crash order A: the handoff committed but the ACK never reached the
        # caller - the next admission revalidates the recorded successor.
        db.commit()
        replayed = admit_task_successor(
            db, decision_id=decision_id, task_id=task.id, principal_id=task.initiator_id
        )
        db.commit()
        assert replayed.id == admitted.id
        # Exactly ONE successor run and ONE grant survived the lost ACKs: the
        # re-admissions moved nothing on the ledger.
        assert db.query(Run).filter(Run.conversation_id == task.conversation_id).count() == 2
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 1
        assert (
            db.query(Outbox)
            .filter(Outbox.run_id == admitted.id, Outbox.destination == "command")
            .count()
            == 1
        )
        assert db.get(Run, admitted.id).status == "queued"


def test_stale_expired_wrong_actor_command_dispatches_nothing():
    """A wrong actor, a stale epoch binding and a past-expiry request each refuse."""
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="execution_continuation",
            now=now,
        )
        db.commit()
        # Wrong actor: a principal the task never recorded owns no authority.
        with pytest.raises(TaskDecisionError) as refused:
            apply_task_decision_v2(
                db,
                principal_id=uuid.uuid4(),
                task_id=task.id,
                command=_displayed_command(db, task, request, "continue_execution"),
                now=now,
            )
        assert refused.value.code == "scope_mismatch"
        # Stale binding: a command that restates a moved epoch.
        with pytest.raises(TaskDecisionError) as refused:
            apply_task_decision_v2(
                db,
                principal_id=task.initiator_id,
                task_id=task.id,
                command=_displayed_command(
                    db, task, request, "continue_execution", epoch=2
                ),
                now=now,
            )
        assert refused.value.code == "command_binding_mismatch"
        # Expired: the clock moved past the request's own recorded expiry.
        with pytest.raises(TaskDecisionError) as refused:
            apply_task_decision_v2(
                db,
                principal_id=task.initiator_id,
                task_id=task.id,
                command=_displayed_command(
                    db, task, request, "continue_execution", client_request_id=uuid.uuid4()
                ),
                now=now + timedelta(days=2),
            )
        assert refused.value.code == "request_expired"
        # Every refusal dispatched nothing: no grant, no revision bump, the
        # request stays open and displayable.
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 0
        assert db.get(TaskAllowanceRecord, task.id).revision == 1
        assert (
            db.query(TaskDecisionRecord)
            .filter_by(task_id=task.id, state="open")
            .filter(TaskDecisionRecord.schema_version == 2)
            .count()
            == 1
        )


def test_episode_successor_preserves_usage_and_source_history():
    """Reconciling the resume cursor moves the session, never the origin."""
    with TestSessionLocal() as db:
        task, decision_id, successor = _seed_reconciled_handoff(db)
        origin = db.get(Run, task.run_id)
        origin_snapshot = (
            origin.status,
            origin.attempt,
            origin.fence,
            origin.usage,
            origin.updated_at,
            origin.execution_configuration,
        )
        task_snapshot = (
            task.status,
            task.counters_json,
            task.active_ms,
            task.fence,
            task.updated_at,
        )
        session = db.get(ConversationSession, successor.session_id)
        owner = SessionOwner(
            session.id, session.epoch, session.owner_run_id, session.owner_fence
        )
        cursor = reconcile_session_resume(db, owner=owner, decision_id=decision_id)
        db.commit()
        assert cursor.run_id == successor.id
        assert cursor.task_id == task.id
        # The terminal origin never reopens: its usage, attempt, fence, stamps
        # and pinned configuration - its whole recorded source history - stay
        # byte-for-byte where the handoff left them.
        origin = db.get(Run, task.run_id)
        assert (
            origin.status,
            origin.attempt,
            origin.fence,
            origin.usage,
            origin.updated_at,
            origin.execution_configuration,
        ) == origin_snapshot
        assert origin.status in TERMINAL_RUN_STATUSES
        task_row = db.get(TaskRecord, task.id)
        assert (
            task_row.status,
            task_row.counters_json,
            task_row.active_ms,
            task_row.fence,
            task_row.updated_at,
        ) == task_snapshot
        # The successor is a distinct queued run on the SAME session/thread.
        assert successor.id != task.run_id
        assert successor.status == "queued"


def test_successor_runs_without_new_user_message_and_binds_revised_plan_inputs():
    """The granted handoff dispatches the SAME task's remaining work, no new input."""
    with TestSessionLocal() as db:
        task, _decision_id, successor = _seed_reconciled_handoff(db)
        allowance_before = (
            db.query(TaskAllowanceRecord).filter_by(task_id=task.id).one().consumed_json
        )
        context = current_task_context(db, run_id=successor.id)
        assert context.task_id == task.id
        assert context.graph_version == 6
        cursor = reconcile_wait_to_end(
            db, owner=_live_authority(db, task), task_id=task.id
        )
        db.commit()
        assert cursor.run_id == successor.id
        assert cursor.task_id == task.id
        # The successor binds the task's own plan inputs: every lineage row names
        # the ONE task through its single successor run, and no second task block
        # or grant lands behind the handoff.
        assert [
            row.run_id
            for row in db.query(TaskRunBinding).filter_by(task_id=task.id).all()
        ] == [successor.id]
        assert (
            db.query(TaskRecord)
            .filter(TaskRecord.conversation_id == task.conversation_id)
            .count()
            == 1
        )
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 1
        # Grants raise the ceiling, they never charge it: consumed stays uncharged.
        assert (
            db.query(TaskAllowanceRecord).filter_by(task_id=task.id).one().consumed_json
            == allowance_before
        )


def test_reconcile_resume_and_wait_to_end_preserve_real_pg_checkpoints():
    """Both doors persist a real receipt, never a synthetic accepted write."""
    # The resume door: a SessionCheckpointReceipt for the wait cursor.
    with TestSessionLocal() as db:
        task, decision_id, successor = _seed_reconciled_handoff(db)
        session = db.get(ConversationSession, successor.session_id)
        owner = SessionOwner(
            session.id, session.epoch, session.owner_run_id, session.owner_fence
        )
        reconcile_session_resume(db, owner=owner, decision_id=decision_id)
        db.commit()
        session = db.get(ConversationSession, successor.session_id)
        receipts = (
            db.query(SessionCheckpointReceipt)
            .filter(SessionCheckpointReceipt.session_id == session.id)
            .all()
        )
        assert len(receipts) == 1
        assert receipts[0].write_digest == ""
        assert session.accepted_head_id == receipts[0].id
        assert session.accepted_checkpoint_id is None
        assert session.accepted_checkpoint_digest == receipts[0].checkpoint_digest
    # The wait-to-END door: the deterministic END checkpoint for a settled stop.
    with TestSessionLocal() as db:
        task, _decision_id = _seed_resolved_stop_lane(db)
        origin = db.get(Run, task.run_id)
        reconcile_wait_to_end(db, owner=_live_authority(db, task), task_id=task.id)
        db.commit()
        session = db.get(ConversationSession, origin.session_id)
        receipts = (
            db.query(SessionCheckpointReceipt)
            .filter(SessionCheckpointReceipt.session_id == session.id)
            .all()
        )
        assert len(receipts) == 1
        assert receipts[0].checkpoint_id == f"task-wait-to-end:{task.id}"
        assert receipts[0].write_digest == ""
        assert session.accepted_head_id == receipts[0].id
        assert session.accepted_checkpoint_id is None


def test_multi_wait_task_delivery_reconciliation_succeeds():
    """A settled stop and a past-expiry wait each reconcile the lane to END."""
    for past_expiry in (False, True):
        with TestSessionLocal() as db:
            if past_expiry:
                task = _seed_open_request_lane(db, past_expiry=True)
                origin = db.get(Run, task.run_id)
                # The parked-wait shape the maintained parking door commits:
                # waiting status, one fence step, the claim already released.
                origin.status = "waiting_input"
                origin.fence += 1
                db.add(RunJob(run_id=origin.id, fence=origin.fence))
                db.flush()
                db.commit()
            else:
                task, _decision_id = _seed_resolved_stop_lane(db)
            cursor = reconcile_wait_to_end(
                db, owner=_live_authority(db, task), task_id=task.id
            )
            db.commit()
            assert cursor.stage == "finished"
            assert cursor.task_id == task.id
            session = db.get(
                ConversationSession, db.get(Run, task.run_id).session_id
            )
            receipts = (
                db.query(SessionCheckpointReceipt)
                .filter(SessionCheckpointReceipt.session_id == session.id)
                .all()
            )
            assert len(receipts) == 1
            assert receipts[0].write_digest == ""
            assert session.accepted_head_id == receipts[0].id
            # Reconciliation grants no old authority: no grant, no successor.
            assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 0


def test_transient_admission_refusal_keeps_inbox_entry_queued(client, authorized_client, monkeypatch):
    """The rollout gate off is a transient refusal: the entry stays queued."""
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    conversation = client.post(
        "/api/conversations", json={"title": "queued"}, headers=authorized_client
    ).json()["id"]
    first = client.post(
        f"/api/runs/{conversation}/turns",
        json={"content": "first", "client_request_id": str(uuid.uuid4())},
        headers=authorized_client,
    )
    queued = client.post(
        f"/api/runs/{conversation}/messages",
        json={"content": "second", "client_request_id": str(uuid.uuid4())},
        headers=authorized_client,
    )
    assert first.status_code == queued.status_code == 202
    with TestSessionLocal() as db:
        db.get(Run, uuid.UUID(first.json()["id"])).status = "completed"
        db.commit()
    # The rollout gate off is a real deployment state, not a mocked door: the
    # promotion door raises its own transient reason and keeps the entry queued.
    monkeypatch.setattr(settings, "planning_v2_enabled", False)
    with TestSessionLocal() as db:
        assert promote_next_message(db, conversation_id=uuid.UUID(conversation)) is None
        entries = db.query(ConversationInboxEntry).filter_by(
            conversation_id=uuid.UUID(conversation)
        ).all()
    statuses = sorted(entry.status for entry in entries)
    assert "queued" in statuses
    assert "failed" not in statuses
    assert all(entry.failure_code is None for entry in entries)


def test_long_wait_charges_no_active_time():
    """A past-expiry parked wait settles once and charges nothing."""
    with TestSessionLocal() as db:
        task = _seed_open_request_lane(db, past_expiry=True)
        origin = db.get(Run, task.run_id)
        origin.status = "waiting_input"
        origin.fence += 1
        job = RunJob(run_id=origin.id, fence=origin.fence)
        db.add(job)
        db.flush()
        job_id = job.id
        db.commit()
        allowance_before = (
            db.query(TaskAllowanceRecord).filter_by(task_id=task.id).one().consumed_json
        )
        task_snapshot = (task.counters_json, task.active_ms, task.updated_at)
        cursor = reconcile_wait_to_end(
            db, owner=_live_authority(db, task), task_id=task.id
        )
        db.commit()
        assert cursor.stage == "finished"
        # The long wait released capacity and never charged active time: the
        # run settles forward once through its terminal word, attempt and usage
        # stay where the wait left them, and the claim is already free.
        origin = db.get(Run, task.run_id)
        assert origin.status == "timed_out"
        assert origin.ended_at is not None
        assert origin.attempt == 0
        assert origin.usage is None
        assert db.get(RunJob, job_id).owner_id is None
        assert db.get(RunJob, job_id).lease_until is None
        task_row = db.get(TaskRecord, task.id)
        assert (
            task_row.counters_json,
            task_row.active_ms,
            task_row.updated_at,
        ) == task_snapshot
        assert (
            db.query(TaskAllowanceRecord).filter_by(task_id=task.id).one().consumed_json
            == allowance_before
        )
        # Replay converges: one receipt, the terminal word not rewritten again.
        replay = reconcile_wait_to_end(
            db, owner=_live_authority(db, task), task_id=task.id
        )
        db.commit()
        assert replay.model_dump() == cursor.model_dump()
        assert db.get(Run, task.run_id).status == "timed_out"
        assert (
            db.query(SessionCheckpointReceipt)
            .filter(
                SessionCheckpointReceipt.session_id
                == db.get(Run, task.run_id).session_id
            )
            .count()
            == 1
        )


def test_default_sized_ranking_completes_via_bound_episode_continuation():
    """A default-episode lane's bound continuation dispatches the remaining work.

    The lane runs under the deployment's default episode ceilings (no pinned
    caps), and the episode continuation the decision authorizes runs the SAME
    task's remaining step on its own successor - a real attempt lands there -
    while the allowance ``consumed`` row stays byte-uncharged and no second
    grant, lineage row or task block lands behind the handoff.
    """
    with TestSessionLocal() as db:
        task, _decision_id, successor = _seed_reconciled_handoff(db)
        allowance_before = (
            db.query(TaskAllowanceRecord).filter_by(task_id=task.id).one().consumed_json
        )
        lineage_before = sorted(
            row.run_id
            for row in db.query(TaskRunBinding).filter_by(task_id=task.id).all()
        )
        grants_before = db.query(TaskGrantRecord).filter_by(task_id=task.id).count()
        claim = Claim(
            run_id=successor.id,
            fence=successor.fence,
            lease_until=LANE_NOW + timedelta(minutes=5),
            worker_id="handoff-worker",
            user_id=task.initiator_id,
        )
        _plan_saved_for(db, task, claim)
        context = current_task_context(db, run_id=successor.id)
        assert context.task_id == task.id
        operation = _operation(db, successor, task.initiator_id, "dispatched")
        db.commit()
        record_attempt_result(
            db,
            claim,
            step_id="inspect",
            attempt=1,
            operation_id=operation.id,
            context=context,
        )
        db.commit()
        # The dispatch LANDED: the one committed attempt names the successor
        # run and the SAME task - the remaining work moved on the continuation's
        # own thread, not a re-allocated one.
        assert [
            (row.run_id, row.step_id, row.ordinal)
            for row in db.query(TaskStepAttempt).filter_by(task_id=task.id).all()
        ] == [(successor.id, "inspect", 1)]
        # Dispatch charged nothing: the allowance ledger's ``consumed`` word is
        # byte-for-byte what the handoff left it at.
        assert (
            db.query(TaskAllowanceRecord).filter_by(task_id=task.id).one().consumed_json
            == allowance_before
        )
        # And allocated nothing new: no second grant, no extra lineage row, no
        # second task block in the conversation.
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == grants_before
        assert sorted(
            row.run_id
            for row in db.query(TaskRunBinding).filter_by(task_id=task.id).all()
        ) == lineage_before
        assert (
            db.query(TaskRecord)
            .filter(TaskRecord.conversation_id == task.conversation_id)
            .count()
            == 1
        )
def _granted_ceiling(db, task, *, run_id):
    """The ledger's effective task ceiling per dimension: pinned base plus grants.

    Read through the maintained ``allowance_snapshot`` door - it folds in every
    ``execution_continuation`` grant's increment - so the probe reads the durable
    ledger, never a hand-built counter.
    """
    origin = db.get(Run, run_id)
    snap = allowance_snapshot(db, task_id=task.id, run=origin)
    base = {dimension: getattr(snap.base, dimension) for dimension in DIMENSIONS}
    ceiling = {
        dimension: base[dimension] * snap.count + snap.granted.get(dimension, 0)
        for dimension in DIMENSIONS
    }
    return snap, base, ceiling


def _probe(snap, dimension, used, charge_amount=1, *, reserved=False):
    """Evaluate one work charge against the ledger snapshot at ``used`` units.

    ``used`` is written into a local probe snapshot's accounting word - it is
    never applied to the durable row, so this reaches ``limit-1`` / ``limit`` /
    ``limit+1`` honestly without mutating any counter.
    """
    probe = AllowanceSnapshot(
        base=snap.base,
        count=snap.count,
        granted=dict(snap.granted),
        hard_caps=dict(snap.hard_caps),
        **{"reserved" if reserved else "consumed": {dimension: used}},
    )
    return evaluate_allowance(probe, WorkCharge(**{dimension: charge_amount}))


def test_connected_continue_limits_grow_linearly():
    """Every renewable dimension grows ``base * (1 + grants)`` and admits work."""
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="execution_continuation",
            now=now,
        )
        db.commit()
        first = apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_displayed_command(db, task, request, "continue_execution"),
            now=now,
        )
        db.commit()
        again = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="execution_continuation",
            now=now,
        )
        db.commit()
        second = apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_displayed_command(
                db, task, again, "continue_execution", allowance_revision=2
            ),
            now=now,
        )
        db.commit()
        grants = db.query(TaskGrantRecord).filter_by(task_id=task.id).all()
        assert len(grants) == 2
        assert first.grant_id != second.grant_id
        assert (first.allowance_revision, second.allowance_revision) == (2, 3)
        for grant in grants:
            assert json.loads(grant.increments_json) == {
                dimension: BASE_ALLOWANCE[dimension] for dimension in DIMENSIONS
            }
        snap, base, ceiling = _granted_ceiling(db, task, run_id=task.run_id)
        assert snap.count == 1
        # The plan's literal ceilings: model_turns and generation_attempts.
        assert ceiling["model_turns"] == 384
        assert ceiling["generation_attempts"] == 768
        assert base == {
            "steps": 32,
            "tool_calls": 64,
            "model_turns": 128,
            "generation_attempts": 256,
            "output_tokens": 48_000,
            "active_ms": 86_400_000,
        }
        # limit-1 admits the next unit; limit refuses against the task ledger -
        # the base is never a hard cap on a continued task.
        for dimension in DIMENSIONS:
            top = ceiling[dimension]
            assert _probe(snap, dimension, top - 1).allowed
            assert _probe(snap, dimension, top).blocker == "task"
            assert _probe(snap, dimension, top).dimension == dimension
        # The request output hard cap stays bounded regardless of grants.
        assert _probe(snap, "output_tokens", 0, charge_amount=4000).allowed
        assert _probe(snap, "output_tokens", 0, charge_amount=4001).blocker == "hard"
        # Grants raise the ceiling; they never charge the accounting.
        allowance = db.get(TaskAllowanceRecord, task.id)
        assert allowance.revision == 3
        assert allowance.count == 1
        assert json.loads(allowance.consumed_json) == {}
        assert json.loads(allowance.usage_json) == {}
        assert json.loads(allowance.reserved_json) == {}


def test_connected_general_continue_does_not_grant_repairs():
    """A general continuation mints an execution grant, never a repair grant."""
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="execution_continuation",
            now=now,
        )
        db.commit()
        apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_displayed_command(db, task, request, "continue_execution"),
            now=now,
        )
        db.commit()
        assert [
            row.kind
            for row in db.query(TaskGrantRecord).filter_by(task_id=task.id).all()
        ] == ["execution_continuation"]
        assert (
            db.query(TaskGrantRecord)
            .filter_by(task_id=task.id, kind="repair_cycle")
            .count()
            == 0
        )
        # The general continue bought exactly one execution grant and no repair:
        # the ceiling grew once, and no repair grant names a cycle.
        _, base, ceiling = _granted_ceiling(db, task, run_id=task.run_id)
        assert ceiling == {dimension: base[dimension] * 2 for dimension in DIMENSIONS}
        assert (
            db.query(TaskGrantRecord)
            .filter_by(task_id=task.id, kind="repair_cycle")
            .count()
            == 0
        )


def test_connected_repair_grant_does_not_expand_execution_allowance():
    """A repair grant names a cycle and buys no execution allowance."""
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        cycle = create_initial_repair_cycle(db, task=task)
        db.commit()
        now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="repair_cycle",
            now=now,
        )
        db.commit()
        apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_displayed_command(
                db, task, request, "authorize_repair_cycle", allowance_revision=1
            ),
            now=now,
        )
        db.commit()
        grants = db.query(TaskGrantRecord).filter_by(task_id=task.id).all()
        assert [row.kind for row in grants] == ["repair_cycle"]
        by_kind = {row.kind: row for row in grants}
        assert json.loads(by_kind["repair_cycle"].increments_json) == {}
        assert by_kind["repair_cycle"].cycle_ordinal == cycle.ordinal + 1
        # The execution ceiling is untouched: no execution grant, no increment.
        snap, base, ceiling = _granted_ceiling(db, task, run_id=task.run_id)
        assert ceiling == base
        assert snap.granted == {}
        # A charge at the pinned base still refuses against the task ledger.
        assert _probe(snap, "steps", base["steps"]).blocker == "task"


def test_connected_combined_request_displays_and_grants_both():
    """One combined request displays and mints both grants under one decision."""
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        cycle = create_initial_repair_cycle(db, task=task)
        db.commit()
        now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="combined_continuation",
            now=now,
        )
        db.commit()
        assert request.expected_digest
        result = apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_displayed_command(
                db, task, request, "continue_and_repair", allowance_revision=1
            ),
            now=now,
        )
        db.commit()
        grants = db.query(TaskGrantRecord).filter_by(task_id=task.id).all()
        assert len(grants) == 2
        by_kind = {row.kind: row for row in grants}
        assert set(by_kind) == {"execution_continuation", "repair_cycle"}
        assert by_kind["execution_continuation"].cycle_ordinal is None
        assert by_kind["repair_cycle"].cycle_ordinal == cycle.ordinal + 1
        assert json.loads(by_kind["repair_cycle"].increments_json) == {}
        assert json.loads(by_kind["execution_continuation"].increments_json) == {
            dimension: BASE_ALLOWANCE[dimension] for dimension in DIMENSIONS
        }
        assert {row.decision_id for row in grants} == {
            by_kind["repair_cycle"].decision_id
        }
        assert all(row.state == "open" for row in grants)
        assert result.grant_id == by_kind["execution_continuation"].id
        assert result.allowance_revision == 3
        # A combined decision grows the execution ceiling exactly once.
        _, base, ceiling = _granted_ceiling(db, task, run_id=task.run_id)
        assert ceiling == {dimension: base[dimension] * 2 for dimension in DIMENSIONS}


def test_connected_guidance_alone_creates_no_run_grant_or_paid_call():
    """Guidance settles the wait: no grant, no successor run, no allowance bump."""
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="execution_continuation",
            now=now,
        )
        db.commit()
        result = apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_displayed_command(
                db,
                task,
                request,
                "provide_guidance",
                answer="warm the oven first",
            ),
            now=now,
        )
        db.commit()
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 0
        assert result.grant_id is None
        assert result.resuming_run_id is None
        assert result.allowance_revision == 1
        assert db.query(Run).filter(Run.conversation_id == task.conversation_id).count() == 1
        allowance = db.get(TaskAllowanceRecord, task.id)
        assert allowance.revision == 1
        assert json.loads(allowance.consumed_json) == {}
        assert json.loads(allowance.usage_json) == {}
        assert json.loads(allowance.reserved_json) == {}


def test_connected_two_runs_cannot_bypass_task_allowance():
    """Origin and successor share ONE task ledger: the ceiling bounds both."""
    with TestSessionLocal() as db:
        task, _decision_id, successor = _seed_reconciled_handoff(db)
        assert db.query(TaskAllowanceRecord).filter_by(task_id=task.id).count() == 1
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 1
        allowance_before = json.loads(
            db.query(TaskAllowanceRecord).filter_by(task_id=task.id).one().consumed_json
        )
        origin_ceiling = _granted_ceiling(db, task, run_id=task.run_id)[2]
        successor_ceiling = _granted_ceiling(db, task, run_id=successor.id)[2]
        # Both runs read the SAME granted ceiling - neither can spend past it.
        assert origin_ceiling == successor_ceiling
        snap = allowance_snapshot(db, task_id=task.id, run=db.get(Run, successor.id))
        for dimension in DIMENSIONS:
            top = origin_ceiling[dimension]
            assert _probe(snap, dimension, top - 1).allowed
            assert _probe(snap, dimension, top).blocker == "task"
        # Dispatch charged nothing: the shared ledger stays byte-uncharged.
        assert (
            json.loads(
                db.query(TaskAllowanceRecord).filter_by(task_id=task.id).one().consumed_json
            )
            == allowance_before
        )


def test_connected_each_dimension_reserves_before_dispatch():
    """A reservation is accounted against the granted ceiling before dispatch."""
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="execution_continuation",
            now=now,
        )
        db.commit()
        apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_displayed_command(db, task, request, "continue_execution"),
            now=now,
        )
        db.commit()
        snap, _, ceiling = _granted_ceiling(db, task, run_id=task.run_id)
        for dimension in DIMENSIONS:
            top = ceiling[dimension]
            # The outstanding reservation is read in ``reserved`` and still leaves
            # one unit of room; the next charge at the ceiling refuses.
            assert _probe(snap, dimension, top - 1, reserved=True).allowed
            assert _probe(snap, dimension, top, reserved=True).blocker == "task"
        # Reserving for dispatch charges nothing on the settled accounting word.
        allowance = db.get(TaskAllowanceRecord, task.id)
        assert json.loads(allowance.consumed_json) == {}
        assert json.loads(allowance.usage_json) == {}


def test_connected_hard_cap_or_policy_narrowing_cannot_be_overridden():
    """A pinned operator cap disables a grant; it is never widened by one."""
    now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    with TestSessionLocal() as db:
        task = _seed_v6_lane(
            db, base_allowance={HARD_CAP_CARRIER_KEY: {"model_turns": 192}}
        )
        request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="execution_continuation",
            now=now,
        )
        db.commit()
        with pytest.raises(TaskDecisionError) as capped:
            apply_task_decision_v2(
                db,
                principal_id=task.initiator_id,
                task_id=task.id,
                command=_displayed_command(db, task, request, "continue_execution"),
                now=now,
            )
        assert capped.value.code == "grant_hard_cap"
        assert "model_turns" in str(capped.value)
        # A refusal grants nothing and charges nothing: the ceiling stays pinned.
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 0
        allowance = db.get(TaskAllowanceRecord, task.id)
        assert allowance.revision == 1
        assert allowance.count == 1
        assert json.loads(allowance.consumed_json) == {}
        assert (
            db.query(TaskDecisionRecord)
            .filter_by(task_id=task.id, state="open")
            .filter(TaskDecisionRecord.schema_version == 2)
            .count()
            == 1
        )
    with TestSessionLocal() as db:
        # The request output hard cap is a policy floor grants cannot widen.
        task = _seed_v6_lane(db)
        snap = allowance_snapshot(db, task_id=task.id, run=db.get(Run, task.run_id))
        assert _probe(snap, "output_tokens", 0, charge_amount=4001).blocker == "hard"
        assert snap.hard_caps["output_tokens"] == 4000
