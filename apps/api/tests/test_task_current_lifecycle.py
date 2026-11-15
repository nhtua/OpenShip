from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from src.openship.auth.models import User
from src.openship.chat.models import Conversation
from src.openship.execution.models import ToolOperation
from src.openship.runs.models import Run, RunJob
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
from src.openship.runs.tasks.models import TaskRecord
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
        plan = _plan_of(
            {
                "plan": {
                    "intent": "Inspect the supplied data.",
                    "steps": [
                        {
                            "id": "inspect",
                            "intent": "Inspect the source.",
                            "depends_on": [],
                            "capability": "python_execute",
                            "profile_id": None,
                            "expected_outputs": ["summary.json"],
                            "completion_checks": ["summary exists"],
                        }
                    ],
                }
            },
            execution,
            progress,
        )
        assert plan.steps[0].capability == capability
        save_plan(db, claim, plan, expected_revision=0, context=context)
        task = db.query(TaskRecord).filter_by(run_id=run.id).one()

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
        )
        db.flush()
        assert read_plan(db, context=successor_context) == plan
        projected = read_progress(db, context=successor_context)
        with pytest.raises(TaskStateError, match="membership"):
            read_plan(db, successor.id)
        with pytest.raises(TaskStateError, match="membership"):
            read_progress(db, successor.id)
        assert projected.current_revision == plan.revision
        assert projected.steps[0].id == "inspect"
        assert _pending_step(plan, {}, projected, _committed_steps(projected)) == (
            0,
            "inspect",
        )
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
        assert (
            read_progress(db, context=successor_context).call_bindings[0].run_id
            == successor.id
        )
        operation = ToolOperation(
            run_id=successor.id,
            project_id=project.id,
            conversation_id=conversation.id,
            principal_id=claim.user_id,
            logical_call_id="model:1:call:0",
            capability_id="python_execute",
            capability_version="1.0.0",
            manifest_digest=capability.manifest_digest,
            arguments_json="{}",
            arguments_digest="d" * 64,
            request_digest="e" * 64,
            input_artifact_refs="[]",
            configuration_revision="1",
            execution_bundle_digest="f" * 64,
            status="succeeded",
            result_json='{"ok":true}',
            result_digest="c" * 64,
            output_artifact_ids="[]",
        )
        db.add(operation)
        db.flush()
        record_attempt_result(
            db,
            successor_claim,
            step_id="inspect",
            attempt=1,
            operation_id=operation.id,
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
        assert report.passed is False
        assert report.missing == ("summary.json",)
        record_verification(
            db,
            successor_claim,
            step_id="inspect",
            report=report,
            context=successor_context,
        )

        foreign_claim = successor_claim
        with pytest.raises(TaskStateError, match="member"):
            save_plan(
                db,
                foreign_claim,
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
                context=replace(successor_context, task_id=uuid.uuid4()),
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
        db.flush()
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


def test_invalid_capability_and_profile_drafts_are_still_refused():
    from src.openship.capabilities.contracts import CapabilityRef
    from src.openship.providers.errors import ProviderError
    from src.openship.runs.tasks.contracts import TaskContext

    catalog = ProfileCatalog.model_validate({"schema_version": 1, "profiles": {}})
    execution = ExecutionConfigV6(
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
