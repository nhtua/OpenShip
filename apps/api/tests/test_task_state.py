"""Durable task state: fenced plans, committed operation outcomes and migration safety.

The shared SQLite schema is built by the autouse ``setup_db`` fixture. The
migration cases below build their own temporary database because they need
to inspect the pre-upgrade history.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from src.openship.artifacts.models import Artifact
from src.openship.auth.models import User
from src.openship.capabilities.contracts import CapabilityRef
from src.openship.chat.models import Conversation
from src.openship.execution.models import ToolOperation
from src.openship.runs.models import Event, Run, RunJob
from src.openship.runs.queue import Claim
from src.openship.runs.tasks.contracts import (
    TaskPlan,
    TaskStep,
)
from src.openship.runs.tasks.models import (
    TaskDecisionCommandRecord,
    TaskDecisionRecord,
    TaskRecord,
)
from src.openship.runs.tasks.state import (
    TaskStateError,
    read_progress,
    record_attempt_result,
    save_plan,
)
from src.openship.workspace.models import Project
from tests.conftest import TestSessionLocal

CAPABILITY = CapabilityRef(
    id="python_execute", version="1.0.0", manifest_digest="b" * 64
)


def test_recovery_columns_are_persisted_and_projected():
    from src.openship.runs.tasks.contracts import TaskCallBinding

    with TestSessionLocal() as db:
        _, _, _, run, claim = _identity(db)
        save_plan(db, claim, _plan(), expected_revision=0)
        task = db.query(TaskRecord).filter_by(run_id=run.id).one()
        binding = TaskCallBinding(
            plan_revision=1,
            step_id="inspect",
            attempt=1,
            logical_call_id="model:1:call:0",
        )
        task.skipped_steps_json = json.dumps(["inspect"])
        task.call_bindings_json = json.dumps([binding.model_dump(mode="json")])
        db.flush()
        progress = read_progress(db, run.id)
        assert progress.skipped_steps == ("inspect",)
        assert progress.call_bindings == (binding,)


def test_recovery_request_projection_decodes_persisted_report():
    from src.openship.runs.tasks.contracts import TaskRecoveryReport

    with TestSessionLocal() as db:
        _, _, _, run, claim = _identity(db)
        save_plan(db, claim, _plan(), expected_revision=0)
        task = db.query(TaskRecord).filter_by(run_id=run.id).one()
        report = TaskRecoveryReport(
            plan_revision=1,
            plan_digest="a" * 64,
            step_id="inspect",
            attempt=1,
            operation_id=uuid.uuid4(),
            explanation="Unknown",
        )
        db.add(
            TaskDecisionRecord(
                task_id=task.id,
                run_id=run.id,
                request_id=uuid.uuid4(),
                kind="recovery",
                plan_revision=1,
                expected_digest=report.digest,
                request_json=json.dumps(
                    {"recovery_report": report.model_dump(mode="json")}
                ),
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
        db.flush()
        assert read_progress(db, run.id).pending_decision.recovery_report == report


pytestmark = pytest.mark.filterwarnings("ignore::sqlalchemy.exc.SAWarning")


def _identity(db):
    suffix = uuid.uuid4().hex[:12]
    user = User(
        username=f"taskstate_{suffix}",
        email=f"taskstate_{suffix}@example.test",
        password_hash="hash",
    )
    db.add(user)
    db.flush()
    project = Project(owner_user_id=user.id, name=f"task state {suffix}")
    db.add(project)
    db.flush()
    conversation = Conversation(
        user_id=user.id, project_id=project.id, title="task state"
    )
    db.add(conversation)
    db.flush()
    lease_until = datetime.now(UTC) + timedelta(minutes=5)
    run = Run(
        conversation_id=conversation.id,
        project_id=project.id,
        status="running",
        kind="chat",
        graph_version=5,
        fence=1,
    )
    db.add(run)
    db.flush()
    db.add(
        RunJob(
            run_id=run.id,
            fence=1,
            owner_id="state-worker",
            lease_until=lease_until,
        )
    )
    db.commit()
    claim = Claim(
        run_id=run.id,
        fence=1,
        lease_until=lease_until,
        worker_id="state-worker",
        user_id=user.id,
    )
    return user, project, conversation, run, claim


def _plan(
    revision: int = 1,
    *,
    status: str = "validated",
    intent: str = "Produce the requested chart.",
) -> TaskPlan:
    step = TaskStep(
        id="inspect",
        intent="Inspect the supplied source",
        capability=CAPABILITY,
        profile_id="logs-data",
        expected_outputs=("chart.png",),
        completion_checks=("chart exists",),
    )
    return TaskPlan(
        revision=revision,
        intent=intent,
        steps=(step,),
        available_capabilities=(CAPABILITY,),
        available_profiles=("logs-data",),
        status=status,
    )


def _operation(
    db,
    run: Run,
    user: User,
    *,
    status: str = "succeeded",
    result_digest: str | None = "c" * 64,
    arguments_digest: str = "d" * 64,
    principal_id: uuid.UUID | None = None,
) -> ToolOperation:
    operation = ToolOperation(
        run_id=run.id,
        project_id=run.project_id,
        conversation_id=run.conversation_id,
        principal_id=principal_id or user.id,
        logical_call_id=f"model:0:call:{uuid.uuid4().hex[:12]}",
        capability_id="python_execute",
        capability_version="1.0.0",
        manifest_digest=CAPABILITY.manifest_digest,
        arguments_json="{}",
        arguments_digest=arguments_digest,
        request_digest="e" * 64,
        input_artifact_refs="[]",
        configuration_revision="1",
        execution_bundle_digest="f" * 64,
        status=status,
        result_json='{"ok": true}' if status == "succeeded" else None,
        result_digest=result_digest,
        output_artifact_ids="[]",
    )
    db.add(operation)
    db.flush()
    return operation


def _artifact(
    db,
    run: Run,
    operation: ToolOperation,
    *,
    status: str = "ready",
    sha256: str = "1" * 64,
) -> Artifact:
    artifact = Artifact(
        project_id=run.project_id,
        conversation_id=run.conversation_id,
        originating_run_id=run.id,
        originating_operation_id=operation.id,
        kind="analysis_output",
        media_type="image/png",
        display_name="chart.png",
        size_bytes=12,
        sha256=sha256,
        relative_storage_key=f"task-state/{uuid.uuid4().hex}",
        status=status,
        source="tool",
    )
    db.add(artifact)
    db.flush()
    operation.output_artifact_ids = json.dumps([str(artifact.id)])
    db.flush()
    return artifact


# ---------------------------------------------------------------------------
# State behavior
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("field", ["skipped_steps_json", "call_bindings_json"])
def test_plan_revision_cannot_remove_recovery_referenced_step(field):
    with TestSessionLocal() as db:
        _, _, _, run, claim = _identity(db)
        save_plan(db, claim, _plan(), expected_revision=0)
        task = db.query(TaskRecord).filter_by(run_id=run.id).one()
        value = (
            ["inspect"]
            if field == "skipped_steps_json"
            else [
                {
                    "schema_version": 1,
                    "plan_revision": 1,
                    "step_id": "inspect",
                    "attempt": 1,
                    "logical_call_id": "model:1:call:0",
                }
            ]
        )
        setattr(task, field, json.dumps(value))
        db.commit()
        step = _plan().steps[0].model_copy(update={"id": "other"})
        revised = _plan(revision=2).model_copy(update={"steps": (step,)})
        with pytest.raises(TaskStateError, match="recovery"):
            save_plan(db, claim, revised, expected_revision=1)
        db.rollback()
        task = db.query(TaskRecord).filter_by(run_id=run.id).one()
        assert task.current_revision == 1
        assert json.loads(getattr(task, field)) == value
        assert read_progress(db, run.id).current_revision == 1
        updated = save_plan(db, claim, _plan(revision=2), expected_revision=1)
        assert updated.current_revision == 2
        assert json.loads(getattr(task, field)) == value


def test_save_plan_v3_rejects_initial_or_unverified_archived_step_ids():
    from src.openship.runs.tasks.v6_contracts import (
        CriterionOutcomeV2,
        MilestoneV3,
        TaskPlanV3,
        TaskStepV2,
        VerificationReportV2,
        completion_stop_v6,
    )

    with TestSessionLocal() as db:
        _, _, _, _, claim = _identity(db)

        s1 = TaskStepV2(id="s1", title="Step 1", milestone_id="m1")
        s2 = TaskStepV2(
            id="s2",
            title="Step 2",
            milestone_id="m2",
            dependencies=("s1",),
        )
        s3 = TaskStepV2(
            id="s3",
            title="Step 3",
            milestone_id="m3",
            dependencies=("s2",),
        )
        m1_pending = MilestoneV3(id="m1", title="M1", phase="explore", status="active")
        m1_archived = MilestoneV3(
            id="m1",
            title="M1",
            phase="explore",
            status="completed",
            archived_step_ids=("s1",),
        )
        m2_pending = MilestoneV3(id="m2", title="M2", phase="inspect", status="pending")
        m2_archived = MilestoneV3(
            id="m2",
            title="M2",
            phase="inspect",
            status="completed",
            archived_step_ids=("s2",),
        )
        m3_active = MilestoneV3(id="m3", title="M3", phase="act", status="active")

        # 1) Initial revision (task is None) cannot pre-archive steps.
        initial_with_archive = TaskPlanV3(
            task_id=uuid.uuid4(),
            revision=1,
            goal="Verify archival rules",
            summary="Rev 1",
            milestones=(
                MilestoneV3(
                    id="m1",
                    title="M1",
                    phase="explore",
                    status="completed",
                    archived_step_ids=("s0",),
                ),
                m2_pending,
            ),
            steps=(s2.model_copy(update={"dependencies": ("s0",)}),),
        )
        with pytest.raises(TaskStateError) as init_err:
            save_plan(db, claim, initial_with_archive, expected_revision=0)
        assert init_err.value.code == "recovery_history_conflict"
        db.rollback()

        # Save clean rev 1 (task now exists, s1 is unverified).
        task_id = uuid.uuid4()
        rev1 = TaskPlanV3(
            task_id=task_id,
            revision=1,
            goal="Verify archival rules",
            summary="Rev 1",
            milestones=(m1_pending, m2_pending),
            steps=(s1,),
        )
        save_plan(db, claim, rev1, expected_revision=0)
        db.commit()

        # 2) Rev 2 archiving unverified s1, skipped s1, or nonexistent step ID is rejected.
        rev2_archive_s1 = TaskPlanV3(
            task_id=task_id,
            revision=2,
            goal="Verify archival rules",
            summary="Rev 2",
            milestones=(m1_archived, m2_pending),
            steps=(s2,),
        )
        with pytest.raises(TaskStateError) as unverified_err:
            save_plan(db, claim, rev2_archive_s1, expected_revision=1)
        assert unverified_err.value.code == "recovery_history_conflict"
        db.rollback()

        rev2_archive_bogus = TaskPlanV3(
            task_id=task_id,
            revision=2,
            goal="Verify archival rules",
            summary="Rev 2",
            milestones=(
                MilestoneV3(
                    id="m1",
                    title="M1",
                    phase="explore",
                    status="completed",
                    archived_step_ids=("nonexistent",),
                ),
                m2_pending,
            ),
            steps=(s1, s2),
        )
        with pytest.raises(TaskStateError) as bogus_err:
            save_plan(db, claim, rev2_archive_bogus, expected_revision=1)
        assert bogus_err.value.code == "recovery_history_conflict"
        db.rollback()

        task = db.get(TaskRecord, task_id)
        assert task is not None
        task.verified_steps_json = "[]"
        task.skipped_steps_json = json.dumps(["s1"])
        db.commit()
        with pytest.raises(TaskStateError) as skipped_err:
            save_plan(db, claim, rev2_archive_s1, expected_revision=1)
        assert skipped_err.value.code == "recovery_history_conflict"
        db.rollback()

        # 3) Once s1 is genuinely verified (and not skipped), rev 2 succeeds.
        task = db.get(TaskRecord, task_id)
        assert task is not None
        task.verified_steps_json = json.dumps(["s1"])
        task.skipped_steps_json = "[]"
        db.commit()
        proj2 = save_plan(db, claim, rev2_archive_s1, expected_revision=1)
        assert proj2.archived_step_ids == ("s1",)
        db.commit()

        # 4) Rev 3 preserves already-archived s1 and archives newly verified s2.
        task = db.get(TaskRecord, task_id)
        assert task is not None
        task.verified_steps_json = json.dumps(["s2"])
        db.commit()
        rev3 = TaskPlanV3(
            task_id=task_id,
            revision=3,
            goal="Verify archival rules",
            summary="Rev 3",
            milestones=(m1_archived, m2_archived, m3_active),
            steps=(s3,),
        )
        proj3 = save_plan(db, claim, rev3, expected_revision=2)
        assert proj3.archived_step_ids == ("s1", "s2")
        db.commit()

        # 5) Belt-and-suspenders: completion_stop_v6 satisfies archived dependencies
        #    without treating archived steps as active step verification.
        report_s2 = VerificationReportV2(
            task_id=task_id,
            plan_revision=2,
            step_id="s2",
            status="passed",
            outcomes=(
                CriterionOutcomeV2(criterion_id="execution_outcome", status="passed"),
            ),
        )
        assert (
            completion_stop_v6(
                plan=rev2_archive_s1,
                step_id="s2",
                report=report_s2,
                verified_step_ids=(),
            )
            is None
        )


def test_plan_revision_is_immutable_and_fenced():
    db = TestSessionLocal()
    try:
        _, _, _, run, claim = _identity(db)

        save_plan(db, claim, _plan(revision=1), expected_revision=0)
        db.commit()
        previous = read_progress(db, run.id)
        assert previous.current_revision == 1
        assert previous.status == "planned"
        assert tuple(step.id for step in previous.steps) == ("inspect",)

        revised = save_plan(
            db,
            claim,
            _plan(revision=2, intent="Produce the revised chart."),
            expected_revision=previous.current_revision,
        )
        db.commit()
        updated = read_progress(db, run.id)
        assert updated.current_revision == previous.current_revision + 1
        assert revised.current_revision == updated.current_revision

        # The same revision cannot be replaced with different content.
        with pytest.raises(TaskStateError) as conflict:
            save_plan(
                db,
                claim,
                _plan(revision=2, intent="Replace the reviewed plan."),
                expected_revision=1,
            )
        assert conflict.value.code in {"plan_conflict", "stale_revision"}
        db.rollback()
        assert read_progress(db, run.id).current_revision == 2

        # A stale expected revision is rejected rather than rebased.
        with pytest.raises(TaskStateError) as stale:
            save_plan(db, claim, _plan(revision=3), expected_revision=1)
        assert stale.value.code == "stale_revision"
        db.rollback()

        # A stale fence cannot write either.
        stale_claim = Claim(
            run_id=claim.run_id,
            fence=0,
            lease_until=claim.lease_until,
            worker_id=claim.worker_id,
            user_id=claim.user_id,
        )
        with pytest.raises(TaskStateError) as fenced:
            save_plan(db, stale_claim, _plan(revision=3), expected_revision=2)
        assert fenced.value.code == "stale_claim"
        db.rollback()
    finally:
        db.close()


def test_committed_operation_is_only_source_of_attempt_outcome():
    db = TestSessionLocal()
    try:
        user, _, _, run, claim = _identity(db)
        save_plan(db, claim, _plan(), expected_revision=0)
        db.commit()

        operation = _operation(db, run, user)
        artifact = _artifact(db, run, operation)
        db.commit()

        progress = record_attempt_result(
            db,
            claim,
            step_id="inspect",
            attempt=1,
            operation_id=operation.id,
        )
        db.commit()

        assert len(progress.steps[0].attempts) == 1
        attempt = progress.steps[0].attempts[0]
        assert attempt.operation_id == operation.id
        assert attempt.status == "succeeded"
        assert attempt.input_digest == operation.arguments_digest
        assert attempt.result_digest == operation.result_digest
        assert attempt.evidence_refs
        assert any(artifact.sha256 in reference for reference in attempt.evidence_refs)
        assert progress.status == "running"
        assert progress.verified_outputs == ()
        assert progress.counters.tool_calls == 1

        stored = read_progress(db, run.id)
        assert stored.steps[0].attempts[0].operation_id == operation.id
    finally:
        db.close()


def test_a_refused_operation_records_an_attempt_with_no_result_to_digest():
    """A tool that refuses leaves a committed failure and nothing to digest.

    Dev-stack QA on 2026-11-11 made this reachable for the first time: the plan's
    ``download_data`` step asked ``download_file`` for a ``.txt`` file, which the
    tool's own contract refuses (only ``.csv`` and ``.json``), so the gateway
    committed ``status="failed"`` with ``result_json`` and ``result_digest`` null
    - there is no result to hash. Reading that outcome is the task's job: the
    switcher turns it into a diagnosis and a bounded repair. Only a succeeded
    operation can require a digest.
    """
    db = TestSessionLocal()
    try:
        user, _, _, run, claim = _identity(db)
        save_plan(db, claim, _plan(), expected_revision=0)
        db.commit()

        refused = _operation(db, run, user, status="failed", result_digest=None)
        db.commit()
        progress = record_attempt_result(
            db, claim, step_id="inspect", attempt=1, operation_id=refused.id
        )
        db.commit()
        attempt = progress.steps[0].attempts[0]
        assert attempt.status == "failed"
        assert attempt.operation_id == refused.id
        assert attempt.result_digest is None
        assert attempt.input_digest == refused.arguments_digest
        assert attempt.evidence_refs

        interrupted = _operation(
            db,
            run,
            user,
            status="cancelled",
            result_digest=None,
            arguments_digest="a" * 64,
        )
        db.commit()
        progress = record_attempt_result(
            db, claim, step_id="inspect", attempt=2, operation_id=interrupted.id
        )
        db.commit()
        second = progress.steps[0].attempts[1]
        assert second.status == "failed"
        assert second.operation_id == interrupted.id
        assert second.result_digest is None
    finally:
        db.close()


def test_stale_identity_map_cannot_hide_committed_operation():
    db = TestSessionLocal()
    try:
        user, _, _, run, claim = _identity(db)
        save_plan(db, claim, _plan(), expected_revision=0)
        db.commit()
        operation = _operation(db, run, user, status="running", result_digest=None)
        db.commit()

        # This session now holds a pre-commit copy of the operation.
        stale = db.get(ToolOperation, operation.id)
        assert stale is not None and stale.status == "running"

        # A worker's committed outcome lands; the identity map is not expired.
        updated = (
            db.query(ToolOperation)
            .filter(ToolOperation.id == operation.id)
            .update(
                {
                    "status": "succeeded",
                    "result_json": '{"ok": true}',
                    "result_digest": "c" * 64,
                },
                synchronize_session=False,
            )
        )
        assert updated == 1
        assert stale.status == "running"
        assert db.get(ToolOperation, operation.id).status == "running"

        progress = record_attempt_result(
            db, claim, step_id="inspect", attempt=1, operation_id=operation.id
        )
        db.commit()
        attempt = progress.steps[0].attempts[0]
        assert attempt.operation_id == operation.id
        assert attempt.status == "succeeded"
        assert attempt.result_digest == "c" * 64
    finally:
        db.close()


def test_duplicate_result_does_not_advance_twice():
    db = TestSessionLocal()
    try:
        user, _, _, run, claim = _identity(db)
        save_plan(db, claim, _plan(), expected_revision=0)
        db.commit()
        operation = _operation(db, run, user)
        _artifact(db, run, operation)
        db.commit()

        record_attempt_result(
            db, claim, step_id="inspect", attempt=1, operation_id=operation.id
        )
        db.commit()
        first_events = (
            db.query(Event)
            .filter(Event.run_id == run.id, Event.type == "task.attempt_recorded")
            .count()
        )
        assert first_events == 1

        # The same committed operation published again is idempotent.
        replay = record_attempt_result(
            db, claim, step_id="inspect", attempt=1, operation_id=operation.id
        )
        db.commit()
        assert len(replay.steps[0].attempts) == 1
        assert len(read_progress(db, run.id).steps[0].attempts) == 1
        replayed_events = (
            db.query(Event)
            .filter(Event.run_id == run.id, Event.type == "task.attempt_recorded")
            .count()
        )
        assert replayed_events == 1

        # The same operation cannot be re-labelled as a second attempt.
        with pytest.raises(TaskStateError) as conflict:
            record_attempt_result(
                db, claim, step_id="inspect", attempt=2, operation_id=operation.id
            )
        assert conflict.value.code == "attempt_conflict"
        db.rollback()

        # A different operation cannot overwrite the recorded ordinal.
        other = _operation(db, run, user, result_digest="9" * 64)
        db.commit()
        with pytest.raises(TaskStateError) as conflicting_ordinal:
            record_attempt_result(
                db, claim, step_id="inspect", attempt=1, operation_id=other.id
            )
        assert conflicting_ordinal.value.code == "attempt_conflict"
        db.rollback()
        assert len(read_progress(db, run.id).steps[0].attempts) == 1
    finally:
        db.close()


def test_operation_scope_outcome_and_artifact_ownership_are_validated():
    db = TestSessionLocal()
    try:
        user, _, _, run, claim = _identity(db)
        _, _, _, other_run, _ = _identity(db)
        save_plan(db, claim, _plan(), expected_revision=0)
        db.commit()

        uncommitted = _operation(db, run, user, status="running", result_digest=None)
        db.commit()
        with pytest.raises(TaskStateError) as pending:
            record_attempt_result(
                db, claim, step_id="inspect", attempt=1, operation_id=uncommitted.id
            )
        assert pending.value.code == "operation_not_committed"
        db.rollback()

        foreign = _operation(db, other_run, user)
        db.commit()
        with pytest.raises(TaskStateError) as scope:
            record_attempt_result(
                db, claim, step_id="inspect", attempt=1, operation_id=foreign.id
            )
        assert scope.value.code == "operation_scope"
        db.rollback()

        wrong_principal = _operation(db, run, user, principal_id=uuid.uuid4())
        db.commit()
        with pytest.raises(TaskStateError) as principal:
            record_attempt_result(
                db, claim, step_id="inspect", attempt=1, operation_id=wrong_principal.id
            )
        assert principal.value.code == "operation_scope"
        db.rollback()

        no_result = _operation(db, run, user, result_digest=None)
        db.commit()
        with pytest.raises(TaskStateError) as missing:
            record_attempt_result(
                db, claim, step_id="inspect", attempt=1, operation_id=no_result.id
            )
        assert missing.value.code == "operation_incomplete"
        db.rollback()

        foreign_artifact = _operation(db, run, user)
        artifact = _artifact(db, run, foreign_artifact)
        artifact.conversation_id = other_run.conversation_id
        db.commit()
        with pytest.raises(TaskStateError) as ownership:
            record_attempt_result(
                db,
                claim,
                step_id="inspect",
                attempt=1,
                operation_id=foreign_artifact.id,
            )
        assert ownership.value.code == "artifact_scope"
        db.rollback()

        unknown_step = _operation(db, run, user)
        db.commit()
        with pytest.raises(TaskStateError) as step:
            record_attempt_result(
                db, claim, step_id="render", attempt=1, operation_id=unknown_step.id
            )
        assert step.value.code == "step_unknown"
        db.rollback()
    finally:
        db.close()


def test_plan_state_rolls_back_with_its_public_event():
    db = TestSessionLocal()
    try:
        _, _, _, run, claim = _identity(db)
        run_id = run.id
        save_plan(db, claim, _plan(), expected_revision=0)
        db.flush()
        assert db.query(Event).filter(Event.run_id == run_id).count() == 1
    finally:
        db.rollback()
        db.close()

    fresh = TestSessionLocal()
    try:
        assert fresh.query(TaskRecord).filter(TaskRecord.run_id == run_id).count() == 0
        assert fresh.query(Event).filter(Event.run_id == run_id).count() == 0
    finally:
        fresh.close()


def test_open_decision_and_decision_command_uniqueness():
    db = TestSessionLocal()
    try:
        _, _, _, run, claim = _identity(db)
        save_plan(db, claim, _plan(), expected_revision=0)
        db.commit()
        task = db.query(TaskRecord).filter(TaskRecord.run_id == run.id).one()
        expires_at = datetime.now(UTC) + timedelta(hours=24)
        decision = TaskDecisionRecord(
            task_id=task.id,
            run_id=run.id,
            request_id=uuid.uuid4(),
            kind="plan_confirmation",
            plan_revision=1,
            expected_digest="a" * 64,
            state="open",
            request_json="{}",
            expires_at=expires_at,
        )
        db.add(decision)
        db.commit()

        db.add(
            TaskDecisionRecord(
                task_id=task.id,
                run_id=run.id,
                request_id=uuid.uuid4(),
                kind="clarification",
                plan_revision=1,
                expected_digest="a" * 64,
                state="open",
                request_json="{}",
                expires_at=expires_at,
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()

        db.add(
            TaskDecisionCommandRecord(
                task_id=task.id,
                run_id=run.id,
                decision_id=decision.id,
                client_request_id=uuid.uuid4(),
                request_id=decision.request_id,
                action="confirm",
                plan_revision=1,
                expected_digest="a" * 64,
                result_json="{}",
            )
        )
        db.commit()

        db.add(
            TaskDecisionCommandRecord(
                task_id=task.id,
                run_id=run.id,
                decision_id=decision.id,
                client_request_id=uuid.uuid4(),
                request_id=decision.request_id,
                action="confirm",
                plan_revision=1,
                expected_digest="a" * 64,
                result_json="{}",
            )
        )
        # A different client_request_id is a different command.
        db.commit()
        db.query(TaskDecisionCommandRecord).filter(
            TaskDecisionCommandRecord.run_id == run.id
        ).delete()
        db.commit()
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Migration behavior
# ---------------------------------------------------------------------------


def _alembic_ini(tmp_path: Path, db_path: Path) -> Path:
    api_root = Path(__file__).parents[1]
    path = tmp_path / "alembic.ini"
    path.write_text(
        f"""[alembic]
script_location = {api_root / "alembic"}
sqlalchemy.url = sqlite:///{db_path}

[loggers]
keys = root,sqlalchemy,alembic
[handlers]
keys = console
[formatters]
keys = generic
[logger_root]
level = WARN
handlers = console
[logger_sqlalchemy]
level = WARN
handlers =
qualname = sqlalchemy.engine
[logger_alembic]
level = INFO
handlers =
qualname = alembic
[handler_console]
class = StreamHandler
args = (sys.stderr,)
level = NOTSET
formatter = generic
[formatter_generic]
format = %(levelname)-5.5s [%(name)s] %(message)s
datefmt = %H:%M:%S
"""
    )
    return path


def _run_alembic(ini: Path, *args: str) -> subprocess.CompletedProcess:
    api_root = Path(__file__).parents[1]
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(ini), *args],
        cwd=api_root,
        env={"PYTHONPATH": str(api_root / "src"), "ALEMBIC_CONFIG": str(ini)},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _seed_legacy_allowance_043(engine, *, active=False, reservation=False):
    with engine.begin() as connection:
        connection.execute(
            text("CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)")
        )
        connection.execute(text("INSERT INTO alembic_version VALUES ('planning043')"))
        connection.execute(text("CREATE TABLE runs (id TEXT PRIMARY KEY)"))
        connection.execute(
            text(
                "CREATE TABLE task_allowances ("
                "task_id TEXT PRIMARY KEY, base_json TEXT NOT NULL, "
                "consumed_json TEXT NOT NULL, reserved_json TEXT NOT NULL, "
                "usage_json TEXT NOT NULL, revision INTEGER NOT NULL, count INTEGER NOT NULL, "
                "active_started_at TEXT, active_deadline_at TEXT, active_ms INTEGER NOT NULL)"
            )
        )
        connection.execute(
            text(
                "CREATE TABLE task_work_reservations ("
                "id TEXT PRIMARY KEY, task_id TEXT NOT NULL, reservation_key TEXT NOT NULL, "
                "charge_json TEXT NOT NULL, created_at TEXT NOT NULL, "
                "CONSTRAINT uq_task_work_reservation_key UNIQUE(task_id, reservation_key))"
            )
        )
        connection.execute(
            text(
                "INSERT INTO task_allowances VALUES "
                "('task-1', '{}', :consumed, '{}', '{}', 1, 1, "
                ":started, :deadline, 37)"
            ),
            {
                "consumed": '{"tool_calls":2}',
                "started": "2026-01-01T00:00:00" if active else None,
                "deadline": "2026-01-01T01:00:00" if active else None,
            },
        )
        if reservation:
            connection.execute(
                text(
                    "INSERT INTO task_work_reservations "
                    "VALUES ('reservation-1', 'task-1', 'key-1', '{}', '2026-01-01')"
                )
            )


def test_planning044_upgrades_populated_legacy_allowance_without_data_loss(tmp_path):
    db_path = tmp_path / "legacy-allowance-043.db"
    ini = _alembic_ini(tmp_path, db_path)
    engine = create_engine(f"sqlite:///{db_path}")
    _seed_legacy_allowance_043(engine)

    result = _run_alembic(ini, "upgrade", "planning044")
    assert result.returncode == 0, result.stderr
    with engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT active_ms, consumed_json, active_run_id, active_fence "
                "FROM task_allowances WHERE task_id='task-1'"
            )
        ).one()
        assert row.active_ms == 37
        assert row.consumed_json == '{"tool_calls":2}'
        assert row.active_run_id is None and row.active_fence is None
        assert "run_id" in {
            item["name"]
            for item in inspect(engine).get_columns("task_work_reservations")
        }
        assert (
            connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
            == "planning044"
        )
    engine.dispose()


def test_planning044_downgrade_restores_legacy_shape_without_losing_counters(tmp_path):
    db_path = tmp_path / "legacy-allowance-044-downgrade.db"
    ini = _alembic_ini(tmp_path, db_path)
    engine = create_engine(f"sqlite:///{db_path}")
    _seed_legacy_allowance_043(engine)
    assert _run_alembic(ini, "upgrade", "planning044").returncode == 0

    downgraded = _run_alembic(ini, "downgrade", "planning043")
    assert downgraded.returncode == 0, downgraded.stderr
    with engine.connect() as connection:
        row = connection.execute(
            text("SELECT active_ms, consumed_json FROM task_allowances")
        ).one()
        assert row.active_ms == 37
        assert row.consumed_json == '{"tool_calls":2}'
        assert "active_run_id" not in {
            item["name"] for item in inspect(engine).get_columns("task_allowances")
        }
        assert "active_fence" not in {
            item["name"] for item in inspect(engine).get_columns("task_allowances")
        }
        assert "run_id" not in {
            item["name"]
            for item in inspect(engine).get_columns("task_work_reservations")
        }
        assert (
            connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
            == "planning043"
        )
    engine.dispose()


@pytest.mark.parametrize(
    ("active", "reservation", "message"),
    [
        (True, False, "open active intervals with unknown run/fence provenance"),
        (False, True, "reservations with unknown run provenance"),
    ],
)
def test_planning044_refuses_unknown_legacy_provenance_without_mutation(
    tmp_path, active, reservation, message
):
    db_path = tmp_path / f"legacy-refusal-{active}-{reservation}.db"
    ini = _alembic_ini(tmp_path, db_path)
    engine = create_engine(f"sqlite:///{db_path}")
    _seed_legacy_allowance_043(engine, active=active, reservation=reservation)

    result = _run_alembic(ini, "upgrade", "planning044")
    assert result.returncode != 0
    assert message in result.stderr
    with engine.connect() as connection:
        allowance = connection.execute(
            text("SELECT active_ms, active_started_at FROM task_allowances")
        ).one()
        assert allowance.active_ms == 37
        assert (allowance.active_started_at is not None) is active
        assert "active_run_id" not in {
            item["name"] for item in inspect(engine).get_columns("task_allowances")
        }
        assert connection.execute(
            text("SELECT COUNT(*) FROM task_work_reservations")
        ).scalar_one() == int(reservation)
        assert (
            connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
            == "planning043"
        )
    engine.dispose()


def _seed_legacy_run(engine) -> str:
    with engine.begin() as connection:
        user_id = "10000000-0000-0000-0000-000000000001"
        project_id = "20000000-0000-0000-0000-000000000001"
        conversation_id = "30000000-0000-0000-0000-000000000001"
        run_id = "40000000-0000-0000-0000-000000000001"
        connection.execute(
            text(
                "INSERT INTO users (id, username, email, password_hash) "
                "VALUES (:id, 'phase7a-user', 'phase7a@example.test', 'hash')"
            ),
            {"id": user_id},
        )
        connection.execute(
            text(
                "INSERT INTO projects (id, owner_user_id, name) "
                "VALUES (:id, :owner, 'phase7a')"
            ),
            {"id": project_id, "owner": user_id},
        )
        connection.execute(
            text(
                "INSERT INTO conversations (id, user_id, project_id, title) "
                "VALUES (:id, :user, :project, 'legacy')"
            ),
            {"id": conversation_id, "user": user_id, "project": project_id},
        )
        connection.execute(
            text(
                "INSERT INTO runs (id, conversation_id, project_id, status) "
                "VALUES (:id, :conversation, :project, 'completed')"
            ),
            {"id": run_id, "conversation": conversation_id, "project": project_id},
        )
    return run_id


def test_recovery_migration_guard_matrix_sqlite(tmp_path):
    from tests.task_recovery_migration_support import check_guards

    db_path = tmp_path / "guard-matrix.db"
    ini = _alembic_ini(tmp_path, db_path)
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        check_guards(engine, ini, _run_alembic)
    finally:
        engine.dispose()


def test_recovery_downgrade_waits_for_sqlite_writer_before_checking(tmp_path):
    from tests.task_recovery_migration_support import seed_032

    db_path = tmp_path / "concurrent.db"
    ini = _alembic_ini(tmp_path, db_path)
    assert _run_alembic(ini, "upgrade", "phase7a032").returncode == 0
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        seed_032(engine)
        assert _run_alembic(ini, "upgrade", "phase7a034").returncode == 0
        with engine.connect() as writer:
            writer.exec_driver_sql("BEGIN IMMEDIATE")
            writer.execute(
                text("UPDATE task_records SET skipped_steps_json = :value"),
                {"value": '["inspect"]'},
            )
            api_root = Path(__file__).parents[1]
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "alembic",
                    "-c",
                    str(ini),
                    "downgrade",
                    "phase7a033",
                ],
                cwd=api_root,
                env={"PYTHONPATH": str(api_root / "src"), "ALEMBIC_CONFIG": str(ini)},
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                time.sleep(1)
                assert process.poll() is None
                writer.commit()
                _, stderr = process.communicate(timeout=30)
                assert process.returncode != 0
                assert "cannot downgrade: recovery data would be lost" in stderr
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate()
        with engine.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT skipped_steps_json FROM task_records")
                ).scalar_one()
                == '["inspect"]'
            )
            assert (
                conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == "phase7a034"
            )
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "table,column,value,needle,replacement,target",
    [
        (
            "task_records",
            "skipped_steps_json",
            '["inspect"]',
            "skipped_steps_json != '[]'",
            "1 = 0",
            "phase7a033",
        ),
        (
            "task_records",
            "call_bindings_json",
            '["binding"]',
            "call_bindings_json != '[]'",
            "1 = 0",
            "phase7a033",
        ),
        (
            "task_decisions",
            "kind",
            "recovery",
            "WHERE kind = 'recovery'",
            "WHERE 1 = 0",
            "phase7a033",
        ),
        *[
            (
                "task_decision_commands",
                "action",
                action,
                "WHERE action IN ('abort', 'repeat_step', 'continue_next')",
                "WHERE action IN ("
                + ", ".join(
                    repr(a)
                    for a in ("abort", "repeat_step", "continue_next")
                    if a != action
                )
                + ")",
                "phase7a033",
            )
            for action in ("abort", "repeat_step", "continue_next")
        ],
        *[
            (table, column, 0, f'        ("{table}", "{column}"),\n', "", "phase7a032")
            for table, column in (
                ("task_records", "current_revision"),
                ("task_decisions", "plan_revision"),
                ("task_decision_commands", "plan_revision"),
            )
        ],
    ],
)
def test_guard_matrix_detects_missing_guard_in_isolated_copy(
    tmp_path, table, column, value, needle, replacement, target
):
    from tests.task_recovery_migration_support import (
        assert_guard_refuses,
        seed_032,
        set_value,
    )

    api_root = Path(__file__).parents[1]
    copied = tmp_path / "isolated" / "alembic"
    copied.parent.mkdir()
    shutil.copytree(
        api_root / "alembic",
        copied,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    db_path = tmp_path / "mutation.db"
    ini = _alembic_ini(tmp_path, db_path)
    ini.write_text(ini.read_text().replace(str(api_root / "alembic"), str(copied)))
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        assert _run_alembic(ini, "upgrade", "phase7a032").returncode == 0
        seed_032(engine)
        assert _run_alembic(ini, "upgrade", "phase7a034").returncode == 0
        if target == "phase7a032":
            assert _run_alembic(ini, "downgrade", "phase7a033").returncode == 0
        set_value(engine, table, column, value)
        filename = (
            "034_phase7a_recovery_decisions.py"
            if target == "phase7a033"
            else "033_phase7a_preplan_decisions.py"
        )
        migration = copied / "versions" / filename
        source = migration.read_text()
        assert source.count(needle) == 1
        migration.write_text(source.replace(needle, replacement))
        message = (
            "cannot downgrade: recovery data would be lost"
            if target == "phase7a033"
            else "cannot downgrade: revision-zero task data exists"
        )
        with pytest.raises(AssertionError) as detected:
            assert_guard_refuses(engine, ini, _run_alembic, target, message)
        if column in {"skipped_steps_json", "call_bindings_json"}:
            assert "downgrade unexpectedly succeeded" in str(detected.value)
        else:
            assert "downgrade failed without the intended guard" in str(detected.value)
            assert "CHECK constraint failed" in str(detected.value)
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "column,value",
    [
        ("skipped_steps_json", '["inspect"]'),
        ("call_bindings_json", '[{"logical_call_id":"model:1:call:0"}]'),
    ],
)
def test_recovery_downgrade_rejects_persisted_progress(tmp_path, column, value):
    db_path = tmp_path / "guard.db"
    ini = _alembic_ini(tmp_path, db_path)
    assert _run_alembic(ini, "upgrade", "planning043").returncode == 0
    engine = create_engine(f"sqlite:///{db_path}")
    run_id = _seed_legacy_run(engine)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO task_records (id, run_id, project_id, conversation_id, initiator_id, "
                f"{column}) VALUES (:id, :run, :project, :conversation, :user, :value)"
            ),
            {
                "id": "50000000-0000-0000-0000-000000000001",
                "run": run_id,
                "project": "20000000-0000-0000-0000-000000000001",
                "conversation": "30000000-0000-0000-0000-000000000001",
                "user": "10000000-0000-0000-0000-000000000001",
                "value": value,
            },
        )
    result = _run_alembic(ini, "downgrade", "phase7a033")
    assert result.returncode != 0
    assert "recovery data would be lost" in result.stderr
    with engine.connect() as connection:
        assert (
            connection.execute(text(f"SELECT {column} FROM task_records")).scalar_one()
            == value
        )
    engine.dispose()


def test_upgrade_keeps_old_history_without_fabricating_tasks(tmp_path):
    db_path = tmp_path / "phase7a-history.db"
    ini = _alembic_ini(tmp_path, db_path)
    assert _run_alembic(ini, "upgrade", "phase6b030").returncode == 0
    engine = create_engine(f"sqlite:///{db_path}")
    run_id = _seed_legacy_run(engine)

    upgraded = _run_alembic(ini, "upgrade", "head")
    assert upgraded.returncode == 0, upgraded.stderr

    with engine.begin() as connection:
        legacy = connection.execute(
            text("SELECT status, graph_version FROM runs WHERE id=:id"),
            {"id": run_id},
        ).one()
        assert legacy.status == "completed"
        assert legacy.graph_version == 1
        task_count = connection.execute(
            text("SELECT COUNT(*) FROM task_records")
        ).scalar_one()
        assert task_count == 0
        revision = connection.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar_one()
        # The leg upgrades to the installed head, which this runtime's
        # workspace-layout migration moved to planning050.
        assert revision == "planning050"

        # The nonterminal waiting statuses fit the existing 20-character column.
        for status in ("waiting_plan", "waiting_input", "waiting_config"):
            connection.execute(
                text("UPDATE runs SET status=:status WHERE id=:id"),
                {"status": status, "id": run_id},
            )
    tables = set(inspect(engine).get_table_names())
    assert {
        "task_records",
        "task_plans",
        "task_step_attempts",
        "task_decisions",
        "task_decision_commands",
    } <= tables
    engine.dispose()


def test_downgrade_refuses_v5_rows(tmp_path):
    db_path = tmp_path / "phase7a-downgrade.db"
    ini = _alembic_ini(tmp_path, db_path)
    assert _run_alembic(ini, "upgrade", "planning043").returncode == 0
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as connection:
        user_id = "10000000-0000-0000-0000-000000000002"
        project_id = "20000000-0000-0000-0000-000000000002"
        conversation_id = "30000000-0000-0000-0000-000000000002"
        run_id = "40000000-0000-0000-0000-000000000002"
        connection.execute(
            text(
                "INSERT INTO users (id, username, email, password_hash) "
                "VALUES (:id, 'phase7a-v5', 'phase7a-v5@example.test', 'hash')"
            ),
            {"id": user_id},
        )
        connection.execute(
            text(
                "INSERT INTO projects (id, owner_user_id, name) "
                "VALUES (:id, :owner, 'phase7a v5')"
            ),
            {"id": project_id, "owner": user_id},
        )
        connection.execute(
            text(
                "INSERT INTO conversations (id, user_id, project_id, title) "
                "VALUES (:id, :user, :project, 'v5')"
            ),
            {"id": conversation_id, "user": user_id, "project": project_id},
        )
        connection.execute(
            text(
                "INSERT INTO runs (id, conversation_id, project_id, status, kind, graph_version) "
                "VALUES (:id, :conversation, :project, 'running', 'chat', 5)"
            ),
            {"id": run_id, "conversation": conversation_id, "project": project_id},
        )

    downgraded = _run_alembic(ini, "downgrade", "phase6b030")
    assert downgraded.returncode != 0
    assert "refusing to downgrade" in downgraded.stderr.lower()
    engine.dispose()


def test_downgrade_cleans_up_when_no_v5_rows_exist(tmp_path):
    db_path = tmp_path / "phase7a-empty-downgrade.db"
    ini = _alembic_ini(tmp_path, db_path)
    assert _run_alembic(ini, "upgrade", "planning043").returncode == 0
    downgraded = _run_alembic(ini, "downgrade", "phase6b030")
    assert downgraded.returncode == 0, downgraded.stderr
    engine = create_engine(f"sqlite:///{db_path}")
    assert "task_records" not in set(inspect(engine).get_table_names())
    with engine.connect() as connection:
        revision = connection.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar_one()
        assert revision == "phase6b030"
    engine.dispose()


@pytest.mark.parametrize(
    "table,fragment",
    [
        ("conversation_sessions", "conversation-session"),
        ("session_checkpoint_receipts", "checkpoint-receipt"),
        ("session_entries", "session-entry"),
        ("session_stage_records", "stage-record"),
    ],
)
def test_planning039_downgrade_refuses_owned_session_rows_without_mutation(
    tmp_path, table, fragment
):
    db_path = tmp_path / f"session-guard-039-{table}.db"
    ini = _alembic_ini(tmp_path, db_path)
    assert _run_alembic(ini, "upgrade", "planning039").returncode == 0
    engine = create_engine(f"sqlite:///{db_path}")
    session_id = "60000000-0000-0000-0000-000000000001"
    if table == "conversation_sessions":
        statement = (
            "INSERT INTO conversation_sessions (id, conversation_id, project_id, "
            "epoch, graph_version, state_version, input_frontier, status) "
            "VALUES (:session, '20000000-0000-0000-0000-000000000001', "
            "'30000000-0000-0000-0000-000000000001', 1, 6, 1, 0, 'active')"
        )
    elif table == "session_checkpoint_receipts":
        statement = (
            "INSERT INTO session_checkpoint_receipts "
            "(id, session_id, parent_checkpoint_id, checkpoint_id, write_digest, "
            "checkpoint_digest, accepted_at) "
            "VALUES ('71000000-0000-0000-0000-000000000001', :session, NULL, "
            "'checkpoint-1', 'write-digest', 'checkpoint-digest', "
            "'2026-01-01T00:00:00')"
        )
    elif table == "session_entries":
        statement = (
            "INSERT INTO session_entries (id, session_id, stable_id, sequence, "
            "provenance) VALUES (:session, :session, 'stable-1', 0, 'seed')"
        )
    else:
        statement = (
            "INSERT INTO session_stage_records (id, session_id, stage_key, digest) "
            "VALUES (:session, :session, 'stage-1', 'd1')"
        )
    with engine.begin() as connection:
        connection.execute(text(statement), {"session": session_id})

    result = _run_alembic(ini, "downgrade", "inbox038")
    assert result.returncode != 0
    assert "refusing to downgrade" in result.stderr.lower()
    assert fragment in result.stderr.lower()
    with engine.connect() as connection:
        assert (
            connection.execute(
                text(f"SELECT COUNT(*) FROM {table}")
            ).scalar_one()
            == 1
        )
        assert (
            connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
            == "planning039"
        )
    engine.dispose()


def test_planning039_downgrade_drops_empty_session_tables(tmp_path):
    db_path = tmp_path / "session-clean-039.db"
    ini = _alembic_ini(tmp_path, db_path)
    assert _run_alembic(ini, "upgrade", "planning039").returncode == 0
    downgraded = _run_alembic(ini, "downgrade", "inbox038")
    assert downgraded.returncode == 0, downgraded.stderr
    engine = create_engine(f"sqlite:///{db_path}")
    assert (
        {
            "conversation_sessions",
            "session_checkpoint_receipts",
            "session_entries",
            "session_stage_records",
        }
        .isdisjoint(set(inspect(engine).get_table_names()))
    )
    with engine.connect() as connection:
        assert (
            connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
            == "inbox038"
        )
    engine.dispose()


@pytest.mark.parametrize(
    "table,fragment",
    [
        ("task_allowances", "task allowance"),
        ("task_work_reservations", "work-reservation"),
    ],
)
def test_planning043_downgrade_refuses_owned_allowance_rows_without_mutation(
    tmp_path, table, fragment
):
    db_path = tmp_path / f"allowance-guard-043-{table}.db"
    ini = _alembic_ini(tmp_path, db_path)
    assert _run_alembic(ini, "upgrade", "planning043").returncode == 0
    engine = create_engine(f"sqlite:///{db_path}")
    task_id = "50000000-0000-0000-0000-000000000001"
    if table == "task_allowances":
        statement = (
            "INSERT INTO task_allowances (task_id, base_json, consumed_json, "
            "reserved_json, usage_json, revision, count, active_ms) "
            "VALUES (:task, '{}', '{}', '{}', '{}', 1, 1, 0)"
        )
    else:
        statement = (
            "INSERT INTO task_work_reservations (id, task_id, run_id, "
            "reservation_key, charge_json, created_at) "
            "VALUES ('70000000-0000-0000-0000-000000000001', :task, "
            "'40000000-0000-0000-0000-000000000001', 'key-1', '{}', "
            "'2026-01-01T00:00:00')"
        )
    with engine.begin() as connection:
        connection.execute(text(statement), {"task": task_id})

    result = _run_alembic(ini, "downgrade", "planning042")
    assert result.returncode != 0
    assert "refusing to downgrade" in result.stderr.lower()
    assert fragment in result.stderr.lower()
    with engine.connect() as connection:
        assert (
            connection.execute(
                text(f"SELECT COUNT(*) FROM {table}")
            ).scalar_one()
            == 1
        )
        assert (
            connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
            == "planning043"
        )
    engine.dispose()


def test_planning043_downgrade_drops_empty_allowance_tables(tmp_path):
    db_path = tmp_path / "allowance-clean-043.db"
    ini = _alembic_ini(tmp_path, db_path)
    assert _run_alembic(ini, "upgrade", "planning043").returncode == 0
    downgraded = _run_alembic(ini, "downgrade", "planning042")
    assert downgraded.returncode == 0, downgraded.stderr
    engine = create_engine(f"sqlite:///{db_path}")
    assert {
        "task_allowances",
        "task_work_reservations",
    }.isdisjoint(set(inspect(engine).get_table_names()))
    with engine.connect() as connection:
        assert (
            connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
            == "planning042"
        )
    engine.dispose()
