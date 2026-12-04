"""Task 16A: the successor handoff door consumes the recorded successor once.

A grant-bearing v6 decision (15D's surface, seeded through the maintained
v6-lane fixtures - never hand-built) already records exactly one resuming
successor: the queued v6 ``Run`` plus its ``RunJob``, its single command
outbox intent, the ``TaskRunBinding`` lineage row and ``resuming_run_id``
on the decision, all landed in one transaction. ``admit_task_successor``
consumes THAT recorded successor and creates nothing: re-admission - the
crash replay after the decision committed but before the origin
finalization ran, and the one after a checkpoint written but a cursor swap
lost before commit - returns the SAME single Run with grants, runs and
outbox intents unmoved. Admission mutates only the one idempotent
configuration pin: the lane's current pinned execution configuration - the
decision's own origin-run ``execution_configuration`` payload, flat through
the maintained contract - is copied once into the successor's NULL
``Run.execution_configuration`` when the lane records one (a lane fixture
without a configuration leaves the successor NULL, "not recorded"); the
same lane configuration re-admits as a no-op, and a lane configuration
that moved against an already-pinned successor - or a recorded policy the
maintained decode cannot read - refuses with
``policy_change_before_claim`` and dispatches nothing: the successor keeps
its recorded policy and its queued place, and the pin round-trips
through ``decode_execution_config``, the decode the worker re-runs on
claim. The refusal table below pins the handoff codes the maintained
decision family carries: missing (null and unknown-id), foreign
(principal/task/decision/recorded-actor), started, unbound and outbox-lost
each refuse with their own code.

Task 16C adds the session-resume reconciler to this module:
``reconcile_session_resume`` names only a decision whose TERMINAL origin's
recorded successor passes 16A's admission (an unsettled origin has no pair
to reconcile yet), demands the injected ``SessionOwner`` EQUAL a freshly-read
live ``(session, epoch, owner_run, owner_fence)`` authority - a stale token
from a moved lane or a forged tuple refuses and writes nothing - and only
then swaps the terminal origin's cursor for the successor's: a
``SessionCheckpointReceipt`` for the wait cursor, riding the maintained
encoding (empty ``write_digest``, payload digest in ``checkpoint_digest``,
``accepted_head_id`` naming the receipt), is persisted BEFORE the cursor
swap finalizes the origin, so a crash between checkpoint write and swap
converges to the SAME successor cursor and one receipt. The origin itself
never reopens: its terminal status and attempt/fence/usage counters stay
where they were. P6 closes the M7 gap: an OPEN schema-2 request past wall
-clock expiry gets the durable ``state='expired'`` write under authority -
the apply side's lazy 410 refusal stays byte-unchanged and writes nothing.

Task 16D lands the wait-to-END disposition on this module: a RESOLVED stop or
an expired request settles the OLD cursor to END - one deterministic
``task-wait-to-end:{task}`` checkpoint receipt under the live session owner,
no grants, no inference, the origin never reopened - so the maintained
entry admits new input for a NEW task while the old work stays closed; a
STILL-OPEN request refuses instead of auto-resolving. The resumed lane keeps
its recovery eligibility (repeat only while quiescent through the diagnosis
door; a skip stays a skip, never a verified success), an ``execution_continuation``
successor dispatches the REMAINING work of the SAME task without ever
allocating another task block, and long waits release capacity and never
charge active time (the Task 12 rule).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from src.openship.auth.models import User
from src.openship.capabilities.contracts import CapabilityRef, decode_execution_config
from src.openship.chat.models import Conversation
from src.openship.execution.models import ToolOperation
from src.openship.runs.models import Event, Outbox, Run, RunJob
from src.openship.runs.queue import Claim
from src.openship.runs.sessions.eligibility import RUNTIME_GENERATION, STATE_VERSION
from src.openship.runs.sessions.models import (
    ConversationSession,
    SessionCheckpointReceipt,
)
from src.openship.runs.sessions.ownership import SessionOwner
from src.openship.runs.sessions.runtime import successor_recovery_eligibility
from src.openship.runs.tasks.continuation import (
    admit_task_successor,
    reconcile_session_resume,
    reconcile_wait_to_end,
)
from src.openship.runs.tasks.contracts import TaskCallBinding, TaskProgress
from src.openship.runs.tasks.inference import _plan_of
from src.openship.runs.tasks.models import (
    TaskDecisionCommandRecord,
    TaskDecisionRecord,
    TaskGrantRecord,
    TaskRecord,
    TaskRepairCycle,
    TaskRunBinding,
    TaskStepAttempt,
)
from src.openship.runs.tasks.state import (
    TERMINAL_RUN_STATUSES,
    TaskStateError,
    record_attempt_result,
    record_task_call,
    save_plan,
)
from src.openship.runs.tasks.task_context import (
    TaskExecutionContext,
    current_task_context,
)
from src.openship.runs.tasks.v6_decisions import (
    TaskDecisionError,
    _request_view,
    apply_task_decision_v2,
    consume_repair_cycle_grant,
    prepare_continuation_request,
)
from src.openship.runs.tasks.v6_state import create_initial_repair_cycle
from src.openship.workspace.models import Project
from tests.conftest import TestSessionLocal
from tests.test_conversation_graph import (
    _UNIT_LANE_CONTEXT_BYTES,
    FakeClients,
    _durable_runtime_factory,
)
from tests.test_conversation_graph import _input as _graph_input
from tests.test_task_decisions_v6 import _displayed_command, _seed_v6_lane

LANE_NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


def _seed_recorded_successor(db) -> tuple[TaskRecord, UUID]:
    """The honest 15D seed: maintained fixtures, maintained doors, committed.

    ``apply_task_decision_v2`` lands the grant, the queued successor with its
    job and its single command intent, the lineage binding and the recorded
    ``resuming_run_id`` in one transaction; the seed hand-builds nothing.
    """
    task = _seed_v6_lane(db)
    request = prepare_continuation_request(
        db,
        task_id=task.id,
        originating_run_id=task.run_id,
        kind="execution_continuation",
        now=LANE_NOW,
    )
    db.commit()
    apply_task_decision_v2(
        db,
        principal_id=task.initiator_id,
        task_id=task.id,
        command=_displayed_command(db, task, request, "continue_execution"),
        now=LANE_NOW,
    )
    decision_id = (
        db.query(TaskDecisionRecord)
        .filter_by(task_id=task.id)
        .filter(TaskDecisionRecord.schema_version == 2)
        .one()
        .id
    )
    db.commit()
    return task, decision_id


def test_duplicate_commands_and_crash_create_one_successor():
    """Both crash orders converge to the SAME single successor, admitted once."""
    with TestSessionLocal() as db:
        task, decision_id = _seed_recorded_successor(db)
        admitted = admit_task_successor(
            db,
            decision_id=decision_id,
            task_id=task.id,
            principal_id=task.initiator_id,
        )
        # Crash order B: the handoff died after its checkpoint write and
        # before the cursor swap - the transaction never committed, so the
        # replay rolls back and re-admits through the durable ledger.
        db.rollback()
        recovered = admit_task_successor(
            db,
            decision_id=decision_id,
            task_id=task.id,
            principal_id=task.initiator_id,
        )
        assert recovered.id == admitted.id
        # Crash order A: the handoff committed but the origin finalization
        # never ran - the successor stays queued and the next admission
        # revalidates the recorded one instead of minting a second.
        db.commit()
        replayed = admit_task_successor(
            db,
            decision_id=decision_id,
            task_id=task.id,
            principal_id=task.initiator_id,
        )
        assert replayed.id == admitted.id
        db.commit()
        # Exactly ONE extending run, grant and command intent survived both
        # replays: the re-admissions moved nothing on the ledger.
        assert (
            db.query(Run).filter(Run.conversation_id == task.conversation_id).count()
            == 1
        )
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 1
        assert (
            db.query(Outbox)
            .filter(
                Outbox.run_id == admitted.id,
                Outbox.destination == "command",
            )
            .count()
            == 1
        )
        successor = db.get(Run, admitted.id)
        assert successor.status == "queued"
        # The pin round-trips through the MAINTAINED decode - the same
        # decode the worker re-runs on claim - and names exactly the lane's
        # current pinned execution configuration, flat and contract-shaped.
        assert (
            decode_execution_config(successor.execution_configuration).model_dump()
            == decode_execution_config(
                db.get(Run, task.run_id).execution_configuration
            ).model_dump()
        )


def _attach_distinct_successor(db, task: TaskRecord, decision_id: UUID) -> Run:
    """Attach a distinct queued successor Run row for pin-drift legs."""
    origin = db.get(Run, task.run_id)
    origin.status = "completed"
    db.flush()
    successor = Run(
        conversation_id=task.conversation_id,
        project_id=task.project_id,
        session_id=origin.session_id,
        status="queued",
        kind="chat",
        graph_version=6,
    )
    db.add(successor)
    db.flush()
    db.add(TaskRunBinding(task_id=task.id, run_id=successor.id))
    db.query(Outbox).filter(
        Outbox.run_id == origin.id,
        Outbox.destination == "command",
    ).update({"run_id": successor.id})
    db.get(TaskDecisionRecord, decision_id).resuming_run_id = successor.id
    db.commit()
    return successor


def test_policy_change_before_claim_dispatches_nothing():
    """A lane configuration that moved against the pin refuses before any claim."""
    with TestSessionLocal() as db:
        task, decision_id = _seed_recorded_successor(db)
        _attach_distinct_successor(db, task, decision_id)
        admitted = admit_task_successor(
            db,
            decision_id=decision_id,
            task_id=task.id,
            principal_id=task.initiator_id,
        )
        db.commit()
        assert db.get(Run, admitted.id).execution_configuration is not None
        pinned = decode_execution_config(
            db.get(Run, task.run_id).execution_configuration
        ).model_dump()
        # The lane fixture's configuration moved before the claim: a narrower
        # output ceiling is a different policy for the successor's next work.
        origin = db.get(Run, task.run_id)
        moved = json.loads(origin.execution_configuration)
        moved["episode_limits"]["max_output_tokens"] = 24_000
        origin.execution_configuration = json.dumps(moved)
        db.commit()
        with pytest.raises(TaskDecisionError) as refused:
            admit_task_successor(
                db,
                decision_id=decision_id,
                task_id=task.id,
                principal_id=task.initiator_id,
            )
        assert refused.value.code == "policy_change_before_claim"
        # The refusal dispatched nothing: no second run, no second intent,
        # and the successor keeps its place and its recorded policy.
        assert (
            db.query(Run).filter(Run.conversation_id == task.conversation_id).count()
            == 2
        )
        assert (
            db.query(Outbox)
            .filter(
                Outbox.conversation_id == task.conversation_id,
                Outbox.destination == "command",
            )
            .count()
            == 1
        )
        successor = db.get(Run, admitted.id)
        assert successor.status == "queued"
        assert (
            decode_execution_config(successor.execution_configuration).model_dump()
            == pinned
        )


def test_admission_pins_the_lane_model_configuration():
    """D10: a successor recorded without a model policy inherits the lane's
    pinned one, so the next claim never reads NULL, and a model configuration
    that moved against the already-pinned successor refuses with the same
    pinned policy code and dispatches nothing."""
    with TestSessionLocal() as db:
        task, decision_id = _seed_recorded_successor(db)
        _attach_distinct_successor(db, task, decision_id)
        origin = db.get(Run, task.run_id)
        pinned = json.dumps({"model": "gemini-3", "temperature": 0.2})
        origin.model_configuration = pinned
        db.commit()
        admitted = admit_task_successor(
            db,
            decision_id=decision_id,
            task_id=task.id,
            principal_id=task.initiator_id,
        )
        db.commit()
        assert db.get(Run, admitted.id).model_configuration == pinned
        # Re-admission is a no-op on the pin: the successor keeps the policy it
        # was recorded under.
        admit_task_successor(
            db,
            decision_id=decision_id,
            task_id=task.id,
            principal_id=task.initiator_id,
        )
        db.commit()
        assert db.get(Run, admitted.id).model_configuration == pinned
        # The lane's model configuration moved before the next claim.
        moved = json.loads(pinned)
        moved["model"] = "gemini-3.5-flash"
        origin.model_configuration = json.dumps(moved)
        db.commit()
        with pytest.raises(TaskDecisionError) as refused:
            admit_task_successor(
                db,
                decision_id=decision_id,
                task_id=task.id,
                principal_id=task.initiator_id,
            )
        assert refused.value.code == "policy_change_before_claim"
        # The refusal dispatched nothing: no second run, and the successor keeps
        # its recorded policy and its queued place.
        assert db.get(Run, admitted.id).model_configuration == pinned
        assert db.get(Run, admitted.id).status == "queued"
        assert db.query(Run).filter(Run.conversation_id == task.conversation_id).count() == 2


def test_admission_refuses_a_lane_the_runtime_cannot_claim():
    """D10: a settled session, a foreign agent runtime or a stale state
    version holds no claim authority - each refuses with the decision
    family's codes and writes nothing."""
    with TestSessionLocal() as db:
        task, decision_id = _seed_recorded_successor(db)
        session = db.get(ConversationSession, db.get(Run, task.run_id).session_id)
        conversation = db.get(Conversation, task.conversation_id)
        for settled in ("blocked", "archived"):
            session.status = settled
            db.commit()
            with pytest.raises(TaskDecisionError) as refused:
                admit_task_successor(
                    db,
                    decision_id=decision_id,
                    task_id=task.id,
                    principal_id=task.initiator_id,
                )
            assert refused.value.code == "scope_mismatch"
            assert f"the session reads {settled}" in str(refused.value)
        session.status = "active"
        conversation.agent_runtime = "v5-legacy-1"
        db.commit()
        with pytest.raises(TaskDecisionError) as refused:
            admit_task_successor(
                db,
                decision_id=decision_id,
                task_id=task.id,
                principal_id=task.initiator_id,
            )
        assert refused.value.code == "scope_mismatch"
        conversation.agent_runtime = RUNTIME_GENERATION
        session.state_version = STATE_VERSION - 1
        db.commit()
        with pytest.raises(TaskDecisionError) as refused:
            admit_task_successor(
                db,
                decision_id=decision_id,
                task_id=task.id,
                principal_id=task.initiator_id,
            )
        assert refused.value.code == "scope_mismatch"
        assert f"state version {STATE_VERSION - 1}" in str(refused.value)
        session.state_version = STATE_VERSION
        db.commit()
        # Authority restored: the same claim lands on the same queued successor.
        admitted = admit_task_successor(
            db,
            decision_id=decision_id,
            task_id=task.id,
            principal_id=task.initiator_id,
        )
        db.commit()
        assert admitted.status == "queued"
        assert db.get(ConversationSession, session.id).status == "active"
        assert db.get(Conversation, task.conversation_id).agent_runtime == RUNTIME_GENERATION


def test_admission_refuses_an_archived_lane():
    """D10: an archived conversation or project reaches nothing - the pinned
    archive codes refuse and the successor keeps its place until the lane
    is live again."""
    with TestSessionLocal() as db:
        task, decision_id = _seed_recorded_successor(db)
        conversation = db.get(Conversation, task.conversation_id)
        project = db.get(Project, task.project_id)
        conversation.archived_at = LANE_NOW
        db.commit()
        with pytest.raises(TaskDecisionError) as refused:
            admit_task_successor(
                db,
                decision_id=decision_id,
                task_id=task.id,
                principal_id=task.initiator_id,
            )
        assert refused.value.code == "conversation_archived"
        conversation.archived_at = None
        project.archived_at = LANE_NOW
        db.commit()
        with pytest.raises(TaskDecisionError) as refused:
            admit_task_successor(
                db,
                decision_id=decision_id,
                task_id=task.id,
                principal_id=task.initiator_id,
            )
        assert refused.value.code == "project_archived"
        project.archived_at = None
        db.commit()
        admitted = admit_task_successor(
            db,
            decision_id=decision_id,
            task_id=task.id,
            principal_id=task.initiator_id,
        )
        db.commit()
        assert admitted.status == "queued"
        assert db.get(Conversation, task.conversation_id).archived_at is None
        assert db.get(Project, task.project_id).archived_at is None



def test_admission_refuses_an_unknown_decision_record():
    """A decision id the ledger never recorded names no successor at all."""
    with TestSessionLocal() as db:
        task, _decision_id = _seed_recorded_successor(db)
        with pytest.raises(TaskDecisionError) as refused:
            admit_task_successor(
                db,
                decision_id=uuid.uuid4(),
                task_id=task.id,
                principal_id=task.initiator_id,
            )
        assert refused.value.code == "successor_missing"


def test_admission_refuses_a_principal_the_decision_did_not_record():
    """The decision recorded a different principal than the claim names.

    Honest seed: a real second user row through the maintained model and the
    committed decision row re-recorded with that actor - a decision consumed
    under one principal admitted under the task's own initiator must still
    refuse with the ``scope_mismatch`` vocabulary, exercising the recorded-
    actor leg of the admission principal check.
    """
    with TestSessionLocal() as db:
        task, decision_id = _seed_recorded_successor(db)
        other = User(
            username=f"handoff-actor-{uuid.uuid4().hex[:12]}",
            email=f"handoff-actor-{uuid.uuid4().hex[:12]}@example.test",
            password_hash="hash",
        )
        db.add(other)
        db.flush()
        (
            db.query(TaskDecisionRecord)
            .filter_by(task_id=task.id)
            .filter(TaskDecisionRecord.schema_version == 2)
            .one()
        ).actor_id = other.id
        db.commit()
        with pytest.raises(TaskDecisionError) as refused:
            admit_task_successor(
                db,
                decision_id=decision_id,
                task_id=task.id,
                principal_id=task.initiator_id,
            )
        assert refused.value.code == "scope_mismatch"


def test_admission_refuses_an_unreadable_pinned_configuration():
    """A recorded policy the maintained decode cannot read blocks the claim.

    Review Focus 5's shape: the successor carries a payload that is neither
    a supported execution configuration (no schema version at all) - the
    worker's claim decode would fail exactly here - so admission refuses
    with the pinned ``policy_change_before_claim`` code, dispatches nothing
    and keeps the successor queued.
    """
    with TestSessionLocal() as db:
        task, decision_id = _seed_recorded_successor(db)
        admitted = admit_task_successor(
            db,
            decision_id=decision_id,
            task_id=task.id,
            principal_id=task.initiator_id,
        )
        db.commit()
        successor = db.get(Run, admitted.id)
        successor.execution_configuration = json.dumps(
            {"policy": "carried-forward-superseded"}
        )
        db.commit()
        with pytest.raises(TaskDecisionError) as refused:
            admit_task_successor(
                db,
                decision_id=decision_id,
                task_id=task.id,
                principal_id=task.initiator_id,
            )
        assert refused.value.code == "policy_change_before_claim"
        assert (
            db.query(Run).filter(Run.conversation_id == task.conversation_id).count()
            == 1
        )
        assert (
            db.query(Outbox)
            .filter(
                Outbox.conversation_id == task.conversation_id,
                Outbox.destination == "command",
            )
            .count()
            == 1
        )
        assert db.get(Run, admitted.id).status == "queued"


def test_admission_refuses_an_unreadable_lane_configuration():
    """MIN-3 carried seam (the ORIGIN twin of the leg above): an unreadable
    origin ``execution_configuration`` maps to the coded fail-closed
    ``policy_change_before_claim`` - mirroring the successor read's
    ``(ValueError, TypeError)`` mapping, no seventh code - and dispatches
    nothing: the successor keeps its NULL pin, the corrupt lane word stays
    exactly as seeded, and ZERO event rows mint. Unreadable here is
    unreadable for the worker's claim decode - nobody can support that
    policy - so the maintained decode failure carries the pinned code."""
    with TestSessionLocal() as db:
        task, decision_id = _seed_recorded_successor(db)
        successor = db.get(
            Run,
            db.get(TaskDecisionRecord, decision_id).resuming_run_id,
        )
        for unreadable in ("{ not json", '["not-an-object"]'):
            origin = db.get(Run, task.run_id)
            origin.execution_configuration = unreadable
            db.commit()
            with pytest.raises(TaskDecisionError) as refused:
                admit_task_successor(
                    db,
                    decision_id=decision_id,
                    task_id=task.id,
                    principal_id=task.initiator_id,
                )
            assert refused.value.code == "policy_change_before_claim"
            db.commit()
            # ZERO writes: the corrupt lane word stays byte-untouched, and the
            # emission minted nothing.
            assert successor.execution_configuration == unreadable
            assert db.get(Run, task.run_id).execution_configuration == unreadable
            assert (
                db.query(Event)
                .filter(
                    Event.conversation_id == task.conversation_id,
                    Event.type == "task.continuation_requested",
                )
                .count()
                == 0
            )
            assert (
                db.query(Outbox)
                .filter(
                    Outbox.run_id == successor.id,
                    Outbox.destination == "command",
                )
                .count()
                == 1
            )


def test_readmission_skips_the_landed_emission_branch():
    """17A-4 hardening leg (source untouched, branch correct): the admit
    emitter's ``landed > 0`` SKIP branch at the emission block gets an
    explicit leg - with the lane's own ``task.continuation_requested`` row
    already committed under the successor run, a post-persist re-admission
    revalidates, returns the SAME recorded Run, and takes the skip: the
    event count stays one and the idempotent pin stays byte-equal."""
    with TestSessionLocal() as db:
        task, decision_id = _seed_recorded_successor(db)
        admitted = admit_task_successor(
            db,
            decision_id=decision_id,
            task_id=task.id,
            principal_id=task.initiator_id,
        )
        db.commit()
        landed = (
            db.query(Event)
            .filter(
                Event.conversation_id == task.conversation_id,
                Event.type == "task.continuation_requested",
                Event.run_id == admitted.id,
            )
            .count()
        )
        assert landed == 1
        pinned = db.get(Run, admitted.id).execution_configuration
        replayed = admit_task_successor(
            db,
            decision_id=decision_id,
            task_id=task.id,
            principal_id=task.initiator_id,
        )
        db.commit()
        assert replayed.id == admitted.id
        assert (
            db.query(Event)
            .filter(
                Event.conversation_id == task.conversation_id,
                Event.type == "task.continuation_requested",
                Event.run_id == admitted.id,
            )
            .count()
            == 1
        )
        assert db.get(Run, admitted.id).execution_configuration == pinned


def _refusal_missing_successor(db) -> tuple[UUID, UUID, UUID]:
    """The decision records no resuming run."""
    task, decision_id = _seed_recorded_successor(db)
    (
        db.query(TaskDecisionRecord)
        .filter_by(task_id=task.id)
        .filter(TaskDecisionRecord.schema_version == 2)
        .one()
    ).resuming_run_id = None
    db.commit()
    return task.id, decision_id, task.initiator_id


def _refusal_foreign_principal(db) -> tuple[UUID, UUID, UUID]:
    """A principal other than the decision's recorded one claims the lane."""
    task, decision_id = _seed_recorded_successor(db)
    return task.id, decision_id, uuid.uuid4()


def _refusal_foreign_task(db) -> tuple[UUID, UUID, UUID]:
    """The surface is bound to a task the recorded decision does not belong to."""
    task, decision_id = _seed_recorded_successor(db)
    return uuid.uuid4(), decision_id, task.initiator_id


def _refusal_foreign_decision(db) -> tuple[UUID, UUID, UUID]:
    """A real decision from another lane is claimed under this task."""
    task, _decision_id = _seed_recorded_successor(db)
    _other, other_decision_id = _seed_recorded_successor(db)
    return task.id, other_decision_id, task.initiator_id


def _refusal_started_successor(db) -> tuple[UUID, UUID, UUID]:
    """The recorded successor already left the queue."""
    task, decision_id = _seed_recorded_successor(db)
    resuming_run_id = (
        db.query(TaskDecisionRecord)
        .filter_by(task_id=task.id)
        .filter(TaskDecisionRecord.schema_version == 2)
        .one()
        .resuming_run_id
    )
    db.get(Run, resuming_run_id).status = "running"
    db.commit()
    return task.id, decision_id, task.initiator_id


def _refusal_unbound_successor(db) -> tuple[UUID, UUID, UUID]:
    """The lineage binding row names another task, not this lane's task."""
    task, decision_id = _seed_recorded_successor(db)
    other_task = _seed_v6_lane(db)
    resuming_run_id = db.get(TaskDecisionRecord, decision_id).resuming_run_id
    db.add(TaskRunBinding(task_id=other_task.id, run_id=resuming_run_id))
    db.commit()
    return task.id, decision_id, task.initiator_id


def _refusal_outbox_lost_intent(db) -> tuple[UUID, UUID, UUID]:
    """The successor's command intent was consumed away by the transport."""
    task, decision_id = _seed_recorded_successor(db)
    resuming_run_id = (
        db.query(TaskDecisionRecord)
        .filter_by(task_id=task.id)
        .filter(TaskDecisionRecord.schema_version == 2)
        .one()
        .resuming_run_id
    )
    db.query(Outbox).filter(
        Outbox.destination == "command", Outbox.run_id == resuming_run_id
    ).delete()
    db.commit()
    return task.id, decision_id, task.initiator_id


def test_admission_refusals_carry_the_pinned_codes():
    """The refusal table: each broken successor shape refuses with its code."""
    legs = [
        ("successor_missing", _refusal_missing_successor),
        ("scope_mismatch", _refusal_foreign_principal),
        ("scope_mismatch", _refusal_foreign_task),
        ("scope_mismatch", _refusal_foreign_decision),
        ("successor_started", _refusal_started_successor),
        ("successor_unbound", _refusal_unbound_successor),
        ("successor_outbox_lost", _refusal_outbox_lost_intent),
    ]
    for expected_code, seed_the_leg in legs:
        with TestSessionLocal() as db:
            task_id, decision_id, principal_id = seed_the_leg(db)
            with pytest.raises(TaskDecisionError) as refused:
                admit_task_successor(
                    db,
                    decision_id=decision_id,
                    task_id=task_id,
                    principal_id=principal_id,
                )
            assert refused.value.code == expected_code


# --- Task 16B: the grant-aware dispatch door (state.py's cycle legs) -------

GRANT_UNMATCHED_PROSE = (
    "no unconsumed repair-cycle grant names that cycle for this task"
)


def _granted_cycle_two_lane(
    db,
) -> tuple[
    TaskRecord,
    TaskGrantRecord,
    TaskRepairCycle,
    Claim,
    TaskExecutionContext,
    ToolOperation,
]:
    """The honest 15C seed: the next cycle is AUTHORIZED through the ledger
    door - ``prepare_continuation_request`` plus ``apply_task_decision_v2``
    with ``authorize_repair_cycle`` mint one open ``repair_cycle`` grant for
    the ordinal after the task's initial cycle, hand-building no ledger row.
    16A's admission then pins that recorded successor's configuration, the
    successor is the run the lane claims, and its resume state - the session
    owner naming it at its fence, 16C's reconciler's job - is set up here so
    the door has a live claim to validate. The cycle row the grant names is
    the durable shape the ledger already carries: the dispatch door mints
    neither cycles nor grants. One saved plan step and one committed
    operation give the door the attempt shape it admits.
    """
    task = _seed_v6_lane(db)
    request = prepare_continuation_request(
        db,
        task_id=task.id,
        originating_run_id=task.run_id,
        kind="repair_cycle",
        now=LANE_NOW,
    )
    db.commit()
    apply_task_decision_v2(
        db,
        principal_id=task.initiator_id,
        task_id=task.id,
        command=_displayed_command(
            db,
            task,
            request,
            "authorize_repair_cycle",
            allowance_revision=1,
        ),
        now=LANE_NOW,
    )
    db.commit()
    grant = (
        db.query(TaskGrantRecord).filter_by(task_id=task.id, kind="repair_cycle").one()
    )
    assert grant.state == "open"
    decision_id = (
        db.query(TaskDecisionRecord)
        .filter_by(task_id=task.id)
        .filter(TaskDecisionRecord.schema_version == 2)
        .one()
        .id
    )
    successor = admit_task_successor(
        db,
        decision_id=decision_id,
        task_id=task.id,
        principal_id=task.initiator_id,
    )
    db.commit()
    session = db.get(ConversationSession, successor.session_id)
    session.owner_run_id = successor.id
    session.owner_fence = successor.fence
    db.query(RunJob).filter_by(run_id=successor.id).one().owner_id = "handoff-worker"
    db.commit()
    claim = Claim(
        run_id=successor.id,
        fence=successor.fence,
        lease_until=LANE_NOW + timedelta(minutes=5),
        worker_id="handoff-worker",
        user_id=task.initiator_id,
    )
    _plan_saved_for(db, task, claim)
    cycle_one = db.query(TaskRepairCycle).filter_by(task_id=task.id, ordinal=1).one()
    assert grant.cycle_ordinal == cycle_one.ordinal + 1
    cycle_two = TaskRepairCycle(
        task_id=task.id,
        ordinal=grant.cycle_ordinal,
        total_attempts=cycle_one.total_attempts,
        grant_id=grant.id,
        status="active",
    )
    db.add(cycle_two)
    db.commit()
    context = current_task_context(db, run_id=successor.id)
    operation = _operation(db, successor, task.initiator_id, "first")
    db.commit()
    return task, grant, cycle_two, claim, context, operation


def _claim_lane(db, task: TaskRecord) -> Claim:
    """The seed's origin run put under a live worker claim: it already owns
    the session at fence 1, so it only has to leave its completed place and
    carry a job this claim owns. The refusal legs never reach the plan or an
    operation: the cycle legs of the dispatch door refuse before them.
    """
    run = db.get(Run, task.run_id)
    run.status = "running"
    run.fence = 1
    lease_until = LANE_NOW + timedelta(minutes=5)
    db.add(
        RunJob(
            run_id=task.run_id,
            fence=1,
            owner_id="handoff-worker",
            lease_until=lease_until,
        )
    )
    db.commit()
    return Claim(
        run_id=run.id,
        fence=1,
        lease_until=lease_until,
        worker_id="handoff-worker",
        user_id=task.initiator_id,
    )


def _plan_saved_for(db, task: TaskRecord, claim: Claim) -> None:
    """One validated single-step plan saved through the maintained door."""
    execution = decode_execution_config(
        db.get(Run, claim.run_id).execution_configuration
    )
    capability = CapabilityRef(
        id="python_execute",
        version="1.0.0",
        manifest_digest="b" * 64,
    )
    execution = execution.model_copy(update={"allowed_capabilities": (capability,)})
    db.get(Run, claim.run_id).execution_configuration = execution.model_dump_json()
    db.commit()
    plan = _plan_of(
        {
            "plan": {
                "intent": "Inspect the supplied data.",
                "steps": [
                    {
                        "id": "inspect",
                        "intent": "Inspect the supplied data.",
                        "depends_on": [],
                        "capability": "python_execute",
                        "profile_id": None,
                        "expected_outputs": [],
                        "completion_checks": ["the result is correct"],
                    }
                ],
            }
        },
        execution,
        TaskProgress(current_revision=task.current_revision),
    )
    save_plan(
        db,
        claim,
        plan,
        expected_revision=task.current_revision,
        context=current_task_context(db, run_id=claim.run_id),
    )
    # The saved revision must be durable before any later door re-reads the
    # ledger: ``current_task_context`` re-resolves the task with a fresh read,
    # so an uncommitted bump leaves it on the pre-save plan identity (the
    # recording doors pin context.plan_revision to the task's current one).
    db.commit()


def _operation(
    db,
    run: Run,
    principal_id: UUID,
    call: str,
) -> ToolOperation:
    """One committed operation for the lane's run, the source of an attempt."""
    operation = ToolOperation(
        run_id=run.id,
        project_id=run.project_id,
        conversation_id=run.conversation_id,
        principal_id=principal_id,
        logical_call_id="handoff-cycle:" + call,
        capability_id="python_execute",
        capability_version="1.0.0",
        manifest_digest="b" * 64,
        arguments_json="{}",
        arguments_digest="a" * 64,
        request_digest="c" * 64,
        input_artifact_refs="[]",
        configuration_revision="1",
        execution_bundle_digest="d" * 64,
        status="succeeded",
        result_json='{"ok":true}',
        result_digest="e" * 64,
        output_artifact_ids="[]",
    )
    db.add(operation)
    db.flush()
    return operation


def test_grant_admits_cycle_two_once_and_consumes():
    """The door admits a granted cycle two and spends its grant exactly once."""
    with TestSessionLocal() as db:
        task, grant, cycle_two, claim, context, operation = _granted_cycle_two_lane(db)
        first_attempt = (cycle_two.ordinal - 1) * cycle_two.total_attempts + 1
        # The cycle's FIRST attempt opens it: the door admits the attempt and
        # the maintained ledger authority spends the grant in the same
        # transaction, so the attempt row lands on the granted cycle.
        record_attempt_result(
            db,
            claim,
            step_id="inspect",
            attempt=first_attempt,
            operation_id=operation.id,
            context=context,
        )
        db.commit()
        recorded = db.query(TaskStepAttempt).filter_by(operation_id=operation.id).one()
        assert recorded.cycle_ordinal == cycle_two.ordinal
        assert recorded.cycle_id == cycle_two.id
        assert grant.state == "consumed"
        assert grant.consumed_at is not None
        # A LATER attempt of that same active cycle stays admitted WITHOUT
        # re-consuming the grant: the active-cycle authority row governs it.
        second = _operation(
            db,
            db.get(Run, claim.run_id),
            task.initiator_id,
            "second",
        )
        db.commit()
        record_attempt_result(
            db,
            claim,
            step_id="inspect",
            attempt=first_attempt + 1,
            operation_id=second.id,
            context=context,
        )
        db.commit()
        assert (
            db.query(TaskStepAttempt)
            .filter_by(operation_id=second.id)
            .one()
            .cycle_ordinal
            == cycle_two.ordinal
        )
        assert grant.consumed_at is not None
        # The grant never opens a second cycle: the ledger authority refuses a
        # second claim of the consumed grant for another attempt of that cycle.
        with pytest.raises(TaskDecisionError) as spent:
            consume_repair_cycle_grant(
                db,
                task_id=task.id,
                cycle_ordinal=cycle_two.ordinal,
                grant_id=grant.id,
                attempt_ordinal=first_attempt + 1,
                now=LANE_NOW,
            )
        assert spent.value.code == "cycle_grant_unavailable"
        assert grant.state == "consumed"


def test_second_task_cannot_share_a_spent_repair_grant():
    """Another task's cycle two naming that grant names no grant of ITS own."""
    with TestSessionLocal() as db:
        _task, grant, cycle_two, claim, context, first_operation = (
            _granted_cycle_two_lane(db)
        )
        record_attempt_result(
            db,
            claim,
            step_id="inspect",
            attempt=(cycle_two.ordinal - 1) * cycle_two.total_attempts + 1,
            operation_id=first_operation.id,
            context=context,
        )
        db.commit()
        assert grant.state == "consumed"
        other = _seed_v6_lane(db)
        other_cycle_one = create_initial_repair_cycle(db, task=other)
        db.commit()
        foreign = TaskRepairCycle(
            task_id=other.id,
            ordinal=grant.cycle_ordinal,
            total_attempts=other_cycle_one.total_attempts,
            grant_id=grant.id,
            status="active",
        )
        db.add(foreign)
        db.commit()
        other_claim = _claim_lane(db, other)
        with pytest.raises(TaskStateError) as refused:
            record_attempt_result(
                db,
                other_claim,
                step_id="inspect",
                attempt=(grant.cycle_ordinal - 1) * foreign.total_attempts + 1,
                operation_id=uuid.uuid4(),
                context=current_task_context(db, run_id=other.run_id),
            )
        assert refused.value.code == "cycle_grant_unavailable"
        assert GRANT_UNMATCHED_PROSE in str(refused.value)
        assert grant.state == "consumed"


def test_door_refuses_a_fabricated_initial_cycle_grant():
    """The initial cycle's fabricated reference still refuses FIRST, at the door."""
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        cycle = create_initial_repair_cycle(db, task=task)
        db.commit()
        cycle.grant_id = uuid.uuid4()
        db.commit()
        claim = _claim_lane(db, task)
        with pytest.raises(TaskStateError) as refused:
            record_attempt_result(
                db,
                claim,
                step_id="inspect",
                attempt=1,
                operation_id=uuid.uuid4(),
                context=current_task_context(db, run_id=task.run_id),
            )
        assert refused.value.code == "cycle_grant_invalid"


def test_door_refuses_an_unmatched_cycle_two_with_truthful_prose():
    """A cycle two no grant of the task names refuses with the truthful prose.

    The door's legacy "not implemented" prose moved to the grant-family reason
    (D2b Option A); the refusal CODE stays pinned.
    """
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        cycle = create_initial_repair_cycle(db, task=task)
        db.commit()
        cycle.grant_id = uuid.uuid4()
        cycle.ordinal = 2
        db.commit()
        claim = _claim_lane(db, task)
        with pytest.raises(TaskStateError) as refused:
            record_attempt_result(
                db,
                claim,
                step_id="inspect",
                attempt=4,
                operation_id=uuid.uuid4(),
                context=current_task_context(db, run_id=task.run_id),
            )
        assert refused.value.code == "cycle_grant_unavailable"
        assert GRANT_UNMATCHED_PROSE in str(refused.value)


def _opened_cycle_two_lane(
    db,
) -> tuple[
    TaskRecord,
    TaskGrantRecord,
    TaskRepairCycle,
    Claim,
    TaskExecutionContext,
    ToolOperation,
]:
    """The OPENING of cycle two, reached the way task_graph reaches it.

    The ledger decision AUTHORIZES the next cycle through 15C's doors first
    (grant OPEN, hand-building nothing), 16A admits the recorded successor,
    and the successor carries the resume state the door validates: session
    owner naming it at its fence, its job claimed by the worker. One plan
    revision is saved through the maintained recorder door and the cycle-
    one band of the step is put through the SAME door - so when the opening
    arrives the step already carries ``(ordinal - 1) * total_attempts``
    committed attempts, the arithmetic task_graph.py's attempt ordinals run
    on (:1527-1529), and record_task_call accepts the opening ordinal. The
    grant stays OPEN: the door spends it, not the seed. The cycle-two row is
    the durable shape materialized here because no maintained writer mints
    one yet - the door mints neither cycles nor grants.
    """
    task = _seed_v6_lane(db)
    request = prepare_continuation_request(
        db,
        task_id=task.id,
        originating_run_id=task.run_id,
        kind="repair_cycle",
        now=LANE_NOW,
    )
    db.commit()
    apply_task_decision_v2(
        db,
        principal_id=task.initiator_id,
        task_id=task.id,
        command=_displayed_command(
            db,
            task,
            request,
            "authorize_repair_cycle",
            allowance_revision=1,
        ),
        now=LANE_NOW,
    )
    db.commit()
    grant = (
        db.query(TaskGrantRecord).filter_by(task_id=task.id, kind="repair_cycle").one()
    )
    assert grant.state == "open"
    decision_id = (
        db.query(TaskDecisionRecord)
        .filter_by(task_id=task.id)
        .filter(TaskDecisionRecord.schema_version == 2)
        .one()
        .id
    )
    successor = admit_task_successor(
        db,
        decision_id=decision_id,
        task_id=task.id,
        principal_id=task.initiator_id,
    )
    db.commit()
    session = db.get(ConversationSession, successor.session_id)
    session.owner_run_id = successor.id
    session.owner_fence = successor.fence
    db.query(RunJob).filter_by(run_id=successor.id).one().owner_id = "handoff-worker"
    db.commit()
    claim = Claim(
        run_id=successor.id,
        fence=successor.fence,
        lease_until=LANE_NOW + timedelta(minutes=5),
        worker_id="handoff-worker",
        user_id=task.initiator_id,
    )
    _plan_saved_for(db, task, claim)
    cycle_one = db.query(TaskRepairCycle).filter_by(task_id=task.id, ordinal=1).one()
    assert grant.cycle_ordinal == cycle_one.ordinal + 1
    origin_row = db.get(Run, successor.id)
    cycle_one_context = current_task_context(db, run_id=successor.id)
    for ordinal in (1, 2, 3):
        spent = _operation(db, origin_row, task.initiator_id, f"cycle-one:{ordinal}")
        db.commit()
        record_attempt_result(
            db,
            claim,
            step_id="inspect",
            attempt=ordinal,
            operation_id=spent.id,
            context=cycle_one_context,
        )
        db.commit()
    cycle_two = TaskRepairCycle(
        task_id=task.id,
        ordinal=grant.cycle_ordinal,
        total_attempts=cycle_one.total_attempts,
        grant_id=grant.id,
        status="active",
    )
    db.add(cycle_two)
    db.commit()
    context = current_task_context(db, run_id=successor.id)
    operation = _operation(db, origin_row, task.initiator_id, "cycle-two:opening")
    db.commit()
    return task, grant, cycle_two, claim, context, operation


def test_granted_cycle_opening_admits_through_both_recorder_legs():
    """The opening ordinal enters the cycle leg through BOTH recorder doors.

    task_graph.py records the opening attempt twice: record_task_call binds
    the logical call BEFORE dispatch, then record_attempt_result settles the
    committed operation AFTER dispatch - both at the SAME opening ordinal
    (the attempt arithmetic at :1527-1529). The call-binding leg is the
    FIRST true admission and spends the open grant through the ledger
    authority; the result leg re-enters the door and finds the consumed
    witness for this task and cycle, so it is admitted WITHOUT a second
    consume - the grant's consumed_at never moves and one attempt row
    lands on the granted cycle.
    """
    with TestSessionLocal() as db:
        task, grant, cycle_two, claim, context, operation = _opened_cycle_two_lane(db)
        first_attempt = (cycle_two.ordinal - 1) * cycle_two.total_attempts + 1
        record_task_call(
            db,
            claim,
            binding=TaskCallBinding(
                schema_version=1,
                run_id=claim.run_id,
                plan_revision=task.current_revision,
                step_id="inspect",
                attempt=first_attempt,
                logical_call_id="model:1:call:0",
            ),
            context=context,
        )
        db.commit()
        assert grant.state == "consumed"
        consumed_at = grant.consumed_at
        record_attempt_result(
            db,
            claim,
            step_id="inspect",
            attempt=first_attempt,
            operation_id=operation.id,
            context=context,
        )
        db.commit()
        recorded = db.query(TaskStepAttempt).filter_by(operation_id=operation.id).one()
        assert recorded.cycle_ordinal == cycle_two.ordinal
        assert recorded.cycle_id == cycle_two.id
        assert grant.state == "consumed"
        assert grant.consumed_at == consumed_at


def test_opening_replay_admits_without_a_second_consume():
    """The result door's idempotent replay re-enters through the witness."""
    with TestSessionLocal() as db:
        _task, grant, cycle_two, claim, context, operation = _opened_cycle_two_lane(db)
        first_attempt = (cycle_two.ordinal - 1) * cycle_two.total_attempts + 1
        record_attempt_result(
            db,
            claim,
            step_id="inspect",
            attempt=first_attempt,
            operation_id=operation.id,
            context=context,
        )
        db.commit()
        assert grant.state == "consumed"
        consumed_at = grant.consumed_at
        record_attempt_result(
            db,
            claim,
            step_id="inspect",
            attempt=first_attempt,
            operation_id=operation.id,
            context=context,
        )
        db.commit()
        assert grant.consumed_at == consumed_at
        assert grant.state == "consumed"
        assert (
            db.query(TaskStepAttempt).filter_by(operation_id=operation.id).count() == 1
        )


def test_foreign_task_cannot_claim_an_open_repair_grant():
    """Another task's cycle two naming an OPEN grant names no grant of its own."""
    with TestSessionLocal() as db:
        _task, grant, cycle_two, _claim, _context, _first_operation = (
            _granted_cycle_two_lane(db)
        )
        assert grant.state == "open"
        other = _seed_v6_lane(db)
        foreign = TaskRepairCycle(
            task_id=other.id,
            ordinal=grant.cycle_ordinal,
            total_attempts=cycle_two.total_attempts,
            grant_id=grant.id,
            status="active",
        )
        db.add(foreign)
        db.commit()
        other_claim = _claim_lane(db, other)
        with pytest.raises(TaskStateError) as refused:
            record_attempt_result(
                db,
                other_claim,
                step_id="inspect",
                attempt=(grant.cycle_ordinal - 1) * foreign.total_attempts + 1,
                operation_id=uuid.uuid4(),
                context=current_task_context(db, run_id=other.run_id),
            )
        assert refused.value.code == "cycle_grant_unavailable"
        assert GRANT_UNMATCHED_PROSE in str(refused.value)
        assert grant.state == "open"


# --- Task 16C: the session-resume reconciler (continuation.py) --------------


def _seed_reconciled_handoff(db) -> tuple[TaskRecord, UUID, Run]:
    """The honest 16C lane: 15D's ledger decision records the successor
    through the maintained doors, 16A admits and pins it, and the successor
    then carries the resume state both 16B's door and 16C's reconciler
    validate - the session owner naming it at its own fence, its job claimed
    by the worker (mirroring 16B's lane setup). Hand-building nothing.
    """
    task, decision_id = _seed_recorded_successor(db)
    successor = admit_task_successor(
        db,
        decision_id=decision_id,
        task_id=task.id,
        principal_id=task.initiator_id,
    )
    db.commit()
    session = db.get(ConversationSession, successor.session_id)
    session.owner_run_id = successor.id
    session.owner_fence = successor.fence
    db.query(RunJob).filter_by(run_id=successor.id).one().owner_id = "handoff-worker"
    db.commit()
    return task, decision_id, successor


def _open_request_row(db, task: TaskRecord) -> TaskDecisionRecord:
    """The task's single OPEN schema-2 request row, as the ledger has it."""
    return (
        db.query(TaskDecisionRecord)
        .filter_by(task_id=task.id, state="open")
        .filter(TaskDecisionRecord.schema_version == 2)
        .one()
    )


def test_terminal_origin_continues_on_same_thread():
    """The cursor swap moves the session onto the successor, under live authority.

    Same session, epoch, task and thread - the successor is a DISTINCT queued
    run on the decision's own persisted session identity, and the swap only
    lands while the injected owner EQUALS the freshly-read live authority
    (session owner naming the successor at its fence). The terminal origin
    never reopens: its status and attempt/fence/usage stay where the
    handoff recorded them. The wait cursor's SessionCheckpointReceipt
    persists first and the session's accepted head names it - the
    maintained receipt encoding: empty write_digest, payload digest in
    checkpoint_digest, accepted_head_id naming the receipt.
    """
    with TestSessionLocal() as db:
        task, decision_id, successor = _seed_reconciled_handoff(db)
        origin = db.get(Run, task.run_id)
        origin_snapshot = (
            origin.status,
            origin.attempt,
            origin.fence,
            origin.usage,
            origin.updated_at,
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
        # Same session/epoch/task/thread, same extending run.
        origin = db.get(Run, task.run_id)
        assert origin.session_id == successor.session_id
        assert origin.id == successor.id
        assert successor.status == "queued"
        # The swapped cursor names the SUCCESSOR for the task, under the
        # decision the reconciliation was called for.
        assert cursor.run_id == successor.id
        assert cursor.task_id == task.id
        assert cursor.decision_id == decision_id
        # The swap lands only under the live acquired owner: the fence
        # governs - the live authority still names the successor's run and
        # fence after the swap.
        session = db.get(ConversationSession, successor.session_id)
        assert owner == SessionOwner(
            session.id,
            session.epoch,
            session.owner_run_id,
            session.owner_fence,
        )
        assert session.owner_fence == successor.fence
        # Wait cursor persisted, swap finalized: exactly one receipt for the
        # session, and the accepted head names it.
        receipts = (
            db.query(SessionCheckpointReceipt)
            .filter(SessionCheckpointReceipt.session_id == session.id)
            .all()
        )
        assert len(receipts) == 1
        receipt = receipts[0]
        assert receipt.write_digest == ""
        assert session.accepted_head_id == receipt.id
        assert session.accepted_checkpoint_id is None  # D10: no synthetic write
        assert session.accepted_checkpoint_digest == receipt.checkpoint_digest
        # The terminal origin stays terminal and every source/attempt/usage
        # counter is untouched by the swap - it was never reopened.
        origin = db.get(Run, task.run_id)
        assert (
            origin.status,
            origin.attempt,
            origin.fence,
            origin.usage,
            origin.updated_at,
        ) == origin_snapshot
        assert origin.status == "queued"
        assert (
            task.status,
            task.counters_json,
            task.active_ms,
            task.fence,
            task.updated_at,
        ) == task_snapshot
        assert task.status == "running"
        # Re-admission revalidates and converges to the SAME cursor: one
        # receipt, one head, nothing moved.
        replay = reconcile_session_resume(
            db,
            owner=owner,
            decision_id=decision_id,
        )
        db.commit()
        assert replay.model_dump() == cursor.model_dump()
        assert (
            db.query(SessionCheckpointReceipt)
            .filter(SessionCheckpointReceipt.session_id == session.id)
            .count()
            == 1
        )


def test_reconcile_refuses_a_stale_owner_token():
    """A writer holding the pre-handoff owner token is not the live authority."""
    with TestSessionLocal() as db:
        task, decision_id, successor = _seed_reconciled_handoff(db)
        session = db.get(ConversationSession, successor.session_id)
        origin = db.get(Run, task.run_id)
        stale = SessionOwner(session.id, session.epoch, origin.id, 1)
        pinned_before = db.get(Run, successor.id).execution_configuration
        with pytest.raises(TaskDecisionError) as refused:
            reconcile_session_resume(db, owner=stale, decision_id=decision_id)
        assert refused.value.code == "scope_mismatch"
        # The refusal wrote NOTHING on the session side AND left the
        # successor's pinned configuration byte-unchanged: authority is
        # checked before admission, so no config pin flushes either (a NULL
        # "not recorded" would stay NULL, this pinned payload stays pinned).
        session = db.get(ConversationSession, successor.session_id)
        assert db.get(Run, successor.id).execution_configuration == pinned_before
        assert session.accepted_head_id is None
        assert session.accepted_checkpoint_id is None
        assert session.accepted_checkpoint_digest is None
        assert (
            db.query(SessionCheckpointReceipt)
            .filter(SessionCheckpointReceipt.session_id == session.id)
            .count()
            == 0
        )
        assert db.get(Run, successor.id).status == "queued"
        assert db.get(Run, task.run_id).status == "queued"


def test_reconcile_refuses_a_forged_owner_token():
    """A tuple no session row names owns nothing: reconciliation refuses."""
    with TestSessionLocal() as db:
        _task, decision_id, successor = _seed_reconciled_handoff(db)
        session = db.get(ConversationSession, successor.session_id)
        forged = SessionOwner(session.id, session.epoch, uuid.uuid4(), 7)
        pinned_before = db.get(Run, successor.id).execution_configuration
        with pytest.raises(TaskDecisionError) as refused:
            reconcile_session_resume(db, owner=forged, decision_id=decision_id)
        assert refused.value.code == "scope_mismatch"
        # Nothing flushed on the session side and the successor's pinned
        # configuration is byte-unchanged after the refused call.
        session = db.get(ConversationSession, successor.session_id)
        assert db.get(Run, successor.id).execution_configuration == pinned_before
        assert session.accepted_head_id is None
        assert session.accepted_checkpoint_id is None
        assert session.accepted_checkpoint_digest is None
        assert (
            db.query(SessionCheckpointReceipt)
            .filter(SessionCheckpointReceipt.session_id == session.id)
            .count()
            == 0
        )
        assert db.get(Run, successor.id).status == "queued"


def _refusal_unknown_decision(db) -> tuple[TaskRecord, UUID, Run]:
    """A decision id the ledger never recorded names no pair at all."""
    task, _decision_id, successor = _seed_reconciled_handoff(db)
    return task, uuid.uuid4(), successor


def _refusal_unsettled_origin(db) -> tuple[TaskRecord, UUID, Run]:
    """The decision's origin is parked waiting when reconcile arrives early.

    Crash order A's shape: the decision and its recorded successor committed,
    but the origin finalization never ran - the origin still reads the
    waiting vocabulary, not a terminal one, so no cursor may move yet (the
    one-active-run index stays satisfied: a parked origin is not active).
    """
    task, decision_id, successor = _seed_reconciled_handoff(db)
    db.get(Run, task.run_id).status = "waiting_input"
    db.commit()
    return task, decision_id, successor


def _refusal_superseded_pin(db) -> tuple[TaskRecord, UUID, Run]:
    """The successor's pinned payload is not a JSON object the decode can read."""
    task, decision_id, successor = _seed_reconciled_handoff(db)
    db.get(Run, successor.id).execution_configuration = json.dumps(
        ["superseded-not-an-object"]
    )
    db.commit()
    return task, decision_id, successor


def test_reconcile_refuses_shapes_naming_no_settled_handoff():
    """Unknown decision, unsettled origin and unreadable pin refuse stable."""
    legs = [
        ("successor_missing", _refusal_unknown_decision),
        ("successor_missing", _refusal_unsettled_origin),
        ("policy_change_before_claim", _refusal_superseded_pin),
    ]
    for expected_code, seed_the_leg in legs:
        with TestSessionLocal() as db:
            _task, decision_id, successor = seed_the_leg(db)
            session = db.get(ConversationSession, successor.session_id)
            live_owner = SessionOwner(
                session.id,
                session.epoch,
                session.owner_run_id,
                session.owner_fence,
            )
            with pytest.raises(TaskDecisionError) as refused:
                reconcile_session_resume(
                    db,
                    owner=live_owner,
                    decision_id=decision_id,
                )
            assert refused.value.code == expected_code
            session = db.get(ConversationSession, successor.session_id)
            assert session.accepted_head_id is None
            assert (
                db.query(SessionCheckpointReceipt)
                .filter(SessionCheckpointReceipt.session_id == session.id)
                .count()
                == 0
            )


def test_reconcile_closes_an_expired_request_the_apply_side_only_refused():
    """The lazy 410 rule stays lazy; authority writes the durable expired.

    A second OPEN schema-2 request minted through the maintained door moves
    past its expiry (the wall clock advanced - the row is the ledger's own
    shape, only its timestamp is restated). A fresh command naming it refuses
    ``request_expired`` and writes NOTHING - the apply-side rule is byte-
    unchanged and lazy. Under live authority, reconciliation writes
    ``state='expired'`` on the durable row (the legacy CHECK already admits
    it) and the maintained ``_request_view`` projects ``expired`` - closing
    the M7 gap at this surface - and the apply refusal stays the same after.
    """
    with TestSessionLocal() as db:
        task, decision_id, successor = _seed_reconciled_handoff(db)
        open_request = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="execution_continuation",
            now=LANE_NOW,
        )
        db.commit()
        # The wall clock passed the request's expiry: the row restates its
        # own recorded timestamp, the ledger shape is the maintained door's.
        row = _open_request_row(db, task)
        row.expires_at = LANE_NOW - timedelta(days=1)
        db.commit()
        # Apply side unchanged: a FRESH command (new client id, not a replay)
        # names the expired request - the lazy 410 refusal, no durable write.
        with pytest.raises(TaskDecisionError) as refused:
            apply_task_decision_v2(
                db,
                principal_id=task.initiator_id,
                task_id=task.id,
                command=_displayed_command(
                    db,
                    task,
                    open_request,
                    "continue_execution",
                    client_request_id=uuid.uuid4(),
                ),
                now=LANE_NOW,
            )
        assert refused.value.code == "request_expired"
        assert _open_request_row(db, task).state == "open"
        # Authority-bearing reconciliation closes the durable row: now the
        # request reads expired, truthfully.
        session = db.get(ConversationSession, successor.session_id)
        live_owner = SessionOwner(
            session.id, session.epoch, session.owner_run_id, session.owner_fence
        )
        cursor = reconcile_session_resume(db, owner=live_owner, decision_id=decision_id)
        db.commit()
        row = (
            db.query(TaskDecisionRecord)
            .filter_by(task_id=task.id)
            .filter(TaskDecisionRecord.schema_version == 2)
            .filter(TaskDecisionRecord.request_id == open_request.request_id)
            .one()
        )
        assert row.state == "expired"
        assert _request_view(row).state == "expired"
        assert cursor.run_id == successor.id
        # The apply-side 410 rule still reads the same after the write: the
        # same fresh command still refuses request_expired, unchanged.
        with pytest.raises(TaskDecisionError) as refused:
            apply_task_decision_v2(
                db,
                principal_id=task.initiator_id,
                task_id=task.id,
                command=_displayed_command(
                    db,
                    task,
                    open_request,
                    "continue_execution",
                    client_request_id=uuid.uuid4(),
                ),
                now=LANE_NOW,
            )
        assert refused.value.code == "request_expired"
        # The consumed decision row and its recorded successor stayed exactly
        # where the handoff recorded them, and nothing re-minted.
        consumed_row = (
            db.query(TaskDecisionRecord)
            .filter_by(task_id=task.id)
            .filter(TaskDecisionRecord.schema_version == 2)
            .filter(TaskDecisionRecord.resuming_run_id.isnot(None))
            .one()
        )
        assert consumed_row.state == "confirmed"
        assert consumed_row.resuming_run_id == successor.id
        assert (
            db.query(Run).filter(Run.conversation_id == task.conversation_id).count()
            == 1
        )
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 1


def test_reconcile_converges_when_the_swap_never_landed():
    """Checkpoint-before-swap: a crash between them converges to ONE cursor.

    The maintained put() lands the receipt and the accepted-head move in ONE
    guarded transaction (checkpointer.py:245-276), so a crash mid-
    reconciliation loses BOTH together - replay rebuilds them once through
    the ledger. A crash that left the receipt committed but the head
    unmoved converges the same way: the replay adopts the recorded receipt
    instead of stacking a second one. Either way the SAME successor cursor
    comes back and the lane moved nothing else.
    """
    with TestSessionLocal() as db:
        task, decision_id, successor = _seed_reconciled_handoff(db)
        session = db.get(ConversationSession, successor.session_id)
        live_owner = SessionOwner(
            session.id, session.epoch, session.owner_run_id, session.owner_fence
        )
        lost = reconcile_session_resume(db, owner=live_owner, decision_id=decision_id)
        # Crash: the reconciliation died before its transaction committed.
        db.rollback()
        replayed = reconcile_session_resume(
            db,
            owner=live_owner,
            decision_id=decision_id,
        )
        db.commit()
        assert replayed.model_dump() == lost.model_dump()
        # Re-admission after the swap landed: the recorded receipt governs,
        # the head never moves twice and no second receipt stacks.
        replay_again = reconcile_session_resume(
            db, owner=live_owner, decision_id=decision_id
        )
        db.commit()
        assert replay_again.model_dump() == lost.model_dump()
        session = db.get(ConversationSession, successor.session_id)
        assert session.accepted_checkpoint_id is None  # D10: no synthetic write
        receipts = (
            db.query(SessionCheckpointReceipt)
            .filter(SessionCheckpointReceipt.session_id == session.id)
            .all()
        )
        assert len(receipts) == 1
        assert session.accepted_head_id == receipts[0].id
        assert (
            db.query(Run).filter(Run.conversation_id == task.conversation_id).count()
            == 1
        )
        assert db.get(Run, successor.id).status == "queued"
        assert (
            db.query(Outbox)
            .filter(
                Outbox.run_id == successor.id,
                Outbox.destination == "command",
            )
            .count()
            == 1
        )


# --- Task 16D: the wait-to-END disposition + eligibility preservation -------

from src.openship.runs.tasks.allowances import TaskAllowanceRecord


def _seed_resolved_stop_lane(db) -> tuple[TaskRecord, UUID]:
    """15D's honest stop: the displayed command's ``stop_task`` action lands
    the consumption through the maintained apply door - the request
    consumes, the task reads cancelled, and the stop mints no grant and
    records no successor (``resuming_run_id`` stays NULL, hand-building
    nothing)."""
    task = _seed_v6_lane(db)
    request = prepare_continuation_request(
        db,
        task_id=task.id,
        originating_run_id=task.run_id,
        kind="execution_continuation",
        now=LANE_NOW,
    )
    db.commit()
    apply_task_decision_v2(
        db,
        principal_id=task.initiator_id,
        task_id=task.id,
        command=_displayed_command(db, task, request, "stop_task"),
        now=LANE_NOW,
    )
    decision_id = (
        db.query(TaskDecisionRecord)
        .filter_by(task_id=task.id)
        .filter(TaskDecisionRecord.schema_version == 2)
        .one()
        .id
    )
    db.commit()
    return task, decision_id


_OPEN_REQUEST_LANE_DECISIONS: list = []


@pytest.fixture(autouse=True)
def _release_open_request_lane_decisions():
    """Lane hygiene: the maintained allocation door legitimately parks an
    OPEN request with its own recorded expiry; a module later in a shared
    selected-lane process runs the global expiry sweep and must not count
    requests this module parked. Release exactly those, after each test.
    """
    yield
    if not _OPEN_REQUEST_LANE_DECISIONS:
        return
    with TestSessionLocal() as db:
        db.query(TaskDecisionRecord).filter(
            TaskDecisionRecord.id.in_(_OPEN_REQUEST_LANE_DECISIONS)
        ).delete(synchronize_session=False)
        db.commit()
    _OPEN_REQUEST_LANE_DECISIONS.clear()


def _seed_open_request_lane(db, *, past_expiry: bool) -> TaskRecord:
    """The maintained allocation door parks an OPEN schema-2 request on the
    lane. ``past_expiry`` restates only the row's own recorded timestamp -
    the wall clock moved past it, the shape is 15B's own - as 16C's expired
    leg does on record."""
    task = _seed_v6_lane(db)
    prepare_continuation_request(
        db,
        task_id=task.id,
        originating_run_id=task.run_id,
        kind="execution_continuation",
        now=LANE_NOW,
    )
    db.commit()
    row = _open_request_row(db, task)
    if past_expiry:
        row.expires_at = datetime.now(UTC) - timedelta(days=1)
        db.commit()
    _OPEN_REQUEST_LANE_DECISIONS.append(row.id)
    return task


def _live_authority(db, task: TaskRecord) -> SessionOwner:
    """The persisted live authority for the task's own session row."""
    session = db.get(ConversationSession, db.get(Run, task.run_id).session_id)
    return SessionOwner(session.id, session.epoch, session.owner_run_id, session.owner_fence)


def test_stop_or_expiry_then_new_task_does_not_resume_old_work(monkeypatch):
    """A resolved stop/expiry settles the OLD cursor to END before new input
    injects; the new input then proceeds with its OWN new episode - the old
    work never resumes. While the request is STILL OPEN the maintained entry
    refuses the new input outright (Review Focus 4).

    The graph legs drive the MAINTAINED conversation-graph entry - the same
    gate the worker's claim reads (``entry_reconcile`` refuses unless the
    settled cursor stage is ``finished``/``complete``); the ledger legs pin
    the disposition's durable writes.
    """
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.types import Command

    from src.openship.providers.errors import ProviderError
    from src.openship.runs.conversation_graph import build_conversation_graph

    # --- the maintained entry: parked wait + STILL-OPEN request ----------
    # --- the maintained entry, STILL-OPEN leg: refused outright -------------
    clients = FakeClients(
        ["answer for the new task\nBasis: conversational"]
    )
    runtime_factory = _durable_runtime_factory(
        clients,
        content="the old task waits for a decision",
        context_bytes=_UNIT_LANE_CONTEXT_BYTES,
    )
    graph = build_conversation_graph(
        InMemorySaver(),
        runtime_factory=runtime_factory,
    )
    open_thread = {"configurable": {"thread_id": str(uuid.uuid4())}}
    open_request_id = str(uuid.uuid4())
    parked_open = graph.invoke(
        {
            "new_input": _graph_input("the old task waits for a decision", 0),
            "committed_request": {"request_id": open_request_id},
        },
        config=open_thread,
        durability="sync",
    )
    assert parked_open["__interrupt__"]
    assert parked_open["cursor"]["stage"] == "wait"
    assert clients.requests == []

    # The decision is still OPEN: a NEW input is refused outright - the entry
    # neither auto-resolves the wait nor lets a new task join the lane.
    with pytest.raises(ProviderError) as refused:
        graph.invoke(
            {"new_input": _graph_input("a new task while the wait is open", 2)},
            config=open_thread,
            durability="sync",
        )
    assert refused.value.code == "execution_interrupted"
    assert refused.value.safe_message == (
        "The existing conversation episode must be reconciled before new input."
    )
    assert clients.requests == []

    # --- the RESOLVED leg: the wait settles, then new input proceeds -------
    resolved_thread = {"configurable": {"thread_id": str(uuid.uuid4())}}
    request_id = str(uuid.uuid4())
    parked = graph.invoke(
        {
            "new_input": _graph_input("the old task waits for a decision", 0),
            "committed_request": {"request_id": request_id},
        },
        config=resolved_thread,
        durability="sync",
    )
    assert parked["__interrupt__"]

    # The resume path's task_for_run needs a TaskRecord for the run lineage.
    # The graph fixture seeds the run/session but not the task row, so seed it
    # here for the resume leg.
    runtime = runtime_factory()
    run_id = runtime.run_id
    with TestSessionLocal() as db:
        if db.query(TaskRecord).filter(TaskRecord.run_id == run_id).one_or_none() is None:
            run = db.get(Run, run_id)
            conversation = db.get(Conversation, run.conversation_id)
            task = TaskRecord(
                run_id=run_id,
                project_id=run.project_id,
                conversation_id=run.conversation_id,
                initiator_id=conversation.user_id,
                graph_version=6,
            )
            db.add(task)
            db.flush()
            db.add(TaskRunBinding(task_id=task.id, run_id=run_id))
            db.commit()
        else:
            task = db.query(TaskRecord).filter(TaskRecord.run_id == run_id).one()
        # Also seed a TaskDecisionRecord for the request_id so that resume_decision finds it.
        request_uuid = UUID(request_id)
        if db.query(TaskDecisionRecord).filter(TaskDecisionRecord.request_id == request_uuid).one_or_none() is None:
            decision = TaskDecisionRecord(
                task_id=task.id,
                run_id=run_id,
                request_id=request_uuid,
                kind="execution_continuation",
                plan_revision=1,
                expected_digest="a" * 64,
                state="open",
                request_json="{}",
                expires_at=datetime.now(UTC) + timedelta(days=1),
                schema_version=2,
            )
            db.add(decision)
            db.commit()
            # The stop settles the wait by ending the episode: it unlocks no
            # stage, so the lane needs no plan row and dispatches nothing.
            cmd = TaskDecisionCommandRecord(
                task_id=task.id,
                run_id=run_id,
                decision_id=decision.id,
                client_request_id=request_uuid,
                request_id=request_uuid,
                action="stop_task",
                plan_revision=1,
                expected_digest="a" * 64,
                result_json="{}",
                schema_version=2,
            )
            db.add(cmd)
            db.commit()
    resumed = graph.invoke(
        Command(resume={"request_id": request_id}),
        config=resolved_thread,
        durability="sync",
    )
    assert not resumed.get("__interrupt__")
    assert resumed["cursor"] is None

    # The settled lane carries NO pending committed request (the wait it
    # parked was resolved): the new input proceeds with its own answer - the
    # old work never resumes.
    new_task = graph.invoke(
        {"new_input": _graph_input("a brand-new task after the settlement", 2), "committed_request": None},
        config=resolved_thread,
        durability="sync",
    )
    assert new_task["assistant_response"] == "answer for the new task\nBasis: conversational"
    # Task 6 re-pin: the wait-to-END settlement pays no inference, so the settled lane's ONLY paid stage is the new episode's answer.
    assert len(clients.requests) == 1

    # --- the ledger legs: resolved stop, settled old cursor ONLY -----------
    with TestSessionLocal() as db:
        task, _decision_id = _seed_resolved_stop_lane(db)
        task_snapshot = (
            task.status,
            task.counters_json,
            task.active_ms,
            task.fence,
            task.updated_at,
        )
        origin = db.get(Run, task.run_id)
        origin_snapshot = (
            origin.status,
            origin.fence,
            origin.attempt,
            origin.usage,
            origin.ended_at,
            origin.execution_configuration,
        )
        cursor = reconcile_wait_to_end(db, owner=_live_authority(db, task), task_id=task.id)
        db.commit()
        assert cursor.stage == "finished"
        assert cursor.run_id == task.run_id
        assert cursor.task_id == task.id
        session = db.get(ConversationSession, origin.session_id)
        assert session.accepted_checkpoint_id is None  # D10: no synthetic write
        receipts = (
            db.query(SessionCheckpointReceipt)
            .filter(SessionCheckpointReceipt.session_id == session.id)
            .all()
        )
        assert len(receipts) == 1
        assert receipts[0].checkpoint_id == f"task-wait-to-end:{task.id}"
        assert receipts[0].write_digest == ""
        assert session.accepted_head_id == receipts[0].id
        # Replay converges: the recorded receipt governs, nothing moves again.
        replay = reconcile_wait_to_end(db, owner=_live_authority(db, task), task_id=task.id)
        db.commit()
        assert replay.model_dump() == cursor.model_dump()
        # The old task holds no new authority: the stop granted nothing and
        # the disposition mints nothing - no grants, no successor, no second
        # task block.
        assert (
            db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 0
        )
        assert (
            db.query(TaskRunBinding).filter_by(task_id=task.id).count() == 0
        )
        assert (
            db.query(TaskDecisionRecord)
            .filter_by(task_id=task.id)
            .filter(TaskDecisionRecord.schema_version == 2)
            .one()
            .resuming_run_id
            is None
        )
        assert (
            db.query(TaskRecord).filter(TaskRecord.conversation_id == task.conversation_id).count()
            == 1
        )
        task_row = db.get(TaskRecord, task.id)
        assert task_row.status == "cancelled"
        assert (
            task_row.status,
            task_row.counters_json,
            task_row.active_ms,
            task_row.fence,
            task_row.updated_at,
        ) == task_snapshot
        origin = db.get(Run, task.run_id)
        assert (
            origin.status,
            origin.fence,
            origin.attempt,
            origin.usage,
            origin.ended_at,
            origin.execution_configuration,
        ) == origin_snapshot
        assert origin.status in TERMINAL_RUN_STATUSES

    # --- expired wait on a PARKED lane: the run settles once, terminal -----
    with TestSessionLocal() as db:
        task = _seed_open_request_lane(db, past_expiry=True)
        origin = db.get(Run, task.run_id)
        # The lane restates the parked-wait shape the maintained parking door
        # commits (``park_task_wait``): waiting status, one fence step, the
        # claim released - capacity already free while the request waits.
        origin.status = "waiting_input"
        origin.fence += 1
        job = RunJob(run_id=origin.id, fence=origin.fence)
        db.add(job)
        db.flush()
        job_id = job.id
        db.commit()
        allowance_before = (
            db.query(TaskAllowanceRecord)
            .filter_by(task_id=task.id)
            .one()
            .consumed_json
        )
        task_snapshot = (task.counters_json, task.active_ms, task.updated_at)
        cursor = reconcile_wait_to_end(db, owner=_live_authority(db, task), task_id=task.id)
        db.commit()
        assert cursor.stage == "finished"
        row = (
            db.query(TaskDecisionRecord)
            .filter_by(task_id=task.id)
            .filter(TaskDecisionRecord.schema_version == 2)
            .one()
        )
        # P6's durable word under authority: the past-expiry OPEN row now
        # reads expired - truthful, and the wait is settled at END.
        assert row.state == "expired"
        session = db.get(ConversationSession, origin.session_id)
        assert session.accepted_checkpoint_id is None  # D10: no synthetic write
        # The parked wait's run settles forward ONCE through its terminal
        # word - the long wait released capacity and the settlement charges
        # NOTHING: fence, attempt and usage stay where the wait left them.
        origin = db.get(Run, task.run_id)
        assert origin.status == "timed_out"
        assert origin.ended_at is not None
        assert origin.attempt == 0
        assert origin.usage is None
        assert db.get(RunJob, job_id).owner_id is None
        assert db.get(RunJob, job_id).lease_until is None
        task_row = db.get(TaskRecord, task.id)
        assert (task_row.counters_json, task_row.active_ms, task_row.updated_at) == task_snapshot
        assert (
            db.query(TaskAllowanceRecord).filter_by(task_id=task.id).one().consumed_json
            == allowance_before
        )
        # Replay converges: one receipt, head unmoved, the terminal word not
        # rewritten again.
        replay = reconcile_wait_to_end(db, owner=_live_authority(db, task), task_id=task.id)
        db.commit()
        assert replay.model_dump() == cursor.model_dump()
        assert db.get(Run, task.run_id).status == "timed_out"
        assert (
            db.query(SessionCheckpointReceipt)
            .filter(SessionCheckpointReceipt.session_id == session.id)
            .count()
            == 1
        )


def test_open_request_refuses_the_disposition_and_writes_nothing(monkeypatch):
    """A request still OPEN BEFORE its expiry refuses the wait-to-END
    disposition - reconciliation resolves NOTHING (no auto-resolve) and the
    lane stays exactly where it waits."""
    # The maintained entry reads the wall clock to decide "before expiry", so
    # the lane pins that clock to the seed's own instant (LANE_NOW hygiene).
    from tests.conftest import pin_lane_clock

    pin_lane_clock(monkeypatch, LANE_NOW)
    with TestSessionLocal() as db:
        task = _seed_open_request_lane(db, past_expiry=False)
        origin = db.get(Run, task.run_id)
        origin_snapshot = (origin.status, origin.fence, origin.attempt, origin.usage)
        with pytest.raises(TaskDecisionError) as refused:
            reconcile_wait_to_end(db, owner=_live_authority(db, task), task_id=task.id)
        assert refused.value.code == "policy_change_before_claim"
        db.commit()
        assert (
            db.query(TaskDecisionRecord)
            .filter_by(task_id=task.id)
            .filter(TaskDecisionRecord.schema_version == 2)
            .one()
            .state
            == "open"
        )
        session = db.get(ConversationSession, origin.session_id)
        assert session.accepted_head_id is None
        assert session.accepted_checkpoint_id is None
        assert (
            db.query(SessionCheckpointReceipt)
            .filter(SessionCheckpointReceipt.session_id == session.id)
            .count()
            == 0
        )
        origin = db.get(Run, task.run_id)
        assert (origin.status, origin.fence, origin.attempt, origin.usage) == origin_snapshot


def test_granted_handoff_dispatches_remaining_work_on_the_same_task():
    """P7: the ``execution_continuation`` grant authorizes the REMAINING
    work of the SAME task through the successor - the grant raised the
    ceiling (revision bumped) while ``consumed`` stayed byte-uncharged, and
    the handoff never allocates another task block: the successor's context
    names the task, every binding names it, and no second task or grant
    exists."""
    with TestSessionLocal() as db:
        task, _decision_id, successor = _seed_reconciled_handoff(db)
        allowance_before = (
            db.query(TaskAllowanceRecord).filter_by(task_id=task.id).one().consumed_json
        )
        context = current_task_context(db, run_id=successor.id)
        assert context.task_id == task.id
        assert context.graph_version == 6
        # The composition: the wait-to-END door defers to 16C's reconciler for
        # a decision whose successor IS recorded - it names the successor's
        # cursor and mints nothing of its own.
        cursor = reconcile_wait_to_end(db, owner=_live_authority(db, task), task_id=task.id)
        db.commit()
        assert cursor.run_id == successor.id
        assert cursor.task_id == task.id
        assert (
            db.query(TaskRecord).filter(TaskRecord.conversation_id == task.conversation_id).count()
            == 1
        )
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 1
        # Same-task dispatch: the extending run carries the ONE task's lineage
        # without allocating a second task block or extra run binding.
        assert successor.id == task.run_id
        assert db.query(TaskRunBinding).filter_by(task_id=task.id).all() == []
        assert (
            db.query(TaskRecord)
            .filter(TaskRecord.run_id.in_([task.run_id, successor.id]))
            .count()
            == 1
        )
        # Grants RAISE the pinned ceiling; they never charge it: the ledger's
        # ``consumed`` row is byte-unchanged through the whole handoff.
        assert (
            db.query(TaskAllowanceRecord).filter_by(task_id=task.id).one().consumed_json
            == allowance_before
        )


def test_p7_successor_dispatches_remaining_work_uncharged():
    """MIN-4 BEHAVIORAL leg beside 16D's structural pin: the handoff
    successor ACTUALLY dispatches the remaining SAME-task work - a real
    cycle-one attempt LANDS on the successor run through the maintained
    record door, on the same plan step and the same task - while the
    allowance ``consumed`` row stays byte-uncharged at dispatch and no
    second grant, lineage row, or task block lands behind the handoff."""
    from src.openship.runs.tasks.allowances import TaskAllowanceRecord

    with TestSessionLocal() as db:
        task, _decision_id, successor = _seed_reconciled_handoff(db)
        allowance_before = (
            db.query(TaskAllowanceRecord).filter_by(task_id=task.id).one().consumed_json
        )
        lineage_before = sorted(
            row.run_id for row in db.query(TaskRunBinding).filter_by(task_id=task.id).all()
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
        # The dispatch LANDED: the one committed attempt row names the
        # successor run and the SAME task - the remaining work moved on the
        # handoff's own thread, not a re-allocated one.
        assert [
            (row.run_id, row.step_id, row.ordinal)
            for row in db.query(TaskStepAttempt).filter_by(task_id=task.id).all()
        ] == [(successor.id, "inspect", 1)]
        # Dispatch charged nothing: the allowance ledger's ``consumed`` word
        # is byte-for-byte what the handoff left it at.
        assert (
            db.query(TaskAllowanceRecord).filter_by(task_id=task.id).one().consumed_json
            == allowance_before
        )
        # And allocated nothing new: no second grant, no extra lineage row,
        # no second task block in the conversation.
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == grants_before
        assert sorted(
            row.run_id for row in db.query(TaskRunBinding).filter_by(task_id=task.id).all()
        ) == lineage_before
        assert db.query(TaskRecord).filter_by(conversation_id=task.conversation_id).count() == 1


def _quiescence_lane(db) -> tuple[TaskRecord, Claim, TaskExecutionContext, ToolOperation]:
    """The diagnosis lane, built through the maintained doors only: 15B's
    seed put under a live worker claim, one saved single-step plan (whose
    save also materializes the initial cycle-one allowance), and ONE
    unsettled call bound to that step through ``record_task_call`` - the
    exact shape ``prepare_task_recovery`` reads. The caller moves the
    operation's status to restage quiescence."""
    task = _seed_v6_lane(db)
    claim = _claim_lane(db, task)
    _plan_saved_for(db, task, claim)
    run = db.get(Run, task.run_id)
    operation = _operation(db, run, task.initiator_id, "quiesce")
    # The diagnosis reads the call binding's own vocabulary: a model call
    # id, as the maintained task-graph records one.
    operation.logical_call_id = "model:2:call:1"
    db.commit()
    context = current_task_context(db, run_id=run.id)
    record_task_call(
        db,
        claim,
        binding=TaskCallBinding(
            run_id=run.id,
            plan_revision=task.current_revision,
            step_id="inspect",
            attempt=1,
            logical_call_id=operation.logical_call_id,
        ),
        context=context,
    )
    db.commit()
    return task, claim, context, operation


def test_repeat_step_offers_only_while_the_lane_is_quiesced():
    """Eligibility survives the handoff: ``repeat_step`` is offered only
    while the earlier command is quiescent (admitted, undispatched, the
    sandbox not uncertain) - a command that may still be running blocks it
    with the diagnosis' own quiescence reason, and the resumed lane still
    offers ``abort``. The skip stays a skip: the projection settles the
    step as skipped while its verified set stays empty."""
    from src.openship.runs.tasks.recovery import reconcile_task_projection

    with TestSessionLocal() as db:
        task, claim, context, operation = _quiescence_lane(db)
        operation.status = "admitted"
        db.commit()
        report = successor_recovery_eligibility(
            db, run_id=claim.run_id, now=LANE_NOW, context=context
        )
        assert "repeat_step" in report.eligible_actions
        assert "abort" in report.eligible_actions
        # The lane moves: the earlier command left the quiescent place - it
        # may still be running - and eligibility DROPS the repeat.
        operation.status = "running"
        db.commit()
        moved = successor_recovery_eligibility(
            db, run_id=claim.run_id, now=LANE_NOW, context=context
        )
        assert "repeat_step" not in moved.eligible_actions
        assert "abort" in moved.eligible_actions
        assert any("may still be running" in reason for reason in moved.blockers)

        # A skip stays a skip: the lane records the ``continue_next`` word
        # (``skipped_steps_json`` carries the step) and the projection settles
        # the step as SKIPPED while its verified set stays empty - a skip
        # never becomes a verified success.
        task.skipped_steps_json = json.dumps(["inspect"])
        db.commit()
        projection = reconcile_task_projection(db, run_id=claim.run_id, context=context)
        assert "inspect" in projection.skipped_steps
        assert "inspect" not in projection.verified_steps


def test_resolved_wait_delivery_settles_through_the_hook():
    """The delivery hook: a parked v6 wait whose request is RESOLVED (an
    expired row after the wall clock) reconciles through the wait-to-END
    door and the command ACKs the settled wait; the STILL-OPEN request keeps
    the maintained ``task_wait_incomplete`` reconciliation - the delivery
    side never auto-resolves either."""
    from src.openship.messaging.delivery import settle_run_delivery
    from tests.test_messaging_command_claim import _body, _command
    from tests.test_messaging_consumer import _prepare

    for past_expiry, expected in ((True, "ack"), (False, "reconcile")):
        with TestSessionLocal() as db:
            run_id, job_id, row_id = _command(db)
            body, subject = _body(db, row_id)
            prepared = _prepare(db, body, subject)
            assert prepared.decision.kind == "claimed"
            # The lane restates the v6 wait surface the maintained doors
            # commit on this broker command's run: a v6 graph run bound to
            # its own session, its durable task and ONE open schema-2
            # request parked at a waiting status with the claim released
            # (capacity already free) - the shapes above are the parking
            # door's committed record, restated as the refusal legs restate
            # recorded shapes on record.
            with TestSessionLocal() as execution:
                run = execution.get(Run, run_id)
                job = execution.get(RunJob, job_id)
                conversation = execution.query(Conversation).filter_by(id=run.conversation_id).one()
                user = execution.get(User, conversation.user_id)
                run.graph_version = 6
                run.status = "waiting_input"
                run.fence += 1
                job.fence = run.fence
                job.owner_id = job.lease_until = None
                session = ConversationSession(
                    conversation_id=conversation.id,
                    project_id=run.project_id,
                    epoch=1,
                    graph_version=6,
                    state_version=1,
                    owner_run_id=run.id,
                    owner_fence=run.fence,
                    status="active",
                )
                execution.add(session)
                execution.flush()
                run.session_id = session.id
                task = TaskRecord(
                    run_id=run.id,
                    project_id=run.project_id,
                    conversation_id=conversation.id,
                    initiator_id=user.id,
                    graph_version=6,
                    status="waiting",
                    fence=run.fence,
                )
                execution.add(task)
                execution.flush()
                decision = TaskDecisionRecord(
                    task_id=task.id,
                    run_id=run.id,
                    request_id=uuid.uuid4(),
                    kind="execution_continuation",
                    plan_revision=1,
                    expected_digest="f" * 64,
                    state="open",
                    schema_version=2,
                    expires_at=(
                        datetime.now(UTC) - timedelta(days=1)
                        if past_expiry
                        else datetime.now(UTC) + timedelta(hours=1)
                    ),
                )
                execution.add(decision)
                execution.commit()
            disposition = settle_run_delivery(
                db, prepared.command, prepared.decision.claim
            )
            task_id = db.query(TaskRecord).filter_by(run_id=run_id).one().id
            assert disposition.action == expected
            if past_expiry:
                assert disposition.code == "task_wait"
                assert (
                    db.query(TaskDecisionRecord)
                    .filter_by(task_id=task_id)
                    .filter(TaskDecisionRecord.schema_version == 2)
                    .one()
                    .state
                    == "expired"
                )
                session = db.get(ConversationSession, db.get(Run, run_id).session_id)
                assert session.accepted_checkpoint_id is None  # D10: no synthetic write
                assert db.get(Run, run_id).status == "timed_out"
                assert (
                    db.query(SessionCheckpointReceipt)
                    .filter(SessionCheckpointReceipt.session_id == session.id)
                    .count()
                ) == 1
            else:
                assert disposition.code == "task_wait_incomplete"
                assert (
                    db.query(TaskDecisionRecord)
                    .filter_by(task_id=task_id)
                    .filter(TaskDecisionRecord.schema_version == 2)
                    .one()
                    .state
                    == "open"
                )
                session = db.get(ConversationSession, db.get(Run, run_id).session_id)
                assert session.accepted_head_id is None
                assert session.accepted_checkpoint_id is None
                assert (
                    db.query(SessionCheckpointReceipt)
                    .filter(SessionCheckpointReceipt.session_id == session.id)
                    .count()
                ) == 0
                assert db.get(Run, run_id).status == "waiting_input"
