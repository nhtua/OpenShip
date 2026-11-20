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
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from uuid import UUID

import pytest

from src.openship.auth.models import User
from src.openship.capabilities.contracts import decode_execution_config
from src.openship.runs.models import Outbox, Run
from src.openship.runs.tasks.continuation import admit_task_successor
from src.openship.runs.tasks.models import (
    TaskDecisionRecord,
    TaskGrantRecord,
    TaskRecord,
    TaskRunBinding,
)
from src.openship.runs.tasks.v6_decisions import (
    TaskDecisionError,
    apply_task_decision_v2,
    prepare_continuation_request,
)
from tests.conftest import TestSessionLocal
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
        # Exactly ONE successor run, grant and command intent survived both
        # replays: the re-admissions moved nothing on the ledger.
        assert (
            db.query(Run).filter(Run.conversation_id == task.conversation_id).count()
            == 2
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


def test_policy_change_before_claim_dispatches_nothing():
    """A lane configuration that moved against the pin refuses before any claim."""
    with TestSessionLocal() as db:
        task, decision_id = _seed_recorded_successor(db)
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
        assert db.get(Run, admitted.id).status == "queued"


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
    """The lineage binding row the successor was recorded under is gone."""
    task, decision_id = _seed_recorded_successor(db)
    resuming_run_id = (
        db.query(TaskDecisionRecord)
        .filter_by(task_id=task.id)
        .filter(TaskDecisionRecord.schema_version == 2)
        .one()
        .resuming_run_id
    )
    db.query(TaskRunBinding).filter_by(task_id=task.id, run_id=resuming_run_id).delete()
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
