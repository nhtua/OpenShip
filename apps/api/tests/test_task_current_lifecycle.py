from __future__ import annotations

import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import update

from src.openship.auth.models import User
from src.openship.capabilities.contracts import canonical_digest
from src.openship.chat.models import Conversation
from src.openship.execution.models import ToolOperation
from src.openship.runs.models import Event, Run, RunJob
from src.openship.runs.queue import Claim
from src.openship.runs.sessions.models import ConversationSession
from src.openship.runs.task_graph import _committed_steps, _pending_step
from src.openship.runs.tasks.contracts import (
    TaskAssessment,
    TaskCallBinding,
    TaskCounters,
    TaskProgress,
    TaskStep,
)
from src.openship.runs.tasks.inference import _plan_of
from src.openship.runs.tasks.models import (
    TaskRecord,
    TaskRepairCycle,
)
from src.openship.runs.tasks.projections import read_task_summary
from src.openship.runs.tasks.recovery import (
    capture_recovery_evidence,
    prepare_task_recovery,
    reconcile_task_projection,
)
from src.openship.runs.tasks.state import (
    TaskStateError,
    read_plan,
    read_progress,
    record_attempt_result,
    record_task_call,
    record_verification,
    save_plan,
)
from src.openship.runs.tasks.task_context import TaskExecutionContext
from src.openship.runs.tasks.v6_contracts import (
    ConversationEpisodeLimits,
    ExecutionConfigV6,
)
from src.openship.runs.tasks.verification import verify_step
from src.openship.sandboxes.profile_schema import ProfileCatalog, catalog_digest
from src.openship.workspace.models import Project
from tests.conftest import TestSessionLocal


def _execution(*, run_id, project_id, conversation_id, user_id):
    catalog = ProfileCatalog.model_validate({"schema_version": 1, "profiles": {}})
    from src.openship.runs.tasks.contracts import TaskContext

    return ExecutionConfigV6(
        runtime_generation="v6-native-1",
        session_id=uuid.uuid4(),
        session_epoch=3,
        input_frontier=2,
        allowed_capabilities=(),
        aws_read_catalog_digest="a" * 64,
        task_context=TaskContext(
            root_run_id=run_id,
            project_id=project_id,
            conversation_id=conversation_id,
            initiator_id=user_id,
            scope="conversation",
            mode="copilot",
            graph_version=6,
            original_intent="Inspect the supplied data.",
        ),
        profile_catalog=catalog,
        profile_catalog_digest=catalog_digest(catalog),
        episode_limits=ConversationEpisodeLimits(
            max_plan_steps=9,
            max_tool_calls=10,
            max_model_turns=20,
            max_generation_attempts=24,
            max_output_tokens=48000,
        ),
    )


def _identity(db):
    suffix = uuid.uuid4().hex[:12]
    user = User(
        username=f"currenttask_{suffix}",
        email=f"currenttask_{suffix}@example.test",
        password_hash="hash",
    )
    db.add(user)
    db.flush()
    project = Project(owner_user_id=user.id, name=f"current task {suffix}")
    db.add(project)
    db.flush()
    conversation = Conversation(
        user_id=user.id, project_id=project.id, title="current task"
    )
    db.add(conversation)
    db.flush()
    run = Run(
        conversation_id=conversation.id,
        project_id=project.id,
        status="running",
        kind="chat",
        graph_version=6,
        fence=1,
    )
    db.add(run)
    db.flush()
    session_id = uuid.uuid4()
    db.add(
        ConversationSession(
            id=session_id,
            conversation_id=conversation.id,
            project_id=project.id,
            epoch=3,
            graph_version=6,
            state_version=1,
            owner_run_id=run.id,
            owner_fence=1,
        )
    )
    db.flush()
    lease_until = datetime.now(UTC) + timedelta(minutes=5)
    job = RunJob(
        run_id=run.id,
        fence=1,
        owner_id="current-task-worker",
        lease_until=lease_until,
    )
    db.add(job)
    db.flush()
    claim = Claim(
        run_id=run.id,
        fence=1,
        lease_until=lease_until,
        worker_id=job.owner_id,
        user_id=user.id,
    )
    execution = _execution(
        run_id=run.id,
        project_id=project.id,
        conversation_id=conversation.id,
        user_id=user.id,
    )
    execution = execution.model_copy(update={"session_id": session_id})
    run.execution_configuration = execution.model_dump_json()
    context = TaskExecutionContext.from_admitted(
        run_id=run.id,
        execution=execution,
        task_id=None,
    )
    db.commit()
    return user, project, conversation, run, claim, execution, context


def test_admitted_plan_persists_and_reloads_for_successor_membership():
    from src.openship.capabilities.contracts import CapabilityRef

    capability = CapabilityRef(
        id="python_execute", version="1.0.0", manifest_digest="b" * 64
    )
    progress = TaskProgress(
        current_revision=0,
        status="unknown",
        attempts=(),
        verified_outputs=(),
        verified_steps=(),
        skipped_steps=(),
        call_bindings=(),
        pending_decision=None,
        counters=TaskCounters(),
        last_disposition="none",
    )
    with TestSessionLocal() as db:
        _, project, conversation, run, claim, execution, context = _identity(db)
        execution = execution.model_copy(update={"allowed_capabilities": (capability,)})
        run.execution_configuration = execution.model_dump_json()
        db.flush()
        context = TaskExecutionContext.from_admitted(
            run_id=run.id, execution=execution, task_id=None
        )
        db.commit()
        plan = _plan_of(
            {
                "plan": {
                    "intent": "Inspect the supplied data.",
                    "steps": [
                        {
                            "id": "source_result",
                            "intent": "Read the committed source result.",
                            "depends_on": [],
                            "capability": "python_execute",
                            "profile_id": None,
                            "expected_outputs": [],
                            "completion_checks": ["source result is readable"],
                        },
                        {
                            "id": "inspect",
                            "intent": "Inspect the source.",
                            "depends_on": ["source_result"],
                            "capability": "python_execute",
                            "profile_id": None,
                            "expected_outputs": [],
                            "completion_checks": ["the result is valid"],
                        },
                        {
                            "id": "summary",
                            "intent": "Publish a summary.",
                            "depends_on": ["inspect"],
                            "capability": "python_execute",
                            "profile_id": None,
                            "expected_outputs": ["summary.json"],
                            "completion_checks": ["summary exists"],
                        },
                    ],
                }
            },
            execution,
            progress,
        )
        assert plan.steps[0].capability == capability
        save_plan(db, claim, plan, expected_revision=0, context=context)
        task = db.query(TaskRecord).filter_by(run_id=run.id).one()
        from src.openship.runs.tasks.models import TaskRunBinding

        assert (
            db.query(TaskRunBinding).filter_by(run_id=run.id, task_id=task.id).one()
            is not None
        )
        origin_cycle = (
            db.query(TaskRepairCycle).filter_by(task_id=task.id, ordinal=1).one()
        )
        origin_context = TaskExecutionContext.from_admitted(
            run_id=run.id,
            execution=execution,
            task_id=task.id,
            plan_revision=plan.revision,
            plan_digest=plan.digest,
            cycle_id=origin_cycle.id,
            cycle_ordinal=origin_cycle.ordinal,
            cycle_total_attempts=origin_cycle.total_attempts,
        )
        record_task_call(
            db,
            claim,
            binding=TaskCallBinding(
                run_id=run.id,
                plan_revision=plan.revision,
                step_id="source_result",
                attempt=1,
                logical_call_id="model:1:call:0",
            ),
            context=origin_context,
        )
        origin_result = {"ok": True}
        origin_operation = ToolOperation(
            run_id=run.id,
            project_id=project.id,
            conversation_id=conversation.id,
            principal_id=claim.user_id,
            logical_call_id="model:1:call:0",
            capability_id="python_execute",
            capability_version="1.0.0",
            manifest_digest=capability.manifest_digest,
            arguments_json="{}",
            arguments_digest="1" * 64,
            request_digest="2" * 64,
            input_artifact_refs="[]",
            configuration_revision="1",
            execution_bundle_digest="3" * 64,
            status="succeeded",
            result_json=json.dumps(origin_result),
            result_digest=canonical_digest(origin_result),
            output_artifact_ids="[]",
        )
        db.add(origin_operation)
        db.flush()
        db.commit()
        record_attempt_result(
            db,
            claim,
            step_id="source_result",
            attempt=1,
            operation_id=origin_operation.id,
            context=origin_context,
        )
        source_report = verify_step(
            db,
            run_id=run.id,
            step_id="source_result",
            assessment=TaskAssessment(
                classification="task", explanation="Validate committed source result."
            ),
            context=origin_context,
        )
        assert source_report.passed is True
        record_verification(
            db,
            claim,
            step_id="source_result",
            report=source_report,
            context=origin_context,
        )
        record_task_call(
            db,
            claim,
            binding=TaskCallBinding(
                run_id=run.id,
                plan_revision=plan.revision,
                step_id="inspect",
                attempt=1,
                logical_call_id="model:1:call:1",
            ),
            context=origin_context,
        )
        origin_unsettled_operation = ToolOperation(
            run_id=run.id,
            project_id=project.id,
            conversation_id=conversation.id,
            principal_id=claim.user_id,
            logical_call_id="model:1:call:1",
            capability_id="python_execute",
            capability_version="1.0.0",
            manifest_digest=capability.manifest_digest,
            arguments_json="{}",
            arguments_digest="a" * 64,
            request_digest="b" * 64,
            input_artifact_refs="[]",
            configuration_revision="1",
            execution_bundle_digest="c" * 64,
            status="admitted",
            result_json=None,
            result_digest=None,
            output_artifact_ids="[]",
        )
        db.add(origin_unsettled_operation)
        db.flush()
        db.commit()

        run.status = "completed"
        successor = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            status="running",
            kind="chat",
            graph_version=6,
            fence=1,
        )
        db.add(successor)
        db.flush()
        session = db.get(ConversationSession, context.session_id)
        session.owner_run_id = successor.id
        session.owner_fence = 1
        successor_lease = datetime.now(UTC) + timedelta(minutes=5)
        db.add(
            RunJob(
                run_id=successor.id,
                fence=1,
                owner_id="successor-worker",
                lease_until=successor_lease,
            )
        )
        successor_claim = Claim(
            run_id=successor.id,
            fence=1,
            lease_until=successor_lease,
            worker_id="successor-worker",
            user_id=claim.user_id,
        )
        from src.openship.runs.tasks.v6_state import bind_task_run

        bind_task_run(db, task_id=task.id, run_id=successor.id)
        successor_execution = execution.model_copy(
            update={
                "task_context": execution.task_context.model_copy(
                    update={"root_run_id": run.id}
                )
            }
        )
        successor.execution_configuration = successor_execution.model_dump_json()
        successor_context = TaskExecutionContext.from_admitted(
            run_id=successor.id,
            execution=successor_execution,
            task_id=task.id,
            plan_revision=plan.revision,
            plan_digest=plan.digest,
            cycle_id=origin_cycle.id,
            cycle_ordinal=origin_cycle.ordinal,
            cycle_total_attempts=origin_cycle.total_attempts,
        )
        db.commit()
        with TestSessionLocal() as fresh:
            assert read_plan(fresh, context=successor_context) == plan
            fresh_projection = read_progress(fresh, context=successor_context)
            assert fresh_projection.current_revision == plan.revision
            assert any(item.run_id == run.id for item in fresh_projection.call_bindings)
            assert _pending_step(
                plan, {}, fresh_projection, _committed_steps(fresh_projection)
            ) == (1, "inspect")
        projected = read_progress(db, context=successor_context)
        with pytest.raises(TaskStateError, match="membership"):
            read_plan(db, successor.id)
        with pytest.raises(TaskStateError, match="membership"):
            read_progress(db, successor.id)
        assert projected.current_revision == plan.revision
        assert projected.steps[1].id == "inspect"
        assert _pending_step(plan, {}, projected, _committed_steps(projected)) == (
            1,
            "inspect",
        )
        assert any(
            item.run_id == run.id
            for item in read_progress(db, context=successor_context).call_bindings
        )
        recovered = reconcile_task_projection(
            db, run_id=successor.id, context=successor_context
        )
        inspect_attempt = next(
            item for item in recovered.attempts if item.step_id == "inspect"
        )
        assert inspect_attempt.status == "uncertain"
        assert inspect_attempt.operation_id == origin_unsettled_operation.id
        recovery_snapshot = capture_recovery_evidence(
            db, run_id=successor.id, context=successor_context
        )
        assert recovery_snapshot.operation_id == origin_unsettled_operation.id
        recovery_report = prepare_task_recovery(
            db,
            run_id=successor.id,
            assessment=None,
            now=datetime.now(UTC),
            snapshot=recovery_snapshot,
            context=successor_context,
        )
        assert recovery_report.operation_id == origin_unsettled_operation.id
        assert "repeat_step" in recovery_report.eligible_actions
        origin_unsettled_operation.status = "failed"
        record_task_call(
            db,
            successor_claim,
            binding=TaskCallBinding(
                run_id=successor.id,
                plan_revision=plan.revision,
                step_id="inspect",
                attempt=1,
                logical_call_id="model:2:call:1",
            ),
            context=successor_context,
        )
        successor_operation = ToolOperation(
            run_id=successor.id,
            project_id=project.id,
            conversation_id=conversation.id,
            principal_id=claim.user_id,
            logical_call_id="model:2:call:1",
            capability_id="python_execute",
            capability_version="1.0.0",
            manifest_digest=capability.manifest_digest,
            arguments_json="{}",
            arguments_digest="4" * 64,
            request_digest="5" * 64,
            input_artifact_refs="[]",
            configuration_revision="1",
            execution_bundle_digest="6" * 64,
            status="admitted",
            result_json=None,
            result_digest=None,
            output_artifact_ids="[]",
        )
        db.add(successor_operation)
        db.flush()
        successor_operation.arguments_digest = "d" * 64
        successor_operation.request_digest = "e" * 64
        successor_operation.execution_bundle_digest = "f" * 64
        successor_operation.status = "succeeded"
        inspect_result = {"ok": True}
        successor_operation.result_json = json.dumps(inspect_result)
        successor_operation.result_digest = canonical_digest(inspect_result)
        db.commit()
        record_attempt_result(
            db,
            successor_claim,
            step_id="inspect",
            attempt=1,
            operation_id=successor_operation.id,
            context=successor_context,
        )
        report = verify_step(
            db,
            run_id=successor.id,
            step_id="inspect",
            assessment=TaskAssessment(
                classification="task", explanation="Verify committed output."
            ),
            context=successor_context,
        )
        assert report.passed is True
        assert report.missing == ()
        record_verification(
            db,
            successor_claim,
            step_id="inspect",
            report=report,
            context=successor_context,
        )
        record_task_call(
            db,
            successor_claim,
            binding=TaskCallBinding(
                run_id=successor.id,
                plan_revision=plan.revision,
                step_id="summary",
                attempt=1,
                logical_call_id="model:2:call:0",
            ),
            context=successor_context,
        )
        summary_operation = ToolOperation(
            run_id=successor.id,
            project_id=project.id,
            conversation_id=conversation.id,
            principal_id=claim.user_id,
            logical_call_id="model:2:call:0",
            capability_id="python_execute",
            capability_version="1.0.0",
            manifest_digest=capability.manifest_digest,
            arguments_json="{}",
            arguments_digest="7" * 64,
            request_digest="8" * 64,
            input_artifact_refs="[]",
            configuration_revision="1",
            execution_bundle_digest="9" * 64,
            status="succeeded",
            result_json='{"ok":true}',
            result_digest=canonical_digest({"ok": True}),
            output_artifact_ids="[]",
        )
        db.add(summary_operation)
        db.commit()
        record_attempt_result(
            db,
            successor_claim,
            step_id="summary",
            attempt=1,
            operation_id=summary_operation.id,
            context=successor_context,
        )
        missing_report = verify_step(
            db,
            run_id=successor.id,
            step_id="summary",
            assessment=TaskAssessment(
                classification="task", explanation="Check declared output."
            ),
            context=successor_context,
        )
        assert missing_report.passed is False
        assert missing_report.missing == ("summary.json",)
        record_verification(
            db,
            successor_claim,
            step_id="summary",
            report=missing_report,
            context=successor_context,
        )
        from src.openship.runs.tasks.verification import verify_task

        task_verification = verify_task(
            db,
            run_id=successor.id,
            assessment=TaskAssessment(
                classification="task", explanation="Verify all task evidence."
            ),
            context=successor_context,
        )
        assert (
            f"operation:{origin_operation.request_digest}"
            in task_verification.evidence_refs
        )
        summary = read_task_summary(db, successor.id)
        assert summary is not None
        assert summary.run_id == successor.id
        current_events = (
            db.query(Event)
            .filter_by(run_id=successor.id, type="task.verification_recorded")
            .all()
        )
        assert current_events
        assert all(
            json.loads(event.payload)["run_id"] == str(successor.id)
            for event in current_events
        )

        foreign_origin = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            status="completed",
            kind="chat",
            graph_version=6,
        )
        db.add(foreign_origin)
        db.flush()
        foreign_task = TaskRecord(
            run_id=foreign_origin.id,
            project_id=project.id,
            conversation_id=conversation.id,
            initiator_id=claim.user_id,
            graph_version=6,
            current_revision=1,
            status="planned",
            digest=plan.digest,
            fence=1,
            context_json="{}",
        )
        db.add(foreign_task)
        db.flush()
        with pytest.raises(TaskStateError, match="member"):
            save_plan(
                db,
                successor_claim,
                plan.model_copy(
                    update={
                        "revision": 2,
                        "steps": (
                            TaskStep(
                                id="other",
                                intent="Foreign task plan",
                                capability=capability,
                                profile_id=None,
                                completion_checks=("must finish",),
                            ),
                        ),
                    }
                ),
                expected_revision=1,
                context=replace(successor_context, task_id=foreign_task.id),
            )


def test_current_plan_limit_comes_from_admitted_episode_allowance():
    from src.openship.runs.tasks.contracts import TaskContext, TaskStep

    steps = tuple(
        TaskStep(
            id=f"step{index}",
            intent=f"Step {index}",
            capability=None,
            profile_id=None,
            completion_checks=("step is done",),
        )
        for index in range(9)
    )
    catalog = ProfileCatalog.model_validate({"schema_version": 1, "profiles": {}})
    execution = ExecutionConfigV6(
        runtime_generation="v6-native-1",
        session_id=uuid.uuid4(),
        session_epoch=1,
        input_frontier=0,
        aws_read_catalog_digest="a" * 64,
        task_context=TaskContext(
            root_run_id=uuid.uuid4(),
            project_id=uuid.uuid4(),
            conversation_id=uuid.uuid4(),
            initiator_id=uuid.uuid4(),
            scope="conversation",
            mode="copilot",
            graph_version=6,
            original_intent="Nine steps.",
        ),
        profile_catalog=catalog,
        profile_catalog_digest=catalog_digest(catalog),
        episode_limits=ConversationEpisodeLimits(
            max_plan_steps=9,
            max_tool_calls=10,
            max_model_turns=20,
            max_generation_attempts=24,
            max_output_tokens=48000,
        ),
    )
    payload = {
        "plan": {
            "intent": "Nine steps",
            "steps": [
                {
                    "id": step.id,
                    "intent": step.intent,
                    "depends_on": [],
                    "capability": None,
                    "profile_id": None,
                    "expected_outputs": [],
                    "completion_checks": ["step is done"],
                }
                for step in steps
            ],
        }
    }
    progress = TaskProgress(current_revision=0)
    plan = _plan_of(payload, execution, progress)
    assert len(plan.steps) == 9
    from src.openship.runs.tasks.state import TaskStateError

    with TestSessionLocal() as db:
        _, _, _, run, claim, admitted, context = _identity(db)
        admitted = admitted.model_copy(
            update={"episode_limits": execution.episode_limits}
        )
        run.execution_configuration = admitted.model_dump_json()
        db.flush()
        context = TaskExecutionContext.from_admitted(
            run_id=run.id, execution=admitted, task_id=None
        )
        db.commit()
        save_plan(db, claim, plan, expected_revision=0, context=context)
        assert len(read_plan(db, context=context).steps) == 9

        limited = admitted.model_copy(
            update={
                "episode_limits": admitted.episode_limits.model_copy(
                    update={"max_plan_steps": 8}
                )
            }
        )
        run.execution_configuration = limited.model_dump_json()
        db.commit()
        task = db.query(TaskRecord).filter_by(run_id=run.id).one()
        limited_context = TaskExecutionContext.from_admitted(
            run_id=run.id,
            execution=limited,
            task_id=task.id,
            plan_revision=1,
            plan_digest=plan.digest,
        )
        with pytest.raises(TaskStateError, match="allowance"):
            save_plan(
                db,
                claim,
                plan.model_copy(update={"revision": 2}),
                expected_revision=1,
                context=limited_context,
            )
    from src.openship.providers.errors import ProviderError

    with pytest.raises(ProviderError, match="allowance"):
        _plan_of(
            payload,
            limited,
            progress,
        )


def test_v6_attempt_above_three_requires_and_records_a_validated_cycle():
    from src.openship.capabilities.contracts import CapabilityRef
    from src.openship.runs.tasks.models import TaskStepAttempt

    with TestSessionLocal() as db:
        user, project, conversation, run, claim, execution, context = _identity(db)
        capability = CapabilityRef(
            id="python_execute", version="1.0.0", manifest_digest="b" * 64
        )
        execution = execution.model_copy(update={"allowed_capabilities": (capability,)})
        run.execution_configuration = execution.model_dump_json()
        db.flush()
        context = TaskExecutionContext.from_admitted(
            run_id=run.id, execution=execution, task_id=None
        )
        db.commit()
        plan = _plan_of(
            {
                "plan": {
                    "intent": "Inspect.",
                    "steps": [
                        {
                            "id": "inspect",
                            "intent": "Inspect.",
                            "depends_on": [],
                            "capability": "python_execute",
                            "profile_id": None,
                            "expected_outputs": [],
                            "completion_checks": ["result is correct"],
                        }
                    ],
                }
            },
            execution,
            TaskProgress(current_revision=0),
        )
        save_plan(db, claim, plan, expected_revision=0, context=context)
        task = db.query(TaskRecord).filter_by(run_id=run.id).one()
        operation = ToolOperation(
            run_id=run.id,
            project_id=project.id,
            conversation_id=conversation.id,
            principal_id=user.id,
            logical_call_id="cycle:1",
            capability_id="python_execute",
            capability_version="1.0.0",
            manifest_digest=capability.manifest_digest,
            arguments_json="{}",
            arguments_digest="a" * 64,
            request_digest="b" * 64,
            input_artifact_refs="[]",
            configuration_revision="1",
            execution_bundle_digest="c" * 64,
            status="succeeded",
            result_json='{"ok":true}',
            result_digest="d" * 64,
            output_artifact_ids="[]",
        )
        db.add(operation)
        db.flush()
        db.commit()
        with pytest.raises(TaskStateError) as refused:
            record_attempt_result(
                db,
                claim,
                step_id="inspect",
                attempt=4,
                operation_id=operation.id,
                context=replace(context, task_id=task.id),
            )
        from src.openship.runs.tasks.v6_state import create_initial_repair_cycle

        cycle = create_initial_repair_cycle(db, task=task)
        assert cycle.total_attempts == 3
        db.commit()
        cycle_context = TaskExecutionContext.from_admitted(
            run_id=run.id,
            execution=execution,
            task_id=task.id,
            plan_revision=plan.revision,
            plan_digest=plan.digest,
            cycle_id=cycle.id,
            cycle_ordinal=cycle.ordinal,
            cycle_total_attempts=cycle.total_attempts,
        )
        with pytest.raises(TaskStateError) as refused:
            record_attempt_result(
                db,
                claim,
                step_id="inspect",
                attempt=4,
                operation_id=operation.id,
                context=cycle_context,
            )
        assert refused.value.code == "cycle_attempt_limit"
        record_attempt_result(
            db,
            claim,
            step_id="inspect",
            attempt=1,
            operation_id=operation.id,
            context=cycle_context,
        )
        recorded = db.query(TaskStepAttempt).filter_by(operation_id=operation.id).one()
        assert recorded.graph_version == 6
        assert recorded.cycle_id == cycle.id
        assert recorded.cycle_ordinal == cycle.ordinal
        cycle.total_attempts = 4
        db.commit()
        over_budget_context = replace(cycle_context, cycle_total_attempts=4)
        with pytest.raises(TaskStateError) as over_budget:
            record_attempt_result(
                db,
                claim,
                step_id="inspect",
                attempt=4,
                operation_id=operation.id,
                context=over_budget_context,
            )
        assert over_budget.value.code == "cycle_budget_exceeded"

        fake_grant = uuid.uuid4()
        cycle.ordinal = 2
        cycle.grant_id = fake_grant
        db.commit()
        forged_grant_context = replace(
            cycle_context,
            cycle_ordinal=2,
            cycle_total_attempts=4,
            cycle_grant_id=fake_grant,
        )
        with pytest.raises(TaskStateError) as no_grant_authority:
            record_attempt_result(
                db,
                claim,
                step_id="inspect",
                attempt=4,
                operation_id=operation.id,
                context=forged_grant_context,
            )
        assert no_grant_authority.value.code == "cycle_grant_unavailable"


def test_v6_mutation_refreshes_session_owner_before_accepting_authority():
    with TestSessionLocal() as db:
        _, _, _, _run, claim, execution, context = _identity(db)
        session = db.get(ConversationSession, execution.session_id)
        assert session is not None
        replacement_owner = uuid.uuid4()
        db.execute(
            update(ConversationSession)
            .where(ConversationSession.id == execution.session_id)
            .values(owner_run_id=replacement_owner)
            .execution_options(synchronize_session=False)
        )
        db.commit()
        plan = _plan_of(
            {
                "plan": {
                    "intent": "Inspect.",
                    "steps": [
                        {
                            "id": "inspect",
                            "intent": "Inspect.",
                            "depends_on": [],
                            "capability": None,
                            "profile_id": None,
                            "expected_outputs": [],
                            "completion_checks": ["result is correct"],
                        }
                    ],
                }
            },
            execution,
            TaskProgress(current_revision=0),
        )
        with pytest.raises(TaskStateError, match="session"):
            save_plan(db, claim, plan, expected_revision=0, context=context)


def test_plan_mutation_commits_before_return_and_survives_caller_rollback():
    with TestSessionLocal() as db:
        _, project, _, _run, claim, execution, context = _identity(db)
        project_id = project.id
        plan = _plan_of(
            {
                "plan": {
                    "intent": "Inspect.",
                    "steps": [
                        {
                            "id": "inspect",
                            "intent": "Inspect.",
                            "depends_on": [],
                            "capability": None,
                            "profile_id": None,
                            "expected_outputs": [],
                            "completion_checks": ["result is correct"],
                        }
                    ],
                }
            },
            execution,
            TaskProgress(current_revision=0),
        )
        db.commit()
        original_project_name = project.name
        project.name = "unrelated uncommitted caller edit"
        save_plan(db, claim, plan, expected_revision=0, context=context)
        persisted_context = context
        assert project.name == "unrelated uncommitted caller edit"
        db.rollback()

    with TestSessionLocal() as fresh:
        assert read_plan(fresh, context=persisted_context) == plan
        assert fresh.get(Project, project_id).name == original_project_name


def test_v6_selector_uses_configured_initial_cycle_repair_allowance(monkeypatch):
    from src.openship.config import settings
    from src.openship.runs.task_graph import _task_limits
    from src.openship.runs.tasks.models import TaskRecord
    from src.openship.runs.tasks.routing import select_action
    from src.openship.runs.tasks.v6_state import create_initial_repair_cycle

    monkeypatch.setattr(settings, "planning_v2_total_attempts_per_cycle", 5)
    with TestSessionLocal() as db:
        user, _, _, run, _, execution, _ = _identity(db)
        execution = execution.model_copy(
            update={
                "loop_limits": execution.loop_limits.model_copy(
                    update={"max_generation_attempts": 24}
                )
            }
        )
        task = TaskRecord(
            run_id=run.id,
            project_id=run.project_id,
            conversation_id=run.conversation_id,
            initiator_id=user.id,
            scope="conversation",
            mode="auto",
            graph_version=6,
            current_revision=0,
            status="unknown",
            digest="a" * 64,
            fence=1,
            context_json="{}",
            counters_json=TaskCounters().model_dump_json(),
        )
        db.add(task)
        db.flush()
        cycle = create_initial_repair_cycle(db, task=task)
        assert cycle.total_attempts == 5
        limits = _task_limits(
            execution,
            cycle_total_attempts=cycle.total_attempts,
        )
        assert limits.max_repairs_per_step == 4
        progress = TaskProgress(
            current_revision=1,
            status="running",
            step_ids=("inspect",),
            counters=TaskCounters(repairs_by_step={"inspect": 3}),
        )
        action = select_action(
            progress,
            TaskAssessment(
                classification="task",
                explanation="Repair the bounded known failure.",
                failure="known",
                step_id="inspect",
            ),
            policy_allows=True,
            budget_allows=True,
            limits=limits,
            mode="auto",
        )
        assert action.kind == "repair"
        assert action.step_id == "inspect"


def test_v6_plan_wait_resolves_from_current_task_membership():
    from src.openship.runs.tasks.contracts import TaskDecisionCommand
    from src.openship.runs.tasks.decisions import apply_decision, park_task_wait

    with TestSessionLocal() as db:
        user, _, _, run, claim, execution, context = _identity(db)
        plan = _plan_of(
            {
                "plan": {
                    "intent": "Inspect.",
                    "steps": [
                        {
                            "id": "inspect",
                            "intent": "Inspect.",
                            "depends_on": [],
                            "capability": None,
                            "profile_id": None,
                            "expected_outputs": [],
                            "completion_checks": ["result is correct"],
                        }
                    ],
                }
            },
            execution,
            TaskProgress(current_revision=0),
        )
        save_plan(db, claim, plan, expected_revision=0, context=context)
        task = db.query(TaskRecord).filter_by(run_id=run.id).one()
        cycle = db.query(TaskRepairCycle).filter_by(task_id=task.id, ordinal=1).one()
        context = TaskExecutionContext.from_admitted(
            run_id=run.id,
            execution=execution,
            task_id=task.id,
            plan_revision=plan.revision,
            plan_digest=plan.digest,
            cycle_id=cycle.id,
            cycle_ordinal=cycle.ordinal,
            cycle_total_attempts=cycle.total_attempts,
        )
        wait = park_task_wait(
            db,
            claim,
            kind="plan_confirmation",
            prompt="Approve this plan?",
            now=datetime.now(UTC),
            context=context,
        )
        pending = wait.pending_decision
        assert pending is not None
        command = TaskDecisionCommand(
            client_request_id=uuid.uuid4(),
            request_id=pending.request_id,
            plan_revision=plan.revision,
            expected_digest=plan.digest,
            action="confirm",
        )
        result = apply_decision(
            db,
            principal_id=user.id,
            run_id=run.id,
            command=command,
            now=datetime.now(UTC),
            context=context,
        )
        assert result.status == "planned"


@pytest.mark.parametrize("mismatch", [None, "revision", "digest"])
def test_worker_binds_real_successor_recovery_wait_to_current_plan(mismatch):
    from src.openship.runs.tasks.contracts import TaskRecoveryReport
    from src.openship.runs.tasks.decisions import park_task_wait
    from src.openship.runs.tasks.models import TaskDecisionRecord
    from src.openship.runs.tasks.state import record_task_call
    from src.openship.runs.tasks.v6_state import bind_task_run
    from src.openship.runs.worker import Worker

    with TestSessionLocal() as db:
        user, project, conversation, origin, _claim, execution, context = _identity(db)
        origin.session_id = context.session_id
        plan = _plan_of(
            {
                "plan": {
                    "intent": "Inspect the source.",
                    "steps": [
                        {
                            "id": "inspect",
                            "intent": "Inspect the source.",
                            "depends_on": [],
                            "capability": None,
                            "profile_id": None,
                            "expected_outputs": [],
                            "completion_checks": ["the source was inspected"],
                        }
                    ],
                }
            },
            execution,
            TaskProgress(current_revision=0),
        )
        save_plan(db, _claim, plan, expected_revision=0, context=context)
        task = db.query(TaskRecord).filter_by(run_id=origin.id).one()
        cycle = db.query(TaskRepairCycle).filter_by(task_id=task.id, ordinal=1).one()
        origin.status = "completed"
        db.commit()
        successor_execution = execution.model_copy(
            update={
                "task_context": execution.task_context.model_copy(
                    update={"root_run_id": origin.id}
                )
            }
        )
        successor = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            session_id=context.session_id,
            status="running",
            kind="chat",
            graph_version=6,
            fence=1,
            execution_configuration=successor_execution.model_dump_json(),
        )
        db.add(successor)
        db.flush()
        bind_task_run(db, task_id=task.id, run_id=successor.id)
        lease = datetime.now(UTC) + timedelta(minutes=5)
        db.add(
            RunJob(
                run_id=successor.id,
                fence=1,
                owner_id="recovery-worker",
                lease_until=lease,
            )
        )
        session = db.get(ConversationSession, context.session_id)
        session.owner_run_id = successor.id
        session.owner_fence = 1
        successor_claim = Claim(
            run_id=successor.id,
            fence=1,
            lease_until=lease,
            worker_id="recovery-worker",
            user_id=user.id,
        )
        successor_context = TaskExecutionContext.from_admitted(
            run_id=successor.id,
            execution=successor_execution,
            task_id=task.id,
            plan_revision=plan.revision,
            plan_digest=plan.digest,
            cycle_id=cycle.id,
            cycle_ordinal=cycle.ordinal,
            cycle_total_attempts=cycle.total_attempts,
        )
        db.commit()
        record_task_call(
            db,
            successor_claim,
            binding=TaskCallBinding(
                run_id=successor.id,
                plan_revision=plan.revision,
                step_id="inspect",
                attempt=1,
                logical_call_id="model:1:call:0",
            ),
            context=successor_context,
        )
        report = TaskRecoveryReport(
            plan_revision=plan.revision,
            plan_digest=plan.digest,
            step_id="inspect",
            attempt=1,
            explanation="The call was recorded but no operation was admitted.",
            eligible_actions=("abort",),
        )
        park_task_wait(
            db,
            successor_claim,
            kind="recovery",
            prompt="Choose a recovery action.",
            recovery_report=report,
            now=datetime.now(UTC),
            context=successor_context,
        )
        decision = (
            db.query(TaskDecisionRecord)
            .filter_by(run_id=successor.id, state="open")
            .one()
        )
        assert decision.expected_digest == report.digest
        db.commit()
        worker = Worker.__new__(Worker)
        worker.Session = TestSessionLocal
        assert worker._v6_wait_commit_matches(
            successor.id, claimed_fence=successor_claim.fence
        )
        if mismatch is None:
            from src.openship.runs.tasks.decisions import expire_task_decisions

            assert (
                expire_task_decisions(db, now=datetime.now(UTC) + timedelta(hours=25))
                >= 1
            )
            assert db.get(Run, successor.id).status == "timed_out"
            assert db.get(Run, origin.id).status == "completed"
            return
        stale_report = report.model_copy(
            update={
                "plan_revision": report.plan_revision + 1
                if mismatch == "revision"
                else report.plan_revision,
                "plan_digest": "b" * 64 if mismatch == "digest" else report.plan_digest,
            }
        )
        request = json.loads(decision.request_json)
        request["recovery_report"] = stale_report.model_dump(mode="json")
        decision.request_json = json.dumps(request)
        decision.expected_digest = stale_report.digest
        db.commit()
        assert not worker._v6_wait_commit_matches(successor.id, claimed_fence=1)


def test_preplan_v6_wait_creates_origin_membership_for_worker_lookup():
    from src.openship.runs.tasks.decisions import park_task_wait
    from src.openship.runs.tasks.models import TaskDecisionRecord, TaskRunBinding
    from src.openship.runs.worker import Worker

    with TestSessionLocal() as db:
        _, _, _, run, claim, _, context = _identity(db)
        run.session_id = context.session_id
        db.commit()
        park_task_wait(
            db,
            claim,
            kind="clarification",
            prompt="Which file should be inspected?",
            now=datetime.now(UTC),
            context=context,
        )
        task = db.query(TaskRecord).filter_by(run_id=run.id).one()
        membership = (
            db.query(TaskRunBinding).filter_by(run_id=run.id, task_id=task.id).one()
        )
        assert membership.task_id == task.id
        job = db.query(RunJob).filter_by(run_id=run.id).one()
        session = db.get(ConversationSession, context.session_id)
        assert (
            run.status,
            run.fence,
            run.ended_at,
            job.fence,
            job.owner_id,
            job.lease_until,
            session.owner_run_id,
            session.owner_fence,
            task.status,
        ) == (
            "waiting_input",
            claim.fence + 1,
            None,
            claim.fence + 1,
            None,
            None,
            run.id,
            claim.fence,
            "waiting",
        )
        decision = db.query(TaskDecisionRecord).filter_by(run_id=run.id).one()
        assert (decision.state, decision.plan_revision, decision.expected_digest) == (
            "open",
            task.current_revision,
            task.digest,
        )
        assert run.session_id == context.session_id
        db.commit()
        worker = Worker.__new__(Worker)
        worker.Session = TestSessionLocal
        assert worker._v6_wait_commit_matches(run.id, claimed_fence=claim.fence)


def test_successor_member_wait_can_be_resumed():
    from src.openship.runs.tasks.contracts import TaskDecisionCommand
    from src.openship.runs.tasks.decisions import apply_decision, park_task_wait
    from src.openship.runs.tasks.v6_state import bind_task_run

    with TestSessionLocal() as db:
        user, project, conversation, origin, _claim, execution, context = _identity(db)
        plan = _plan_of(
            {
                "plan": {
                    "intent": "Inspect.",
                    "steps": [
                        {
                            "id": "inspect",
                            "intent": "Inspect.",
                            "depends_on": [],
                            "capability": None,
                            "profile_id": None,
                            "expected_outputs": [],
                            "completion_checks": ["result is correct"],
                        }
                    ],
                }
            },
            execution,
            TaskProgress(current_revision=0),
        )
        save_plan(db, _claim, plan, expected_revision=0, context=context)
        task = db.query(TaskRecord).filter_by(run_id=origin.id).one()
        cycle = db.query(TaskRepairCycle).filter_by(task_id=task.id, ordinal=1).one()
        origin.status = "completed"
        successor = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            session_id=context.session_id,
            status="running",
            kind="chat",
            graph_version=6,
            fence=1,
        )
        successor_execution = execution.model_copy(
            update={
                "task_context": execution.task_context.model_copy(
                    update={"root_run_id": origin.id}
                )
            }
        )
        successor.execution_configuration = successor_execution.model_dump_json()
        db.add(successor)
        db.flush()
        bind_task_run(db, task_id=task.id, run_id=successor.id)
        lease = datetime.now(UTC) + timedelta(minutes=5)
        db.add(
            RunJob(
                run_id=successor.id, fence=1, owner_id="successor", lease_until=lease
            )
        )
        session = db.get(ConversationSession, context.session_id)
        session.owner_run_id = successor.id
        session.owner_fence = 1
        claim = Claim(
            run_id=successor.id,
            fence=1,
            lease_until=lease,
            worker_id="successor",
            user_id=user.id,
        )
        successor_context = TaskExecutionContext.from_admitted(
            run_id=successor.id,
            execution=successor_execution,
            task_id=task.id,
            plan_revision=plan.revision,
            plan_digest=plan.digest,
            cycle_id=cycle.id,
            cycle_ordinal=cycle.ordinal,
            cycle_total_attempts=cycle.total_attempts,
        )
        db.commit()
        wait = park_task_wait(
            db,
            claim,
            kind="plan_confirmation",
            prompt="Approve this plan?",
            now=datetime.now(UTC),
            context=successor_context,
        )
        pending = wait.pending_decision
        assert pending is not None
        db.commit()
        from src.openship.runs.worker import Worker

        worker = Worker.__new__(Worker)
        worker.Session = TestSessionLocal
        assert worker._v6_wait_commit_matches(successor.id, claimed_fence=1)
        result = apply_decision(
            db,
            principal_id=user.id,
            run_id=successor.id,
            command=TaskDecisionCommand(
                client_request_id=uuid.uuid4(),
                request_id=pending.request_id,
                plan_revision=plan.revision,
                expected_digest=plan.digest,
                action="confirm",
            ),
            now=datetime.now(UTC),
            context=successor_context,
        )
        assert result.status == "planned"


def test_owned_task_mutation_failure_preserves_pending_caller_work():
    import src.openship.runs.tasks.state as task_state

    with TestSessionLocal() as db:
        _, project, _, run, claim, execution, context = _identity(db)
        plan = _plan_of(
            {
                "plan": {
                    "intent": "Inspect.",
                    "steps": [
                        {
                            "id": "inspect",
                            "intent": "Inspect.",
                            "depends_on": [],
                            "capability": None,
                            "profile_id": None,
                            "expected_outputs": [],
                            "completion_checks": ["result is correct"],
                        }
                    ],
                }
            },
            execution,
            TaskProgress(current_revision=0),
        )
        save_plan(db, claim, plan, expected_revision=0, context=context)
        task = db.query(TaskRecord).filter_by(run_id=run.id).one()
        task_id = task.id
        project_id = project.id
        project_name = project.name
        project.name = "pending caller edit"
        revised = plan.model_copy(update={"revision": 2, "intent": "Inspect again."})

        def fail_after_authority_write(*_args, **_kwargs):
            raise RuntimeError("injected failure after authority write")

        original_append_event = task_state.append_event
        task_state.append_event = fail_after_authority_write
        with pytest.raises(RuntimeError, match="injected failure"):
            save_plan(
                db,
                claim,
                revised,
                expected_revision=1,
                context=context,
            )
        task_state.append_event = original_append_event
        assert project.name == "pending caller edit"
        assert db.query(TaskRecord).filter_by(id=task.id).one().current_revision == 1
        db.rollback()
    with TestSessionLocal() as fresh:
        assert fresh.get(Project, project_id).name == project_name
        assert fresh.query(TaskRecord).filter_by(id=task_id).one().current_revision == 1


def test_v6_transcript_and_attempt_rollback_as_one_owned_mutation():
    from src.openship.capabilities.contracts import CapabilityRef
    from src.openship.providers.contracts import ChatMessage, ToolCall
    from src.openship.runs.models import RunTranscriptRecord
    from src.openship.runs.tasks.models import TaskStepAttempt
    from src.openship.runs.transcript import append_transcript

    with TestSessionLocal() as db:
        user, project, conversation, run, claim, execution, _ = _identity(db)
        capability = CapabilityRef(
            id="python_execute", version="1.0.0", manifest_digest="b" * 64
        )
        execution = execution.model_copy(update={"allowed_capabilities": (capability,)})
        run.execution_configuration = execution.model_dump_json()
        db.commit()
        plan = _plan_of(
            {
                "plan": {
                    "intent": "Inspect.",
                    "steps": [
                        {
                            "id": "inspect",
                            "intent": "Inspect.",
                            "depends_on": [],
                            "capability": "python_execute",
                            "profile_id": None,
                            "expected_outputs": [],
                            "completion_checks": ["the operation succeeded"],
                        }
                    ],
                }
            },
            execution,
            TaskProgress(current_revision=0),
        )
        save_plan(
            db,
            claim,
            plan,
            expected_revision=0,
            context=TaskExecutionContext.from_admitted(
                run_id=run.id, execution=execution, task_id=None
            ),
        )
        task = db.query(TaskRecord).filter_by(run_id=run.id).one()
        cycle = db.query(TaskRepairCycle).filter_by(task_id=task.id, ordinal=1).one()
        context = TaskExecutionContext.from_admitted(
            run_id=run.id,
            execution=execution,
            task_id=task.id,
            plan_revision=plan.revision,
            plan_digest=plan.digest,
            cycle_id=cycle.id,
            cycle_ordinal=cycle.ordinal,
            cycle_total_attempts=cycle.total_attempts,
        )
        call_id = "model:0:call:0"
        record_task_call(
            db,
            claim,
            binding=TaskCallBinding(
                run_id=run.id,
                plan_revision=plan.revision,
                step_id="inspect",
                attempt=1,
                logical_call_id=call_id,
            ),
            context=context,
        )
        operation = ToolOperation(
            run_id=run.id,
            project_id=project.id,
            conversation_id=conversation.id,
            principal_id=user.id,
            logical_call_id=call_id,
            capability_id=capability.id,
            capability_version=capability.version,
            manifest_digest=capability.manifest_digest,
            arguments_json="{}",
            arguments_digest="a" * 64,
            request_digest="b" * 64,
            input_artifact_refs="[]",
            configuration_revision="1",
            execution_bundle_digest="c" * 64,
            status="succeeded",
            result_json='{"ok":true}',
            result_digest="d" * 64,
            output_artifact_ids="[]",
        )
        db.add(operation)
        db.commit()
        operation_id = operation.id
        run_id = run.id

        def append_then_fail(tx):
            append_transcript(
                tx,
                claim,
                0,
                ChatMessage(
                    role="assistant",
                    content="",
                    tool_calls=(
                        ToolCall(
                            provider_call_id="provider-call",
                            name="python_execute",
                            arguments={},
                        ),
                    ),
                ),
            )
            append_transcript(
                tx,
                claim,
                0,
                ChatMessage(
                    role="tool",
                    name="python_execute",
                    tool_call_id="provider-call",
                    content="done",
                ),
            )
            raise RuntimeError("injected failure after transcript insert")

        with pytest.raises(RuntimeError, match="injected failure"):
            record_attempt_result(
                db,
                claim,
                step_id="inspect",
                attempt=1,
                operation_id=operation_id,
                context=context,
                transaction_effect=append_then_fail,
            )

    with TestSessionLocal() as fresh:
        assert fresh.query(RunTranscriptRecord).filter_by(run_id=run_id).count() == 0
        assert (
            fresh.query(TaskStepAttempt).filter_by(operation_id=operation_id).count()
            == 0
        )


def test_invalid_capability_and_profile_drafts_are_still_refused():
    from src.openship.capabilities.contracts import CapabilityRef
    from src.openship.providers.errors import ProviderError
    from src.openship.runs.tasks.contracts import TaskContext

    catalog = ProfileCatalog.model_validate({"schema_version": 1, "profiles": {}})
    execution = ExecutionConfigV6(
        runtime_generation="v6-native-1",
        session_id=uuid.uuid4(),
        session_epoch=1,
        input_frontier=0,
        allowed_capabilities=(
            CapabilityRef(
                id="python_execute", version="1.0.0", manifest_digest="b" * 64
            ),
        ),
        aws_read_catalog_digest="a" * 64,
        task_context=TaskContext(
            root_run_id=uuid.uuid4(),
            project_id=uuid.uuid4(),
            conversation_id=uuid.uuid4(),
            initiator_id=uuid.uuid4(),
            scope="conversation",
            mode="copilot",
            graph_version=6,
            original_intent="Inspect.",
        ),
        profile_catalog=catalog,
        profile_catalog_digest=catalog_digest(catalog),
        episode_limits=ConversationEpisodeLimits(
            max_plan_steps=1,
            max_tool_calls=1,
            max_model_turns=1,
            max_generation_attempts=1,
            max_output_tokens=1000,
        ),
    )
    progress = TaskProgress(
        current_revision=0,
        status="unknown",
        attempts=(),
        verified_outputs=(),
        verified_steps=(),
        skipped_steps=(),
        call_bindings=(),
        pending_decision=None,
        counters=TaskCounters(),
        last_disposition="none",
    )
    for capability_id, profile_id in (
        ("not_allowed", None),
        ("python_execute", "not_allowed"),
    ):
        with pytest.raises(ProviderError):
            _plan_of(
                {
                    "plan": {
                        "intent": "Inspect.",
                        "steps": [
                            {
                                "id": "inspect",
                                "intent": "Inspect.",
                                "depends_on": [],
                                "capability": capability_id,
                                "profile_id": profile_id,
                                "expected_outputs": [],
                                "completion_checks": [],
                            }
                        ],
                    }
                },
                execution,
                progress,
            )
