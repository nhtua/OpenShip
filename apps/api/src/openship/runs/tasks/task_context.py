"""Immutable authority carried by one admitted task execution."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.orm import Session

from ..models import Run
from ..sessions.models import ConversationSession
from .models import TaskPlanRecord, TaskRecord, TaskRepairCycle, TaskRunBinding
from .v6_contracts import ExecutionConfigV6


@dataclass(frozen=True, slots=True)
class TaskExecutionContext:
    """The current run's membership in a task and its pinned session snapshot."""

    graph_version: int
    run_id: UUID
    task_id: UUID | None
    session_id: UUID | None
    session_epoch: int | None
    pinned_configuration: ExecutionConfigV6
    plan_revision: int
    plan_digest: str | None = None
    cycle_id: UUID | None = None
    cycle_ordinal: int | None = None
    cycle_total_attempts: int | None = None
    cycle_grant_id: UUID | None = None

    @classmethod
    def from_admitted(
        cls,
        *,
        run_id: UUID,
        execution: ExecutionConfigV6,
        task_id: UUID | None,
        plan_revision: int = 0,
        plan_digest: str | None = None,
        cycle_id: UUID | None = None,
        cycle_ordinal: int | None = None,
        cycle_total_attempts: int | None = None,
        cycle_grant_id: UUID | None = None,
    ) -> TaskExecutionContext:
        if not isinstance(execution, ExecutionConfigV6):
            raise TypeError("current task execution requires the admitted v6 snapshot")
        return cls(
            graph_version=6,
            run_id=run_id,
            task_id=task_id,
            session_id=execution.session_id,
            session_epoch=execution.session_epoch,
            pinned_configuration=execution,
            plan_revision=plan_revision,
            plan_digest=plan_digest,
            cycle_id=cycle_id,
            cycle_ordinal=cycle_ordinal,
            cycle_total_attempts=cycle_total_attempts,
            cycle_grant_id=cycle_grant_id,
        )

    @property
    def max_plan_steps(self) -> int:
        return self.pinned_configuration.episode_limits.max_plan_steps


def current_task_context(db: Session, *, run_id: UUID) -> TaskExecutionContext:
    """Resolve the current v6 task/session authority for a member run."""
    run = db.get(Run, run_id)
    if run is None or (run.graph_version or 1) != 6:
        raise ValueError("current task context requires a v6 chat run")
    binding = db.query(TaskRunBinding).filter_by(run_id=run.id).one_or_none()
    task = (
        db.get(TaskRecord, binding.task_id)
        if binding is not None
        else db.query(TaskRecord).filter_by(run_id=run.id).one_or_none()
    )
    if task is None or task.graph_version != 6:
        raise ValueError("the current run is not a member of a v6 task")
    recorded = run.execution_configuration
    if recorded is None and run.id != task.run_id:
        # An approval-recorded successor carries no snapshot of its own until
        # the admission door pins it at its claim, so before that claim it
        # reads the task's own root snapshot -- the same payload the door
        # writes, re-rooted by construction -- and this reader writes nothing.
        root = db.get(Run, task.run_id)
        recorded = root.execution_configuration if root is not None else None
    execution = ExecutionConfigV6.model_validate_json(recorded or "")
    session = db.get(ConversationSession, execution.session_id)
    if (
        session is None
        or session.conversation_id != run.conversation_id
        or session.project_id != run.project_id
        or session.epoch != execution.session_epoch
        or execution.task_context.root_run_id != task.run_id
    ):
        raise ValueError("the v6 session/task binding is stale")
    plan = (
        db.query(TaskPlanRecord)
        .filter_by(task_id=task.id, revision=task.current_revision)
        .one_or_none()
        if task.current_revision > 0
        else None
    )
    cycle = (
        db.query(TaskRepairCycle)
        .filter_by(task_id=task.id, status="active")
        .order_by(TaskRepairCycle.ordinal.desc())
        .first()
    )
    return TaskExecutionContext.from_admitted(
        run_id=run.id,
        execution=execution,
        task_id=task.id,
        plan_revision=0 if plan is None else plan.revision,
        plan_digest=None if plan is None else plan.digest,
        cycle_id=None if cycle is None else cycle.id,
        cycle_ordinal=None if cycle is None else cycle.ordinal,
        cycle_total_attempts=None if cycle is None else cycle.total_attempts,
        cycle_grant_id=None if cycle is None else cycle.grant_id,
    )
