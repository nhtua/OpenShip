"""Recovery-grade reads of durable task truth.

The module is deliberately side-effect free: it reads committed rows and
reports what they prove. A logical call that was bound before dispatch but has
no settled ``TaskStepAttempt`` is uncertainty, not absence, so the projection
keeps it at the binding's ordinal and names the admitted operation only when
one exists. Nothing here reads a checkpoint, a prompt or a provider response.

The one write stays with the reads it belongs to: ``_close_interrupted_calls``
closes an assistant call the records already proved unresolved, and it decides
that call from the same durable progress rows ``prepare_task_recovery`` reads,
so the graph never carries a second, drifting copy of that read.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.orm import Session

from ...artifacts.models import Artifact
from ...capabilities.contracts import canonical_digest
from ...execution.models import ToolAttempt, ToolOperation
from ...providers.contracts import ChatMessage
from ...sandboxes.models import WorkflowSandbox
from ..models import Run
from ..transcript import append_transcript, read_transcript
from .clock import attempt_ceiling_allows, effective_loop_limits
from .contracts import (
    ExecutionConfigV5,
    RecoveryAction,
    TaskAssessment,
    TaskAttempt,
    TaskCallBinding,
    TaskPlan,
    TaskProgress,
    TaskRecoveryReport,
)
from .models import (
    TaskDecisionCommandRecord,
    TaskDecisionRecord,
    TaskPlanRecord,
    TaskRecord,
    TaskRunBinding,
    TaskStepAttempt,
)
from .state import (
    TaskStateError,
    _counters,
    _current_plan,
    _json,
    _load_plan,
    _pending_decision,
    _verified_outputs,
    _verified_steps,
    read_progress,
)
from .task_context import TaskExecutionContext
from .v6_contracts import ExecutionConfigV6

_UNSETTLED_STATUSES = ("admitted", "dispatching", "running", "interrupted")
_EVIDENCE_ONLY_EXPLANATION = (
    "Evidence-only recovery report: only durable evidence is shown; no inference "
    "or provider call was made and no recovery action is recommended."
)


def _call_bindings(task: TaskRecord) -> tuple[TaskCallBinding, ...]:
    raw = _json(task.call_bindings_json, [])
    if not isinstance(raw, list):
        raise TaskStateError("state_corrupt", "call bindings are not a list")
    try:
        bindings = tuple(
            TaskCallBinding.model_validate(
                {
                    **item,
                    "run_id": UUID(item["run_id"]),
                }
                if isinstance(item, dict) and isinstance(item.get("run_id"), str)
                else item
            )
            for item in raw
        )
    except ValueError as exc:
        raise TaskStateError("state_corrupt", "a call binding is unreadable") from exc
    identities = {(binding.run_id, binding.logical_call_id) for binding in bindings}
    if len(identities) != len(bindings):
        raise TaskStateError(
            "state_corrupt", "call bindings repeat a run-local logical call"
        )
    return bindings


def _committed_attempts(
    db: Session, task: TaskRecord, step_ids: tuple[str, ...]
) -> tuple[tuple[TaskAttempt, ...], tuple[TaskStepAttempt, ...]]:
    """The attempts the ledger has settled, exactly as the rows record them."""
    if not step_ids:
        return (), ()
    rows = (
        db.query(TaskStepAttempt)
        .filter(
            TaskStepAttempt.task_id == task.id,
            TaskStepAttempt.step_id.in_(step_ids),
        )
        .order_by(TaskStepAttempt.step_id.asc(), TaskStepAttempt.ordinal.asc())
        .all()
    )
    attempts = tuple(
        TaskAttempt(
            step_id=row.step_id,
            attempt=row.ordinal,
            status=row.status,
            operation_id=row.operation_id,
            input_digest=row.input_digest,
            result_digest=row.result_digest,
            evidence_refs=tuple(_json(row.evidence_json, [])),
        )
        for row in rows
    )
    return attempts, tuple(rows)


def _operations_by_logical_call(
    db: Session, identities: set[tuple[UUID, str]]
) -> dict[tuple[UUID, str], ToolOperation]:
    if not identities:
        return {}
    from sqlalchemy import tuple_

    rows = (
        db.query(ToolOperation)
        .filter(
            tuple_(ToolOperation.run_id, ToolOperation.logical_call_id).in_(identities)
        )
        .all()
    )
    return {(row.run_id, row.logical_call_id): row for row in rows}


def _task_for_current_run(
    db: Session, run_id: UUID, context: TaskExecutionContext | None
) -> TaskRecord | None:
    run = db.get(Run, run_id)
    if run is not None and (run.graph_version or 1) == 6:
        if context is None or context.run_id != run_id or context.graph_version != 6:
            raise TaskStateError(
                "task_context", "current v6 task membership is required for recovery"
            )
        from .state import _task_from_context

        return _task_from_context(db, context)
    return db.query(TaskRecord).filter(TaskRecord.run_id == run_id).one_or_none()


def reconcile_task_projection(
    db: Session, *, run_id: UUID, context: TaskExecutionContext | None = None
) -> TaskProgress:
    """Read one task's truth from committed rows without writing anything.

    Attempts come from ``TaskStepAttempt`` rows. A call binding with no settled
    attempt row is projected as ``uncertain`` at the binding's own ordinal: if
    an operation was admitted for that logical call, its id and arguments
    digest are reported, and otherwise both stay ``None``. No ordinal, step,
    digest or operation identity is ever derived from the plan or the model.
    """
    task = _task_for_current_run(db, run_id, context)
    if task is None:
        raise TaskStateError(
            "task_missing", "no durable task record exists for this run"
        )

    plan_row = _current_plan(db, task)
    if plan_row is None and task.current_revision > 0:
        raise TaskStateError("plan_missing", "the current plan is missing")
    plan = _load_plan(plan_row) if plan_row is not None else None
    step_ids = tuple(step.id for step in plan.steps) if plan is not None else ()
    plan_steps = set(step_ids)

    bindings = _call_bindings(task)
    if bindings and not plan_steps:
        raise TaskStateError("state_corrupt", "call bindings require a current plan")
    for binding in bindings:
        if binding.step_id not in plan_steps:
            raise TaskStateError(
                "state_corrupt",
                "a call binding references a step outside the current plan",
            )

    committed, rows = _committed_attempts(db, task, step_ids)
    settled_ordinals = {(row.run_id, row.step_id, row.ordinal) for row in rows}
    settled_operations = {row.operation_id for row in rows}

    pending = [
        binding
        for binding in bindings
        if (
            binding.run_id or task.run_id,
            binding.step_id,
            binding.attempt,
        )
        not in settled_ordinals
    ]
    operations = _operations_by_logical_call(
        db,
        {
            (binding.run_id or task.run_id, binding.logical_call_id)
            for binding in pending
        },
    )

    uncertain: list[TaskAttempt] = []
    for binding in bindings:
        if (
            binding.run_id or task.run_id,
            binding.step_id,
            binding.attempt,
        ) in settled_ordinals:
            continue
        operation = operations.get(
            (binding.run_id or task.run_id, binding.logical_call_id)
        )
        if operation is not None and operation.id in settled_operations:
            continue
        uncertain.append(
            TaskAttempt(
                step_id=binding.step_id,
                attempt=binding.attempt,
                status="uncertain",
                operation_id=operation.id if operation is not None else None,
                input_digest=(
                    operation.arguments_digest if operation is not None else None
                ),
            )
        )

    step_order = {step_id: index for index, step_id in enumerate(step_ids)}
    attempts = tuple(
        sorted(
            (*committed, *uncertain),
            key=lambda attempt: (step_order[attempt.step_id], attempt.attempt),
        )
    )

    return TaskProgress(
        current_revision=task.current_revision,
        status=task.status,
        step_ids=step_ids,
        attempts=attempts,
        verified_outputs=_verified_outputs(task),
        verified_steps=_verified_steps(task),
        skipped_steps=tuple(_json(task.skipped_steps_json, [])),
        call_bindings=bindings,
        pending_decision=_pending_decision(db, task),
        counters=_counters(task),
        last_disposition=task.last_disposition,
    )


def _subject(
    db: Session, run_id: UUID, context: TaskExecutionContext | None = None
) -> tuple[Run, TaskRecord, TaskPlanRecord, TaskPlan, tuple[TaskCallBinding, ...]]:
    run = db.query(Run).filter(Run.id == run_id).one_or_none()
    if run is None:
        raise TaskStateError("run_not_found", "the run does not exist")
    task = _task_for_current_run(db, run_id, context)
    if task is None:
        raise TaskStateError(
            "task_missing", "no durable task record exists for this run"
        )
    if task.current_revision < 1:
        raise TaskStateError("plan_missing", "recovery requires a saved plan")
    plan_row = _current_plan(db, task)
    if plan_row is None:
        raise TaskStateError("plan_missing", "the current plan is missing")
    plan = _load_plan(plan_row)
    if (
        task.project_id != run.project_id
        or task.conversation_id != run.conversation_id
        or not task.digest
        or task.digest != plan_row.digest
    ):
        raise TaskStateError(
            "state_corrupt", "the task identity does not match its run and plan"
        )
    return run, task, plan_row, plan, _call_bindings(task)


@dataclass(frozen=True)
class RecoveryEvidence:
    """One frozen view of the evidence a recovery diagnosis was made against."""

    run_id: UUID
    task_fence: int
    task_revision: int
    task_digest: str
    plan_digest: str
    step_id: str
    attempt: int
    operation_id: UUID | None
    operation_status: str | None
    request_digest: str | None
    binding_logical_call_id: str | None
    artifacts: tuple[tuple[UUID, str, int, str], ...] = ()

    @property
    def digest(self) -> str:
        return canonical_digest(
            {
                "run_id": str(self.run_id),
                "task_fence": self.task_fence,
                "task_revision": self.task_revision,
                "task_digest": self.task_digest,
                "plan_digest": self.plan_digest,
                "step_id": self.step_id,
                "attempt": self.attempt,
                "operation_id": (
                    None if self.operation_id is None else str(self.operation_id)
                ),
                "operation_status": self.operation_status,
                "request_digest": self.request_digest,
                "binding_logical_call_id": self.binding_logical_call_id,
                "artifacts": [
                    [str(identity), sha256, size_bytes, media_type]
                    for identity, sha256, size_bytes, media_type in self.artifacts
                ],
            }
        )


def _unsettled_operations(
    db: Session,
    task: TaskRecord,
    bindings: tuple[TaskCallBinding, ...],
) -> list[ToolOperation]:
    identities = {
        (binding.run_id or task.run_id, binding.logical_call_id) for binding in bindings
    }
    if not identities:
        return []
    from sqlalchemy import tuple_

    return (
        db.query(ToolOperation)
        .filter(
            tuple_(ToolOperation.run_id, ToolOperation.logical_call_id).in_(identities),
            ToolOperation.status.in_(_UNSETTLED_STATUSES),
        )
        .order_by(ToolOperation.id.asc())
        .all()
    )


def _unsettled_bindings(
    db: Session, task: TaskRecord, bindings: tuple[TaskCallBinding, ...]
) -> tuple[TaskCallBinding, ...]:
    """Bindings that still may have dispatched work, as 15A defines them."""
    rows = db.query(TaskStepAttempt).filter(TaskStepAttempt.task_id == task.id).all()
    settled_ordinals = {(row.run_id, row.step_id, row.ordinal) for row in rows}
    settled_operations = {row.operation_id for row in rows}
    operations = _operations_by_logical_call(
        db,
        {
            (binding.run_id or task.run_id, binding.logical_call_id)
            for binding in bindings
        },
    )
    pending: list[TaskCallBinding] = []
    for binding in bindings:
        binding_run_id = binding.run_id or task.run_id
        if (binding_run_id, binding.step_id, binding.attempt) in settled_ordinals:
            continue
        operation = operations.get(
            (binding.run_id or task.run_id, binding.logical_call_id)
        )
        if operation is not None and operation.id in settled_operations:
            continue
        pending.append(binding)
    return tuple(pending)


def _artifact_rows(
    db: Session, run: Run, task: TaskRecord, operation: ToolOperation
) -> tuple[Artifact, ...]:
    """Scope-validate the operation and its ready output artifacts."""
    if (
        operation.project_id != run.project_id
        or operation.conversation_id != run.conversation_id
        or operation.principal_id != task.initiator_id
        or operation.status not in _UNSETTLED_STATUSES
        or not operation.request_digest
    ):
        raise TaskStateError(
            "recovery_conflict", "the unsettled operation is outside this task's scope"
        )
    raw = _json(operation.output_artifact_ids, [])
    if not isinstance(raw, list):
        raise TaskStateError(
            "recovery_conflict", "the operation artifact ids are unreadable"
        )
    ids: list[UUID] = []
    for item in raw:
        try:
            ids.append(UUID(str(item)))
        except (TypeError, ValueError) as exc:
            raise TaskStateError(
                "recovery_conflict", "an operation artifact id is invalid"
            ) from exc
    if len(ids) != len(set(ids)):
        raise TaskStateError(
            "recovery_conflict", "an operation artifact id is duplicated"
        )
    artifacts = (
        {row.id: row for row in db.query(Artifact).filter(Artifact.id.in_(ids)).all()}
        if ids
        else {}
    )
    if len(artifacts) != len(ids):
        raise TaskStateError("recovery_conflict", "an operation artifact is missing")
    ordered: list[Artifact] = []
    for identity in ids:
        artifact = artifacts[identity]
        if (
            artifact.project_id != run.project_id
            or artifact.conversation_id != run.conversation_id
            or artifact.originating_run_id != run.id
            or artifact.originating_operation_id != operation.id
        ):
            raise TaskStateError(
                "recovery_conflict", "an artifact belongs to another scope"
            )
        if artifact.status != "ready":
            raise TaskStateError(
                "recovery_conflict", "an operation artifact is not committed"
            )
        ordered.append(artifact)
    return tuple(ordered)


def _evidence_for(
    operation: ToolOperation | None, artifacts: tuple[Artifact, ...]
) -> tuple[str, ...]:
    """Only the operation request digest and exact ready artifact hashes."""
    if operation is None:
        return ()
    evidence = [f"operation:{operation.request_digest}"]
    for artifact in artifacts:
        reference = f"artifact:{artifact.sha256}"
        if reference not in evidence:
            evidence.append(reference)
    if len(evidence) > 16:
        raise TaskStateError(
            "recovery_conflict", "the operation published too much evidence"
        )
    return tuple(evidence)


def _resolve_target(
    db: Session,
    run: Run,
    task: TaskRecord,
    plan: TaskPlan,
    bindings: tuple[TaskCallBinding, ...],
) -> tuple[
    ToolOperation | None,
    str,
    int,
    TaskCallBinding | None,
    tuple[Artifact, ...],
]:
    """The one unsettled operation or bound call, never a guess."""
    operations = _unsettled_operations(db, task, bindings)
    if len(operations) > 1:
        raise TaskStateError(
            "recovery_conflict",
            "recovery requires exactly one unsettled operation or bound call",
        )

    plan_steps = {step.id for step in plan.steps}
    if operations:
        operation = operations[0]
        operation_run = db.query(Run).filter(Run.id == operation.run_id).one_or_none()
        member_run_ids = {task.run_id}
        member_run_ids.update(
            row.run_id
            for row in db.query(TaskRunBinding.run_id)
            .filter(TaskRunBinding.task_id == task.id)
            .all()
        )
        if (
            operation_run is None
            or operation.run_id not in member_run_ids
            or operation_run.project_id != run.project_id
            or operation_run.conversation_id != run.conversation_id
        ):
            raise TaskStateError(
                "recovery_conflict",
                "the unsettled operation is not owned by a current task member",
            )
        attempt = (
            db.query(TaskStepAttempt)
            .filter(
                TaskStepAttempt.run_id == operation.run_id,
                TaskStepAttempt.operation_id == operation.id,
            )
            .one_or_none()
        )
        if attempt is not None:
            if attempt.plan_revision != task.current_revision:
                raise TaskStateError(
                    "recovery_conflict",
                    "the unsettled operation belongs to an earlier plan revision",
                )
            step_id, ordinal = attempt.step_id, attempt.ordinal
        else:
            matches = [
                binding
                for binding in bindings
                if (binding.run_id or task.run_id) == operation.run_id
                and binding.logical_call_id == operation.logical_call_id
            ]
            if len(matches) != 1:
                raise TaskStateError(
                    "recovery_conflict",
                    "the unsettled operation has no single bound call",
                )
            step_id, ordinal = matches[0].step_id, matches[0].attempt

        same_attempt = [
            binding
            for binding in bindings
            if (binding.run_id or task.run_id) == operation.run_id
            and binding.step_id == step_id
            and binding.attempt == ordinal
        ]
        if len(same_attempt) > 1:
            raise TaskStateError(
                "recovery_conflict",
                "more than one call is bound to the affected step attempt",
            )
        if (
            same_attempt
            and same_attempt[0].logical_call_id != operation.logical_call_id
        ):
            raise TaskStateError(
                "recovery_conflict",
                "the affected step attempt is bound to another call",
            )
        if attempt is None and len(same_attempt) != 1:
            raise TaskStateError(
                "recovery_conflict",
                "the unsettled operation is not bound to a step attempt",
            )
        for binding in same_attempt:
            if binding.plan_revision != task.current_revision:
                raise TaskStateError(
                    "recovery_conflict",
                    "the call binding belongs to an earlier plan revision",
                )
        if step_id not in plan_steps:
            raise TaskStateError(
                "recovery_conflict",
                "the affected step is not in the current plan",
            )
        artifacts = _artifact_rows(db, operation_run, task, operation)
        return (
            operation,
            step_id,
            ordinal,
            (same_attempt[0] if same_attempt else None),
            artifacts,
        )

    pending = _unsettled_bindings(db, task, bindings)
    if len(pending) != 1:
        raise TaskStateError(
            "recovery_conflict",
            "recovery requires exactly one unsettled operation or bound call",
        )
    binding = pending[0]
    if (
        binding.plan_revision != task.current_revision
        or binding.step_id not in plan_steps
    ):
        raise TaskStateError(
            "recovery_conflict",
            "the bound call does not belong to the current plan",
        )
    return None, binding.step_id, binding.attempt, binding, ()


def capture_recovery_evidence(
    db: Session,
    *,
    run_id: UUID,
    context: TaskExecutionContext | None = None,
) -> RecoveryEvidence:
    """Capture the identities a diagnosis must still match before parking."""
    run, task, plan_row, plan, bindings = _subject(db, run_id, context)
    operation, step_id, ordinal, binding, artifacts = _resolve_target(
        db, run, task, plan, bindings
    )
    return RecoveryEvidence(
        run_id=run.id,
        task_fence=task.fence,
        task_revision=task.current_revision,
        task_digest=task.digest,
        plan_digest=plan_row.digest,
        step_id=step_id,
        attempt=ordinal,
        operation_id=None if operation is None else operation.id,
        operation_status=None if operation is None else operation.status,
        request_digest=None if operation is None else operation.request_digest,
        binding_logical_call_id=None if binding is None else binding.logical_call_id,
        artifacts=tuple(
            (artifact.id, artifact.sha256, artifact.size_bytes, artifact.media_type)
            for artifact in artifacts
        ),
    )


def confirmed_recovery_choice(
    db: Session,
    *,
    run_id: UUID,
    context: TaskExecutionContext | None = None,
) -> tuple[str, str, int] | None:
    """The recovery choice this run already committed, while it still applies.

    The confirmed decision command is the intent ledger: nothing is remembered
    in memory. A repeat is spent once a newer attempt exists for that step, a
    continuation once the skip is recorded, and an abort once the task is
    cancelled. The read answers only while the durable rows still name the call
    that diagnosis bound, so a choice cannot drive a later, different one.
    """
    _run, task, plan_row, plan, bindings = _subject(db, run_id, context)
    decisions = (
        db.query(TaskDecisionRecord)
        .filter_by(run_id=run_id, kind="recovery", state="confirmed")
        .all()
    )
    if not decisions:
        return None
    decision = max(decisions, key=lambda row: row.resolved_at)
    commands = (
        db.query(TaskDecisionCommandRecord)
        .filter_by(run_id=run_id, decision_id=decision.id)
        .all()
    )
    if len(commands) != 1:
        return None
    command = commands[0]
    if command.action not in {"abort", "repeat_step", "continue_next"}:
        return None
    if command.expected_digest != decision.expected_digest:
        return None
    try:
        report = TaskRecoveryReport.model_validate_json(
            json.dumps(_json(decision.request_json, {})["recovery_report"])
        )
    except (KeyError, TypeError, ValueError):
        return None
    if (
        report.plan_revision != task.current_revision
        or report.plan_digest != plan_row.digest
        or report.step_id not in {step.id for step in plan.steps}
    ):
        return None

    attempts = (
        db.query(TaskStepAttempt)
        .filter_by(task_id=task.id, step_id=report.step_id)
        .all()
    )
    skipped = [item for item in _json(task.skipped_steps_json, [])]
    if command.action == "repeat_step":
        if any(row.ordinal > report.attempt for row in attempts):
            return None
    elif command.action == "continue_next":
        if report.step_id in skipped:
            return None
    elif task.status == "cancelled":
        return None

    # The choice only still applies while its uncertainty is still open, and
    # only while it names exactly one call: once a second call is bound at the
    # same attempt ordinal, a repeat crashed again, and the old permission may
    # not drive it - a fresh diagnosis has to bind the new operation.
    unsettled = _unsettled_bindings(db, task, bindings)
    named = [
        binding
        for binding in unsettled
        if (binding.step_id, binding.attempt) == (report.step_id, report.attempt)
    ]
    still_open = len(named) == 1
    if report.operation_id is not None:
        still_open = still_open and any(
            operation.id == report.operation_id
            for operation in _unsettled_operations(db, task, bindings)
        )
    if not still_open:
        return None
    return command.action, report.step_id, report.attempt


def _execution_config(run: Run) -> ExecutionConfigV5 | ExecutionConfigV6 | None:
    if not run.execution_configuration:
        return None
    try:
        execution_type = (
            ExecutionConfigV6 if (run.graph_version or 1) == 6 else ExecutionConfigV5
        )
        return execution_type.model_validate_json(run.execution_configuration)
    except ValueError:
        return None


def _command_still_uncertain(db: Session, run: Run, now: datetime) -> bool:
    sandbox = (
        db.query(WorkflowSandbox)
        .filter_by(project_id=run.project_id, conversation_id=run.conversation_id)
        .one_or_none()
    )
    if sandbox is None or sandbox.command_uncertain_until is None:
        return False
    deadline = sandbox.command_uncertain_until
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=UTC)
    return deadline > now


def _repeat_blockers(
    db: Session,
    run: Run,
    operation: ToolOperation,
    step,
    progress: TaskProgress,
    execution: ExecutionConfigV5 | ExecutionConfigV6 | None,
    now: datetime,
    cycle_total_attempts: int | None = None,
) -> list[str]:
    blockers: list[str] = []
    if operation.status != "admitted":
        blockers.append("the earlier command may still be running")
    dispatched = (
        db.query(ToolAttempt.id)
        .filter(ToolAttempt.operation_id == operation.id)
        .first()
    )
    if dispatched is not None:
        blockers.append("the earlier command was already dispatched")
    if _command_still_uncertain(db, run, now):
        blockers.append("the sandbox may still be running the earlier command")
    if step is None:
        blockers.append("the affected step is not in the current plan")
    else:
        if step.id in progress.verified_steps:
            blockers.append("the affected step is already verified")
        if step.id in progress.skipped_steps:
            blockers.append("the affected step was skipped")
        if step.capability is None:
            blockers.append("the affected step has no pinned capability")
        else:
            if execution is None:
                blockers.append(
                    "the affected step's pinned capability cannot be verified"
                )
            elif step.capability not in execution.allowed_capabilities:
                blockers.append("the affected step's capability is no longer allowed")
            if (
                operation.capability_id,
                operation.capability_version,
                operation.manifest_digest,
            ) != (
                step.capability.id,
                step.capability.version,
                step.capability.manifest_digest,
            ):
                blockers.append(
                    "the operation's capability does not match the affected step"
                )

    if execution is None:
        blockers.append("the pinned execution limits are unavailable")
        return blockers

    if isinstance(execution, ExecutionConfigV6):
        if cycle_total_attempts is None:
            blockers.append("the admitted repair-cycle allowance is unavailable")
            return blockers
        try:
            limits = effective_loop_limits(
                execution, cycle_total_attempts=cycle_total_attempts
            )
        except ValueError:
            blockers.append("the pinned execution limits are unavailable")
            return blockers
    else:
        limits = effective_loop_limits(execution)
    if step is not None:
        if not attempt_ceiling_allows(progress, step.id, limits=limits):
            blockers.append("the step attempt ceiling is exhausted")
        if (
            progress.counters.repairs_by_step.get(step.id, 0)
            >= limits.max_repairs_per_step
        ):
            blockers.append("the step repair ceiling is exhausted")

    counters = progress.counters
    if counters.tool_calls >= min(
        limits.max_tool_calls, execution.loop_limits.max_tool_calls
    ):
        blockers.append("the tool-call budget is exhausted")
    if counters.model_turns >= min(
        limits.max_model_turns, execution.loop_limits.max_model_turns
    ):
        blockers.append("the model-turn budget is exhausted")
    if counters.generation_attempts >= min(
        limits.max_generation_attempts, execution.loop_limits.max_generation_attempts
    ):
        blockers.append("the generation-attempt budget is exhausted")
    if counters.output_tokens >= min(
        limits.max_total_output_tokens, execution.loop_limits.max_total_output_tokens
    ):
        blockers.append("the output-token budget is exhausted")
    return blockers


def _durable_evidence_refs(db: Session, task: TaskRecord) -> set[str]:
    """Evidence a diagnosis may legitimately cite from already-committed rows."""
    refs: set[str] = set()
    rows = db.query(TaskStepAttempt).filter(TaskStepAttempt.task_id == task.id).all()
    for row in rows:
        raw = _json(row.evidence_json, [])
        if not isinstance(raw, list):
            raise TaskStateError(
                "state_corrupt", "a committed attempt evidence list is unreadable"
            )
        refs.update(item for item in raw if isinstance(item, str))
    accepted = _json(task.accepted_evidence_json, [])
    if not isinstance(accepted, list):
        raise TaskStateError(
            "state_corrupt", "the accepted evidence list is unreadable"
        )
    refs.update(item for item in accepted if isinstance(item, str))
    return refs


def _revalidate_assessment(
    assessment: TaskAssessment | None, *, step_id: str, allowed: set[str]
) -> None:
    """Refuse a diagnosis that cites evidence the durable rows cannot prove."""
    if assessment is None:
        return
    for reference in assessment.evidence_refs:
        if reference not in allowed:
            raise TaskStateError(
                "recovery_superseded",
                "the assessment cites evidence that has changed",
            )
    if assessment.step_id is not None and assessment.step_id != step_id:
        raise TaskStateError(
            "recovery_superseded", "the assessment diagnosed another step"
        )
    proposed = assessment.proposed_action
    if (
        proposed is not None
        and proposed.step_id is not None
        and proposed.step_id != step_id
    ):
        raise TaskStateError(
            "recovery_superseded", "the assessment proposed another step"
        )


def prepare_task_recovery(
    db: Session,
    *,
    run_id: UUID,
    assessment: TaskAssessment | None,
    now: datetime,
    snapshot: RecoveryEvidence | None = None,
    context: TaskExecutionContext | None = None,
) -> TaskRecoveryReport:
    """Build one evidence-backed recovery report without writing or inferring.

    The report binds the one unsettled operation, or the one bound logical call
    that has no admitted operation, to the current plan revision and step
    attempt. ``abort`` is always offered. ``repeat_step`` is offered only while
    the command is quiescent and the pinned policy, attempt ceiling and budgets
    still allow it; ``continue_next`` is offered only when no later step depends
    on the unresolved output. When ``snapshot`` is supplied, every identity in
    it must still match; otherwise the diagnosis is superseded. An assessment
    can label a recommendation, but this function never promotes it into an
    eligible choice. The caller persists the returned report atomically through
    ``park_task_wait``.
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("an aware timestamp is required")
    now = now.astimezone(UTC)

    if snapshot is not None:
        try:
            current = capture_recovery_evidence(db, run_id=run_id, context=context)
        except TaskStateError as error:
            if error.code == "recovery_conflict":
                raise TaskStateError(
                    "recovery_superseded",
                    "recovery evidence moved since the snapshot",
                ) from error
            raise
        if current.digest != snapshot.digest:
            raise TaskStateError(
                "recovery_superseded", "recovery evidence moved since the snapshot"
            )

    run, task, plan_row, plan, bindings = _subject(db, run_id, context)
    operation, step_id, ordinal, _binding, artifacts = _resolve_target(
        db, run, task, plan, bindings
    )
    steps = {step.id: step for step in plan.steps}
    step = steps.get(step_id)
    if step is None:
        raise TaskStateError(
            "recovery_conflict", "the affected step is not in the current plan"
        )
    evidence = _evidence_for(operation, artifacts)
    _revalidate_assessment(
        assessment,
        step_id=step_id,
        allowed=set(evidence) | _durable_evidence_refs(db, task),
    )

    eligible: list[RecoveryAction] = ["abort"]
    blockers: list[str] = []
    if operation is None:
        blockers.extend(
            (
                "the bound call has no admitted operation to repeat",
                "the bound call has no admitted operation to continue",
            )
        )
    else:
        progress = reconcile_task_projection(db, run_id=run_id, context=context)
        execution = _execution_config(run)
        cycle_total_attempts = None
        if isinstance(execution, ExecutionConfigV6):
            from .models import TaskRepairCycle

            cycle = (
                db.query(TaskRepairCycle)
                .filter_by(task_id=task.id, status="active")
                .order_by(TaskRepairCycle.ordinal.desc())
                .first()
            )
            if cycle is not None and cycle.ordinal == 1 and cycle.grant_id is None:
                cycle_total_attempts = cycle.total_attempts
        repeat_blockers = _repeat_blockers(
            db,
            run,
            operation,
            step,
            progress,
            execution,
            now,
            cycle_total_attempts=cycle_total_attempts,
        )
        if repeat_blockers:
            blockers.extend(repeat_blockers)
        else:
            eligible.append("repeat_step")

        if any(step_id in candidate.depends_on for candidate in plan.steps):
            blockers.append("a later step depends on the unresolved step's output")
        else:
            eligible.append("continue_next")

    if assessment is None:
        explanation = _EVIDENCE_ONLY_EXPLANATION
        unknowns: tuple[str, ...] = ()
        risks: tuple[str, ...] = ()
        recommended: RecoveryAction | None = None
    else:
        explanation = assessment.explanation
        unknowns = assessment.unknowns
        risks = assessment.risks
        recommended = (
            assessment.recommended_recovery_action
            if assessment.failure == "uncertain"
            else None
        )

    return TaskRecoveryReport(
        plan_revision=task.current_revision,
        plan_digest=plan_row.digest,
        step_id=step_id,
        attempt=ordinal,
        operation_id=None if operation is None else operation.id,
        explanation=explanation,
        evidence_refs=evidence,
        unknowns=unknowns,
        risks=risks,
        recommended_action=recommended,
        eligible_actions=tuple(eligible),
        blockers=tuple(blockers),
    )


def _close_interrupted_calls(
    invocation, *, step_id: str, below_attempt: int
) -> int:
    """Close transcript calls a chosen repeat is about to supersede.

    A worker that died after admitting a call leaves that call's assistant
    turn open, and the transcript machinery refuses to continue a model
    conversation over an unresolved call. The choice says the step runs
    again, so the open turn is closed with what the records prove: no result
    was committed, and nothing here states whether the call ran.

    The task is read through the invocation's admitted context, which is how
    a v6 successor run reaches its task: ``read_progress`` refuses to resolve
    a v6 task from a bare run id, so a repeat on a v6 lane carries its
    ``TaskExecutionContext`` and closes only the calls that same durable task
    proves unresolved.
    """
    with invocation.session_factory() as db:
        entries = read_transcript(db, invocation.claim.run_id)
        progress = read_progress(
            db,
            invocation.claim.run_id,
            context=getattr(invocation, "task_context", None),
        )
    settled = {(attempt.step_id, attempt.attempt) for attempt in progress.attempts}
    owed = {
        binding.logical_call_id
        for binding in progress.call_bindings
        if binding.step_id == step_id
        and binding.attempt < below_attempt
        and (binding.step_id, binding.attempt) not in settled
    }
    if not owed:
        return 0
    resolved = {
        entry.message.tool_call_id
        for entry in entries
        if entry.message.role == "tool" and entry.message.tool_call_id
    }
    closed = 0
    for entry in entries:
        if entry.message.role != "assistant" or not entry.message.tool_calls:
            continue
        if not set(entry.logical_call_ids) & owed:
            continue
        for call in entry.message.tool_calls:
            if call.provider_call_id in resolved:
                continue
            with invocation.session_factory() as db:
                append_transcript(
                    db,
                    invocation.claim,
                    entry.model_turn_ordinal,
                    ChatMessage(
                        role="tool",
                        name=call.name,
                        tool_call_id=call.provider_call_id,
                        content=(
                            '{"status":"interrupted","note":"The worker stopped '
                            "before this call's result was committed; the records "
                            'do not say whether it ran."}'
                        ),
                    ),
                )
                db.commit()
            closed += 1
    return closed
