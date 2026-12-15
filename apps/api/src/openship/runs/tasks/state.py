"""Fenced, version-checked task state transitions.

The caller owns the transaction. Every mutation validates the worker claim,
the run fence and the current task revision, and appends its public event in
the same transaction so a rollback cannot leave one half visible.

Execution outcomes are never copied from a caller's assertion: the committed
``ToolOperation`` row (and the artifacts it owns) remains the only source of
an attempt's result, digests and evidence.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ...artifacts.contracts import ArtifactRef
from ...artifacts.models import Artifact
from ...chat.models import Conversation
from ...config import settings
from ...events.service import append_event
from ...execution.models import ToolOperation
from ...workspace.models import Project
from ..models import Run, RunJob
from ..queue import Claim
from ..sessions.models import ConversationSession
from .contracts import (
    ExecutionConfigV5,
    TaskAttempt,
    TaskCallBinding,
    TaskCounters,
    TaskDecision,
    TaskLimits,
    TaskPlan,
    TaskRecoveryReport,
    TaskStep,
    VerificationReport,
)
from .models import (
    TaskDecisionRecord,
    TaskGrantRecord,
    TaskPlanRecord,
    TaskRecord,
    TaskRepairCycle,
    TaskRunBinding,
    TaskStepAttempt,
)
from .projections import TaskProgressProjection, TaskStepProgress, read_task_summary
from .task_context import TaskExecutionContext
from .v6_contracts import (
    ExecutionConfigV6,
    TaskPlanV2,
    TaskPlanV3,
    canonical_plan_bytes,
    parse_canonical_plan,
)
from .v6_decisions import TaskDecisionError, consume_repair_cycle_grant
from .v6_state import TaskCycleError, task_for_run, validate_attempt_cycle

TERMINAL_RUN_STATUSES = frozenset(
    {"completed", "failed", "cancelled", "timed_out", "stale"}
)
_OPERATION_OUTCOMES = {
    "succeeded": "succeeded",
    "failed": "failed",
    "cancelled": "failed",
    "interrupted": "interrupted",
}
_TERMINAL_ATTEMPT_STATUSES = frozenset(
    {"succeeded", "failed", "interrupted", "uncertain"}
)


class TaskStateError(RuntimeError):
    """A safe, code-bearing refusal from the task state boundary."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass
class _ClaimState:
    run: Run
    job: RunJob
    task: TaskRecord | None
    context: TaskExecutionContext | None = None


def _now() -> datetime:
    return datetime.now(UTC)


def _json(text: str | None, default):
    if text is None or text == "":
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError) as exc:
        raise TaskStateError("state_corrupt", "task state is not valid JSON") from exc


def _counters(task: TaskRecord) -> TaskCounters:
    try:
        return TaskCounters.model_validate(_json(task.counters_json, {}))
    except ValueError as exc:
        raise TaskStateError("state_corrupt", "task counters are invalid") from exc


def _verified_outputs(task: TaskRecord) -> tuple[ArtifactRef, ...]:
    raw = _json(task.verified_outputs_json, [])
    try:
        items = []
        for item in raw:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                # The durable JSON stores UUIDs as strings; the strict contract
                # wants the instance itself, so re-materialise it here.
                item = {**item, "id": uuid.UUID(item["id"])}
            items.append(item)
        return tuple(ArtifactRef.model_validate(item) for item in items)
    except ValueError as exc:
        raise TaskStateError("state_corrupt", "verified outputs are invalid") from exc


def _verified_steps(task: TaskRecord) -> tuple[str, ...]:
    raw = _json(task.verified_steps_json, [])
    return tuple(raw)


def _call_bindings(task: TaskRecord) -> tuple[TaskCallBinding, ...]:
    raw = _json(task.call_bindings_json, [])
    try:
        bindings = []
        for item in raw:
            if isinstance(item, dict) and isinstance(item.get("run_id"), str):
                item = {**item, "run_id": uuid.UUID(item["run_id"])}
            bindings.append(TaskCallBinding.model_validate(item))
        return tuple(bindings)
    except (TypeError, ValueError) as invalid:
        raise TaskStateError(
            "state_corrupt", "task call bindings are invalid"
        ) from invalid


def _stored_plan_digest(payload: str) -> str:
    """The v6 plan-row identity: the digest of the stored document itself.

    A v6 lane writes its current revision as a ``TaskPlanV2`` document and
    pins ``TaskPlanRecord.digest`` to the sha256 of exactly that JSON (the
    same identity ``v6_state`` gates complete against), so a v2 row carries
    its digest as storage, not as a model-computed property.
    """
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _load_plan(row: TaskPlanRecord) -> TaskPlan | TaskPlanV2 | TaskPlanV3:
    """Read one plan row through its stored identity - v1 shape or v6 shape.

    Both documents expose the step identities every reader below needs
    (``step.id``), so the fenced state machine reads either honestly; a row
    that validates as neither, or whose stored digest disagrees with the
    document it carries, stays corrupt - never a guess.
    """
    try:
        plan = TaskPlan.model_validate_json(row.plan_json)
    except ValueError:
        try:
            plan = parse_canonical_plan(row.plan_json)
        except (ValueError, TypeError) as exc:
            raise TaskStateError("state_corrupt", "stored plan is invalid") from exc
        if plan.revision != row.revision or row.digest != _stored_plan_digest(row.plan_json):
            raise TaskStateError(
                "state_corrupt", "stored plan identity does not match its digest"
            )
        return plan
    if plan.revision != row.revision or plan.digest != row.digest:
        raise TaskStateError(
            "state_corrupt", "stored plan identity does not match its digest"
        )
    return plan


def _current_plan(db, task: TaskRecord) -> TaskPlanRecord | None:
    return (
        db.query(TaskPlanRecord)
        .filter(
            TaskPlanRecord.task_id == task.id,
            TaskPlanRecord.revision == task.current_revision,
        )
        .one_or_none()
    )


def _validated_attempt_cycle(
    db, task: TaskRecord, context: TaskExecutionContext | None, attempt: int
) -> TaskRepairCycle:
    if context is None or context.graph_version != 6 or context.task_id != task.id:
        raise TaskStateError(
            "cycle_authority", "current validated task cycle authority is required"
        )
    if (
        context.cycle_id is None
        or context.cycle_ordinal is None
        or context.cycle_total_attempts is None
    ):
        raise TaskStateError(
            "cycle_authority",
            "a validated task repair-cycle authority is unavailable",
        )
    cycle = (
        db.query(TaskRepairCycle)
        .filter(
            TaskRepairCycle.id == context.cycle_id,
            TaskRepairCycle.task_id == task.id,
        )
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if (
        cycle is None
        or cycle.ordinal != context.cycle_ordinal
        or cycle.total_attempts != context.cycle_total_attempts
        or cycle.grant_id != context.cycle_grant_id
        or cycle.status != "active"
    ):
        raise TaskStateError(
            "cycle_authority", "the admitted task repair cycle is stale or invalid"
        )
    # Grant authority arrives with the ledger (D2b Option A): a fabricated
    # reference on the initial cycle still refuses FIRST, before any grant
    # row is read. A non-initial cycle opens only when this task's own
    # durable grant names it, and that grant is spent exactly once - at the
    # cycle's FIRST true admission. Both recorder legs reach the opening
    # ordinal (task_graph.py binds the call AND records the result there,
    # and the result door supports idempotent replays), so the spend is
    # consulted BEFORE consuming: a grant already consumed for this task
    # and this cycle - named by the active-cycle authority row validated
    # above - re-enters ADMITTED without re-consuming, and only a still
    # open grant is spent, through the maintained ledger authority. The
    # door mints and widens nothing.
    if cycle.grant_id is not None and cycle.ordinal == 1:
        raise TaskStateError(
            "cycle_grant_invalid",
            "the initial repair cycle cannot use a fabricated grant reference",
        )
    if cycle.ordinal > 1:
        if cycle.grant_id is None:
            raise TaskStateError(
                "cycle_grant_unavailable",
                "no unconsumed repair-cycle grant names that cycle for this task",
            )
        spent_row = (
            db.query(TaskGrantRecord)
            .filter_by(
                task_id=task.id,
                kind="repair_cycle",
                cycle_ordinal=cycle.ordinal,
            )
            .filter(TaskGrantRecord.id == cycle.grant_id)
            .filter(TaskGrantRecord.state == "consumed")
            .one_or_none()
        )
        if spent_row is None:
            first_attempt = (cycle.ordinal - 1) * cycle.total_attempts + 1
            if attempt == first_attempt:
                try:
                    consume_repair_cycle_grant(
                        db,
                        task_id=task.id,
                        cycle_ordinal=cycle.ordinal,
                        grant_id=cycle.grant_id,
                        now=_now(),
                    )
                except TaskDecisionError as spent:
                    raise TaskStateError(spent.code, str(spent)) from spent
            else:
                raise TaskStateError(
                    "cycle_grant_unavailable",
                    "no unconsumed repair-cycle grant names that cycle for this task",
                )
    if cycle.total_attempts > settings.planning_v2_total_attempts_per_cycle:
        raise TaskStateError(
            "cycle_budget_exceeded",
            "the repair-cycle allowance exceeds the operator-configured bound",
        )
    try:
        validate_attempt_cycle(
            attempt_ordinal=attempt,
            cycle_ordinal=cycle.ordinal,
            total_attempts=cycle.total_attempts,
            grant_id=cycle.grant_id,
        )
    except TaskCycleError as invalid:
        raise TaskStateError(invalid.code, str(invalid)) from invalid
    return cycle


def _pending_decision(db, task: TaskRecord) -> TaskDecision | None:
    row = (
        db.query(TaskDecisionRecord)
        .filter(
            TaskDecisionRecord.task_id == task.id,
            TaskDecisionRecord.state == "open",
        )
        .one_or_none()
    )
    if row is None or row.plan_revision != task.current_revision:
        return None
    report = _json(row.request_json, {}).get("recovery_report")
    return TaskDecision(
        request_id=row.request_id,
        kind=row.kind,
        plan_revision=row.plan_revision,
        expected_digest=row.expected_digest,
        expires_at=(
            row.expires_at.replace(tzinfo=UTC)
            if row.expires_at.tzinfo is None
            else row.expires_at
        ),
        recovery_report=(
            TaskRecoveryReport.model_validate_json(json.dumps(report))
            if report is not None
            else None
        ),
    )


def _step_status(
    step_id: str, attempts: tuple[TaskAttempt, ...], verified_steps: tuple[str, ...]
) -> str:
    if step_id in verified_steps:
        return "verified"
    if not attempts:
        return "pending"
    statuses = {attempt.status for attempt in attempts}
    for candidate in ("succeeded", "running", "interrupted", "uncertain", "failed"):
        if candidate in statuses:
            return candidate
    return "uncertain"


def _project(db, task: TaskRecord | None) -> TaskProgressProjection:
    if task is None:
        # A run with no task record is pre-plan: revision 0, not the contract's
        # default of revision 1, which belongs to a plan's first revision.
        return TaskProgressProjection(current_revision=0, status="unknown")
    plan_row = _current_plan(db, task)
    plan = _load_plan(plan_row) if plan_row is not None else None
    active_ids = {step.id for step in plan.steps} if plan is not None else set()
    archived_ids = (
        tuple(
            archived_id
            for milestone in plan.milestones
            for archived_id in milestone.archived_step_ids
        )
        if isinstance(plan, TaskPlanV3)
        else ()
    )
    verified_steps = tuple(
        step_id for step_id in _verified_steps(task) if step_id in active_ids
    )
    skipped_steps = tuple(
        step_id for step_id in _json(task.skipped_steps_json, []) if step_id in active_ids
    )

    rows_by_step: dict[str, list[TaskStepAttempt]] = {}
    if plan is not None:
        rows = (
            db.query(TaskStepAttempt)
            .filter(
                TaskStepAttempt.task_id == task.id,
                TaskStepAttempt.step_id.in_([step.id for step in plan.steps]),
            )
            .order_by(TaskStepAttempt.step_id.asc(), TaskStepAttempt.ordinal.asc())
            .all()
        )
        for row in rows:
            rows_by_step.setdefault(row.step_id, []).append(row)

    steps: list[TaskStepProgress] = []
    flat_attempts: list[TaskAttempt] = []
    if plan is not None:
        for step in plan.steps:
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
                for row in rows_by_step.get(step.id, ())
            )
            flat_attempts.extend(attempts)
            # A v6 plan step names itself with a title and orders itself with
            # ``dependencies``; the projection's vocabulary is the v1 one, so
            # the v2 step's own fields fill the same slots - never an
            # invention: identity, copy, and order come from the stored plan.
            steps.append(
                TaskStepProgress(
                    id=step.id,
                    intent=step.intent if isinstance(step, TaskStep) else step.title,
                    depends_on=step.depends_on if isinstance(step, TaskStep) else step.dependencies,
                    status=_step_status(step.id, attempts, verified_steps),
                    attempts=attempts,
                )
            )

    return TaskProgressProjection(
        current_revision=task.current_revision,
        status=task.status,
        step_ids=tuple(step.id for step in steps),
        attempts=tuple(flat_attempts),
        verified_outputs=_verified_outputs(task),
        verified_steps=verified_steps,
        skipped_steps=skipped_steps,
        call_bindings=_call_bindings(task),
        pending_decision=_pending_decision(db, task),
        counters=_counters(task),
        last_disposition=task.last_disposition,
        steps=tuple(steps),
        archived_step_ids=archived_ids,
    )


def _commit_projection(db, task: TaskRecord) -> TaskProgressProjection:
    """Commit the complete mutation in its owned v6 session; v5 stays caller-owned."""
    projection = _project(db, task)
    if task.graph_version == 6:
        db.commit()
    return projection


def _run_mutation(db, context, mutation: Callable[[Session], TaskProgressProjection]):
    """Run v6 state mutation in a session isolated from caller-owned work."""
    if context is None or context.graph_version != 6:
        return mutation(db)
    owned = Session(bind=db.get_bind())
    try:
        return mutation(owned)
    except BaseException:
        owned.rollback()
        raise
    finally:
        owned.close()


def _task_from_context(db, context: TaskExecutionContext) -> TaskRecord | None:
    run = db.query(Run).filter(Run.id == context.run_id).one_or_none()
    if run is None or (run.graph_version or 1) != context.graph_version:
        raise TaskStateError(
            "task_context", "the admitted context does not match the run"
        )
    if context.graph_version == 6:
        session = db.get(ConversationSession, context.session_id)
        try:
            pinned = ExecutionConfigV6.model_validate_json(
                run.execution_configuration or ""
            )
        except ValueError as invalid:
            raise TaskStateError(
                "task_context", "the pinned v6 configuration is unreadable"
            ) from invalid
        if (
            session is None
            or session.epoch != context.session_epoch
            or session.conversation_id != run.conversation_id
            or session.project_id != run.project_id
            or session.owner_run_id != run.id
            or pinned != context.pinned_configuration
        ):
            raise TaskStateError(
                "task_context", "the admitted session snapshot is stale"
            )
    task = task_for_run(db, context.run_id)
    if task is not None and context.task_id is not None and task.id != context.task_id:
        raise TaskStateError(
            "task_membership",
            "the admitted context does not match current task membership",
        )
    if task is not None and context.task_id is None and task.run_id != context.run_id:
        raise TaskStateError(
            "task_membership", "a successor run requires explicit task membership"
        )
    if task is not None and (
        task.graph_version != 6
        or task.run_id != context.pinned_configuration.task_context.root_run_id
        or task.conversation_id != run.conversation_id
        or task.project_id != run.project_id
        or task.initiator_id != context.pinned_configuration.task_context.initiator_id
    ):
        raise TaskStateError(
            "task_membership", "the task does not belong to the admitted session"
        )
    if task is None and context.task_id is not None:
        raise TaskStateError(
            "task_membership", "the admitted task is not a member of the current run"
        )
    if (
        task is not None
        and context.plan_revision > 0
        and task.current_revision != context.plan_revision
    ):
        raise TaskStateError(
            "stale_revision", "the admitted plan revision has advanced"
        )
    if task is not None and context.plan_digest is not None:
        current_plan = _current_plan(db, task)
        if current_plan is None or current_plan.digest != context.plan_digest:
            raise TaskStateError(
                "stale_revision", "the admitted plan identity has changed"
            )
    return task


def read_progress(
    db, run_id: uuid.UUID | None = None, *, context: TaskExecutionContext | None = None
) -> TaskProgressProjection:
    """Read the current durable projection without locking or mutating."""
    if context is not None:
        return _project(db, _task_from_context(db, context))
    if run_id is None:
        raise TypeError("run_id or task execution context is required")
    run = db.get(Run, run_id)
    if run is not None and (run.graph_version or 1) == 6:
        raise TaskStateError(
            "task_context", "v6 task progress requires current task membership"
        )
    task = db.query(TaskRecord).filter(TaskRecord.run_id == run_id).one_or_none()
    return _project(db, task)


def _progress_payload(db, task: TaskRecord, run_id: uuid.UUID) -> dict:
    """The public progress view for the event stream.

    It is the same ``TaskSummary`` the run reads and the snapshot return,
    minus the plan (its own ``task.plan_proposed`` event) and the open
    decision (its own request and resolution events).
    """
    summary = read_task_summary(db, run_id)
    if summary is None:
        raise TaskStateError("task_missing", "the current run has no task membership")
    payload = summary.model_dump(mode="json")
    payload.pop("plan", None)
    payload.pop("pending_decision", None)
    return payload


def read_plan(
    db, run_id: uuid.UUID | None = None, *, context: TaskExecutionContext | None = None
) -> TaskPlan | TaskPlanV2 | TaskPlanV3 | None:
    """The plan this run is on, as its durable record says, without locking.

    A resumed graph invocation has no checkpoint draft to read, so the step
    machinery needs the same record ``save_plan`` wrote: the current revision,
    with its step intents, capabilities and expectations. Nothing is rebuilt
    from a model draft here.
    """
    if context is not None:
        task = _task_from_context(db, context)
    else:
        if run_id is None:
            raise TypeError("run_id or task execution context is required")
        run = db.get(Run, run_id)
        if run is not None and (run.graph_version or 1) == 6:
            raise TaskStateError(
                "task_context", "v6 task plans require current task membership"
            )
        task = db.query(TaskRecord).filter(TaskRecord.run_id == run_id).one_or_none()
    if task is None:
        return None
    row = _current_plan(db, task)
    if row is None:
        return None
    return _load_plan(row)


def _claim_state(
    db, claim: Claim, context: TaskExecutionContext | None = None
) -> _ClaimState:
    if not isinstance(claim, Claim):
        raise TaskStateError("invalid_claim", "a worker claim is required")
    if claim.user_id is None:
        raise TaskStateError("invalid_claim", "the claim has no initiator")

    identity = (
        db.query(Run.conversation_id, Run.project_id)
        .filter(Run.id == claim.run_id)
        .one_or_none()
    )
    if identity is None:
        raise TaskStateError("run_not_found", "the claimed run does not exist")

    # Lock order: active conversation/project scope, then run/job, then task.
    conversation = (
        db.query(Conversation)
        .filter(Conversation.id == identity.conversation_id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    project = (
        db.query(Project)
        .filter(Project.id == identity.project_id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if conversation is None or project is None:
        raise TaskStateError("run_not_found", "the claimed run scope is missing")
    if conversation.user_id != claim.user_id:
        raise TaskStateError(
            "claim_scope", "the claim is not owned by this run's initiator"
        )

    session = None
    if context is not None and context.graph_version == 6:
        session = (
            db.query(ConversationSession)
            .filter(
                ConversationSession.id == context.session_id,
                ConversationSession.conversation_id == conversation.id,
                ConversationSession.project_id == project.id,
            )
            .with_for_update()
            .populate_existing()
            .one_or_none()
        )

    run = (
        db.query(Run)
        .filter(Run.id == claim.run_id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    job = (
        db.query(RunJob)
        .filter(RunJob.run_id == claim.run_id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if context is not None and context.graph_version == 6:
        binding = (
            db.query(TaskRunBinding)
            .filter(TaskRunBinding.run_id == claim.run_id)
            .one_or_none()
        )
        if binding is not None:
            task = (
                db.query(TaskRecord)
                .filter(TaskRecord.id == binding.task_id)
                .with_for_update()
                .populate_existing()
                .one_or_none()
            )
        else:
            task = (
                db.query(TaskRecord)
                .filter(TaskRecord.run_id == claim.run_id)
                .with_for_update()
                .populate_existing()
                .one_or_none()
            )
    else:
        task = (
            db.query(TaskRecord)
            .filter(TaskRecord.run_id == claim.run_id)
            .with_for_update()
            .populate_existing()
            .one_or_none()
        )

    if run is None:
        raise TaskStateError("run_not_found", "the claimed run does not exist")
    graph_version = run.graph_version or 1
    if run.kind != "chat" or graph_version not in {5, 6}:
        raise TaskStateError(
            "run_not_task", "task state is only valid for an admitted chat task run"
        )
    if graph_version == 6:
        if context is None or context.graph_version != 6 or context.run_id != run.id:
            raise TaskStateError(
                "task_context", "a current admitted task context is required"
            )
        if not isinstance(context.pinned_configuration, ExecutionConfigV6):
            raise TaskStateError(
                "task_context", "the pinned v6 configuration is unreadable"
            )
        execution = context.pinned_configuration
        try:
            pinned = ExecutionConfigV6.model_validate_json(
                run.execution_configuration or ""
            )
        except ValueError as invalid:
            raise TaskStateError(
                "task_context", "the pinned v6 configuration is unreadable"
            ) from invalid
        if (
            session is None
            or session.epoch != context.session_epoch
            or session.conversation_id != run.conversation_id
            or session.project_id != run.project_id
            or session.owner_run_id != run.id
            or session.owner_fence != claim.fence
            or execution.session_id != session.id
            or execution.session_epoch != session.epoch
            or pinned != execution
            or execution.task_context.root_run_id
            != (task.run_id if task is not None else run.id)
        ):
            raise TaskStateError(
                "task_context", "the task context does not match the current session"
            )
        if task is not None and (
            task.graph_version != 6
            or task.conversation_id != run.conversation_id
            or task.project_id != run.project_id
            or task.initiator_id != claim.user_id
        ):
            raise TaskStateError(
                "task_membership", "the task does not belong to the current session"
            )
        if (
            task is not None
            and context.task_id is not None
            and task.id != context.task_id
        ):
            raise TaskStateError(
                "task_membership", "the task is not a member of the current run"
            )
        if task is not None and context.task_id is None and task.run_id != run.id:
            raise TaskStateError(
                "task_membership", "a successor run requires explicit task membership"
            )
        if task is not None and context.plan_revision > 0:
            current_plan = _current_plan(db, task)
            if task.current_revision != context.plan_revision or (
                context.plan_digest is not None
                and (current_plan is None or current_plan.digest != context.plan_digest)
            ):
                raise TaskStateError(
                    "stale_revision", "the admitted plan identity has changed"
                )
        if task is None and context.task_id is not None:
            raise TaskStateError(
                "task_membership", "the task is not a member of the current run"
            )
    elif context is not None and (
        context.graph_version != 5 or context.run_id != run.id
    ):
        raise TaskStateError("task_context", "the task context does not match the run")
    if run.status in TERMINAL_RUN_STATUSES:
        raise TaskStateError("run_terminal", "the run is already terminal")
    if run.fence != claim.fence:
        raise TaskStateError("stale_claim", "the run fence has moved")
    if job is None or job.fence != claim.fence or job.owner_id != claim.worker_id:
        raise TaskStateError("stale_claim", "the job is not owned by this claim")
    return _ClaimState(run=run, job=job, task=task, context=context)


def _default_context(run: Run, claim: Claim) -> dict:
    """The task context pinned at admission, or the legacy conversation shape.

    A v5 admission writes its context into the run's execution snapshot. That
    pinned mode is authoritative for the task; the account's current
    preference is never re-read here. Runs created before admission pinned a
    context (tests and historical fixtures) keep the prior defaults.
    """
    legacy = {
        "root_run_id": str(run.id),
        "project_id": str(run.project_id),
        "conversation_id": str(run.conversation_id),
        "initiator_id": str(claim.user_id),
        "scope": "conversation",
        "mode": "copilot",
        "graph_version": 5,
    }
    if not run.execution_configuration:
        return legacy
    try:
        if (run.graph_version or 1) == 6:
            config = ExecutionConfigV6.model_validate_json(run.execution_configuration)
        else:
            config = ExecutionConfigV5.model_validate_json(run.execution_configuration)
    except ValueError as exc:
        raise TaskStateError(
            "state_corrupt", "the task run execution configuration is invalid"
        ) from exc
    context = config.task_context
    if (
        context.root_run_id != run.id
        or context.project_id != run.project_id
        or context.conversation_id != run.conversation_id
        or context.initiator_id != claim.user_id
    ):
        raise TaskStateError(
            "state_corrupt", "the pinned task context does not match its run"
        )
    return context.model_dump(mode="json")


def _save_plan(
    db,
    claim: Claim,
    plan: TaskPlan | TaskPlanV2 | TaskPlanV3,
    *,
    expected_revision: int,
    context: TaskExecutionContext | None = None,
    new_turn_plan: bool = False,
) -> TaskProgressProjection:
    """Persist one validated plan revision, refusing stale or rewritten plans.

    The canonical v6 document is the single executable plan contract: a
    :class:`TaskPlanV2` or :class:`TaskPlanV3` is stored as its canonical bytes
    and its digest is the SHA-256 of exactly those bytes, so approval, execution
    and verification share one identity. The v5 branch stays only for inventoried
    maintained manual callers, never as an agent fallback.
    """
    canonical = isinstance(plan, (TaskPlanV2, TaskPlanV3))
    if not isinstance(plan, (TaskPlan, TaskPlanV2, TaskPlanV3)):
        raise TaskStateError("invalid_plan", "a strict task plan is required")
    if not canonical and plan.status != "validated":
        raise TaskStateError(
            "plan_not_validated", "only a server-validated plan can be saved"
        )
    if not isinstance(expected_revision, int) or expected_revision < 0:
        raise TaskStateError(
            "stale_revision", "expected_revision must be the current revision"
        )

    state = _claim_state(db, claim, context)
    task = state.task
    if canonical:
        stored = canonical_plan_bytes(plan)
        digest = _stored_plan_digest(stored.decode("utf-8"))
    else:
        stored = None
        digest = plan.digest
    if context is not None:
        max_steps = context.max_plan_steps
    elif (state.run.graph_version or 1) == 5 and state.run.execution_configuration:
        max_steps = ExecutionConfigV5.model_validate_json(
            state.run.execution_configuration
        ).task_limits.max_steps
    elif (state.run.graph_version or 1) == 5:
        max_steps = TaskLimits().max_steps
    else:
        max_steps = 0
    if max_steps and len(plan.steps) > max_steps:
        raise TaskStateError(
            "plan_limit", "the plan exceeds the admitted task step allowance"
        )

    archived_step_ids = (
        {
            step_id
            for milestone in plan.milestones
            for step_id in milestone.archived_step_ids
        }
        if isinstance(plan, TaskPlanV3)
        else set()
    )

    if task is None:
        if expected_revision != 0 or plan.revision != 1:
            raise TaskStateError(
                "stale_revision",
                "a new task starts at revision 1 with expected_revision 0",
            )
        if archived_step_ids:
            raise TaskStateError(
                "recovery_history_conflict",
                "an initial plan revision cannot archive prior steps",
            )
        task_defaults = _default_context(state.run, claim)
        task = TaskRecord(
            id=(plan.task_id if canonical else None),
            run_id=state.run.id,
            project_id=state.run.project_id,
            conversation_id=state.run.conversation_id,
            initiator_id=claim.user_id,
            scope=task_defaults["scope"],
            mode=task_defaults["mode"],
            graph_version=(
                state.run.graph_version or int(task_defaults["graph_version"])
            ),
            current_revision=1,
            status="planned",
            digest=digest,
            fence=claim.fence,
            context_json=json.dumps(task_defaults),
            counters_json=TaskCounters().model_dump_json(),
            accepted_evidence_json="[]",
            verified_outputs_json="[]",
            verified_steps_json="[]",
            last_disposition="none",
        )
        db.add(task)
        db.flush()
        if task.graph_version == 6:
            from .v6_state import bind_task_run

            bind_task_run(db, task_id=task.id, run_id=state.run.id)
    else:
        existing = (
            db.query(TaskPlanRecord)
            .filter(
                TaskPlanRecord.task_id == task.id,
                TaskPlanRecord.revision == plan.revision,
            )
            .one_or_none()
        )
        if existing is not None:
            existing_plan = _load_plan(existing)
            existing_digest = _stored_plan_digest(existing.plan_json) if canonical else (
                existing_plan.digest if isinstance(existing_plan, TaskPlan) else _stored_plan_digest(existing.plan_json)
            )
            if existing_digest == digest and (
                plan.revision == expected_revision + 1
            ):
                return _project(db, task)
            raise TaskStateError("plan_conflict", "that plan revision is immutable")
        if expected_revision != task.current_revision:
            raise TaskStateError("stale_revision", "the task revision has advanced")
        if plan.revision != task.current_revision + 1:
            raise TaskStateError(
                "stale_revision", "a new plan revision must follow the current one"
            )
        progress = _project(db, task)
        verified = set(progress.verified_steps)
        skipped = set(progress.skipped_steps)
        previously_archived = set(progress.archived_step_ids)
        if archived_step_ids - ((verified - skipped) | previously_archived):
            raise TaskStateError(
                "recovery_history_conflict",
                "only verified steps may be archived into TaskPlanV3 milestones",
            )
        # Only the CURRENT plan revision's committed call bindings are live
        # recovery state: a binding tagged to a revision the task has already
        # left was adjudicated when that revision was superseded, so it is
        # history, not a row the new plan's rows still depend on. Skipped steps
        # carry no verdict of their own, so they always stay referenced.
        live_bindings = {
            binding.step_id
            for binding in progress.call_bindings
            if binding.plan_revision == task.current_revision
        }
        referenced = live_bindings | skipped
        # A step stays refused while its recovery is unresolved: dispatched
        # without a verdict yet, skipped, or otherwise still owed. A step the
        # current revision already verified may be superseded by a re-plan -
        # reasoning and planning are invocable at any point in the
        # conversation, and its committed artifacts stay in the conversation's
        # artifact store; a new step that names a dropped step's output is
        # refused by the plan contract instead of silently re-pointing at it.
        new_step_ids = {step.id for step in plan.steps}
        settled_failed_steps: set[str] = set()
        if isinstance(plan, TaskPlanV3):
            failed_limit = 1 + TaskLimits().max_repairs_per_step
            attempts_by_step: dict[str, dict[int, object]] = {}
            for attempt_row in progress.attempts:
                attempts_by_step.setdefault(attempt_row.step_id, {})[attempt_row.attempt] = (
                    attempt_row
                )
            for bound_step_id in live_bindings - verified:
                if bound_step_id in skipped:
                    continue
                step_bindings = [
                    binding
                    for binding in progress.call_bindings
                    if binding.plan_revision == task.current_revision
                    and binding.step_id == bound_step_id
                ]
                step_attempts = attempts_by_step.get(bound_step_id, {})
                if (
                    step_bindings
                    and all(
                        b.attempt in step_attempts
                        and step_attempts[b.attempt].status == "failed"
                        for b in step_bindings
                    )
                    and not any(
                        a.status in ("running", "uncertain")
                        for a in step_attempts.values()
                    )
                    and sum(1 for a in step_attempts.values() if a.status == "failed")
                    < failed_limit
                ):
                    settled_failed_steps.add(bound_step_id)
        unresolved = ((live_bindings - verified) - settled_failed_steps) | skipped
        dropped = referenced - (new_step_ids | archived_step_ids)
        if (not new_turn_plan and (dropped & unresolved)) or (
            progress.pending_decision is not None and (referenced - new_step_ids)
        ):
            # Dropping rows while a wait is owed would orphan the resume, so an
            # open decision keeps the whole drop refused. Mid-turn revisions
            # also cannot drop unresolved/skipped steps unless explicitly
            # archived into TaskPlanV3 milestones; only a fresh user turn
            # (new_turn_plan=True, no pending decision) starts a clean step set.
            raise TaskStateError(
                "recovery_history_conflict",
                "a new plan cannot drop steps with unresolved recovery history",
            )
        if new_turn_plan and dropped:
            retained_skipped = [
                step_id
                for step_id in _json(task.skipped_steps_json, [])
                if step_id in new_step_ids
            ]
            task.skipped_steps_json = json.dumps(retained_skipped, sort_keys=True)
        existing_context = _json(task.context_json, {})
        if isinstance(existing_context, dict) and "working_memory" in existing_context:
            task.context_json = json.dumps(
                existing_context,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )
        _invalidate_revision_verdicts(db, task, plan)

    db.add(
        TaskPlanRecord(
            task_id=task.id,
            run_id=claim.run_id,
            revision=plan.revision,
            digest=digest,
            status="validated",
            plan_json=(stored.decode("utf-8") if canonical else plan.model_dump_json()),
        )
    )
    task.current_revision = plan.revision
    task.digest = digest
    task.status = "planned"
    task.fence = claim.fence
    task.updated_at = _now()
    db.flush()
    if state.run.graph_version == 6:
        from .v6_state import create_initial_repair_cycle

        create_initial_repair_cycle(db, task=task)
        # A continuation leg restates the agent mode its own admission pinned
        # (``ExecutionConfigV6.task_context.mode``): the leg that extends an
        # existing task runs on the mode it named, so the row must stop
        # carrying the approval authority of the leg that gated. The root plan
        # save (``plan_revision == 0``) keeps the row's own default authority.
        if context is not None and context.plan_revision >= 1:
            admitted_mode = getattr(
                context.pinned_configuration.task_context, "mode", None
            )
            if admitted_mode:
                task.mode = admitted_mode

    append_event(
        db,
        conversation_id=task.conversation_id,
        run_id=claim.run_id,
        event_type="task.plan_proposed",
        payload={
            "schema_version": 1,
            "run_id": str(claim.run_id),
            "revision": plan.revision,
            "mode": task.mode,
            "review_digest": digest,
            "steps": [
                {
                    "id": step.id,
                    "intent": (step.title if canonical else step.intent),
                    "depends_on": list(step.dependencies if canonical else step.depends_on),
                }
                for step in plan.steps
            ],
        },
    )
    db.flush()
    return _commit_projection(db, task)


def _invalidate_revision_verdicts(db, task: TaskRecord, plan) -> None:
    """Drop verdicts a new revision invalidates, keeping unaffected ones.

    A step's durable verdict stays current only when its own definition is
    byte-identical to the prior revision, every one of its ancestors is too,
    and the plan-level goal/summary/constraints did not move. A changed step
    invalidates itself and its descendants; verified outputs a still-current
    producer owns are retained.
    """
    prior = _current_plan(db, task)
    if prior is None:
        return
    prior_plan = _load_plan(prior)
    if (
        not isinstance(plan, (TaskPlanV2, TaskPlanV3))
        or not isinstance(prior_plan, (TaskPlanV2, TaskPlanV3))
    ):
        return
    from .routing import partition_revision_steps

    verified = [s for s in _json(task.verified_steps_json, []) if isinstance(s, str)]
    kept_tuple, _invalidated = partition_revision_steps(
        prior_plan, plan, verified_step_ids=verified
    )
    kept = list(kept_tuple)
    task.verified_steps_json = json.dumps(kept)

    # A verified output stays while its owning step stays current or archived.
    archived_ids = (
        {
            archived_id
            for milestone in plan.milestones
            for archived_id in milestone.archived_step_ids
        }
        if isinstance(plan, TaskPlanV3)
        else set()
    )
    kept_set = set(kept) | archived_ids
    outputs = _json(task.verified_outputs_json, [])
    if isinstance(outputs, list):
        survivors = []
        for entry in outputs:
            owner = entry.get("owner_step_id") if isinstance(entry, dict) else None
            if owner is None and isinstance(entry, dict) and entry.get("id"):
                owner = _producing_step(db, task, entry["id"])
            if owner is None or owner in kept_set:
                survivors.append(entry)
        task.verified_outputs_json = json.dumps(survivors)


def _producing_step(db, task: TaskRecord, artifact_id) -> str | None:
    """The step whose committed attempt published this verified output."""
    if isinstance(artifact_id, str):
        artifact_id = uuid.UUID(artifact_id)
    row = db.get(Artifact, artifact_id)
    if row is None:
        return None
    operation = db.get(ToolOperation, row.originating_operation_id) if row.originating_operation_id else None
    if operation is None:
        return None
    attempt = (
        db.query(TaskStepAttempt)
        .filter_by(task_id=task.id, operation_id=operation.id)
        .one_or_none()
    )
    return attempt.step_id if attempt is not None else None


def save_plan(
    db,
    claim: Claim,
    plan: TaskPlan | TaskPlanV2 | TaskPlanV3,
    *,
    expected_revision: int,
    context: TaskExecutionContext | None = None,
    new_turn_plan: bool = False,
) -> TaskProgressProjection:
    """Persist a plan, owning an isolated transaction for v6 authority."""
    return _run_mutation(
        db,
        context,
        lambda tx: _save_plan(
            tx,
            claim,
            plan,
            expected_revision=expected_revision,
            context=context,
            new_turn_plan=new_turn_plan,
        ),
    )


def _validate_operation(
    db, state: _ClaimState, claim: Claim, operation_id: uuid.UUID
) -> tuple[ToolOperation, str, tuple[str, ...]]:
    operation = (
        db.query(ToolOperation)
        .filter(ToolOperation.id == operation_id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if operation is None:
        raise TaskStateError(
            "operation_not_found", "the committed operation does not exist"
        )
    run = state.run
    if (
        operation.run_id != run.id
        or operation.project_id != run.project_id
        or operation.conversation_id != run.conversation_id
        or operation.principal_id != claim.user_id
    ):
        raise TaskStateError(
            "operation_scope", "the operation belongs to a different scope"
        )
    outcome = _OPERATION_OUTCOMES.get(operation.status)
    if outcome is None:
        raise TaskStateError(
            "operation_not_committed",
            "only a committed operation can record an attempt outcome",
        )
    # Only a succeeded operation has a result to digest. The gateway commits a
    # refused or cancelled one with no result at all, and reading that outcome -
    # not losing it - is what lets the switcher diagnose and repair the step.
    if outcome == "succeeded" and not operation.result_digest:
        raise TaskStateError(
            "operation_incomplete", "a succeeded operation has no result digest"
        )

    artifact_ids = _json(operation.output_artifact_ids, [])
    if not isinstance(artifact_ids, list):
        raise TaskStateError("state_corrupt", "operation artifact ids are not a list")
    parsed_ids = []
    for item in artifact_ids:
        try:
            parsed_ids.append(uuid.UUID(str(item)))
        except (TypeError, ValueError) as exc:
            raise TaskStateError(
                "state_corrupt", "operation artifact id is invalid"
            ) from exc
    artifacts = (
        db.query(Artifact).filter(Artifact.id.in_(parsed_ids)).all()
        if parsed_ids
        else []
    )
    if len(artifacts) != len(set(parsed_ids)):
        raise TaskStateError(
            "artifact_scope", "an operation artifact is missing or duplicated"
        )
    evidence: list[str] = [f"operation:{operation.request_digest}"]
    for artifact in artifacts:
        if (
            artifact.project_id != run.project_id
            or artifact.conversation_id != run.conversation_id
            or artifact.originating_run_id != run.id
            or artifact.originating_operation_id != operation.id
        ):
            raise TaskStateError(
                "artifact_scope", "an artifact belongs to a different scope"
            )
        if artifact.status != "ready":
            raise TaskStateError(
                "artifact_not_ready", "an operation artifact is not committed"
            )
        reference = f"artifact:{artifact.sha256}"
        if reference not in evidence:
            evidence.append(reference)
    return operation, outcome, tuple(evidence)


def _record_attempt_result(
    db,
    claim: Claim,
    *,
    step_id: str,
    attempt: int,
    operation_id: uuid.UUID,
    context: TaskExecutionContext | None = None,
    transaction_effect: Callable[[Session], None] | None = None,
) -> TaskProgressProjection:
    """Track one committed operation as a step attempt, idempotently."""
    if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
        raise TaskStateError("invalid_attempt", "attempt ordinals must be positive")
    state = _claim_state(db, claim, context)
    task = state.task
    if task is None:
        raise TaskStateError("task_missing", "no plan has been saved for this run")
    cycle = None
    if state.run.graph_version == 6:
        cycle = _validated_attempt_cycle(db, task, context, attempt)
    elif attempt > 3:
        raise TaskStateError(
            "invalid_attempt", "v5 attempt ordinals are bounded from 1 to 3"
        )

    plan_row = _current_plan(db, task)
    if plan_row is None:
        raise TaskStateError("plan_missing", "the current plan is missing")
    plan = _load_plan(plan_row)
    if step_id not in {step.id for step in plan.steps}:
        raise TaskStateError(
            "step_unknown", "the step does not belong to the current plan"
        )

    operation, outcome, evidence = _validate_operation(db, state, claim, operation_id)
    if transaction_effect is not None:
        transaction_effect(db)

    existing_operation = (
        db.query(TaskStepAttempt)
        .filter(
            TaskStepAttempt.task_id == task.id,
            TaskStepAttempt.operation_id == operation.id,
        )
        .one_or_none()
    )
    if existing_operation is not None:
        if (
            existing_operation.step_id != step_id
            or existing_operation.ordinal != attempt
        ):
            raise TaskStateError(
                "attempt_conflict",
                "that operation is already recorded for another attempt",
            )
        # A replay still owns its side effect: a publication chain that already
        # committed the attempt row (the repair loop's published-failure leg)
        # leaves its transcript append pending here, and the owned v6 session
        # is closed WITHOUT an implicit commit, so the replay must commit it -
        # append_transcript's own replay equivalence keeps the append idempotent.
        return _commit_projection(db, task)

    existing_ordinal = (
        db.query(TaskStepAttempt)
        .filter(
            TaskStepAttempt.task_id == task.id,
            TaskStepAttempt.step_id == step_id,
            TaskStepAttempt.ordinal == attempt,
        )
        .one_or_none()
    )
    if existing_ordinal is not None:
        raise TaskStateError(
            "attempt_conflict", "that step attempt ordinal is already recorded"
        )

    try:
        with db.begin_nested():
            db.add(
                TaskStepAttempt(
                    task_id=task.id,
                    run_id=claim.run_id,
                    plan_revision=task.current_revision,
                    step_id=step_id,
                    ordinal=attempt,
                    graph_version=state.run.graph_version or 5,
                    cycle_id=None if cycle is None else cycle.id,
                    cycle_ordinal=None if cycle is None else cycle.ordinal,
                    status=outcome,
                    operation_id=operation.id,
                    input_digest=operation.arguments_digest,
                    result_digest=operation.result_digest,
                    evidence_json=json.dumps(list(evidence)),
                    finished_at=(
                        _now() if outcome in _TERMINAL_ATTEMPT_STATUSES else None
                    ),
                )
            )
            db.flush()
    except IntegrityError as exc:
        replay = (
            db.query(TaskStepAttempt)
            .filter(
                TaskStepAttempt.task_id == task.id,
                TaskStepAttempt.operation_id == operation.id,
            )
            .one_or_none()
        )
        if (
            replay is not None
            and replay.step_id == step_id
            and replay.ordinal == attempt
        ):
            return _project(db, task)
        raise TaskStateError(
            "attempt_conflict", "that attempt is already recorded"
        ) from exc

    counters = _counters(task)
    task.counters_json = counters.model_copy(
        update={"tool_calls": counters.tool_calls + 1}
    ).model_dump_json()
    accepted = list(_json(task.accepted_evidence_json, []))
    for reference in evidence:
        if reference not in accepted:
            accepted.append(reference)
    task.accepted_evidence_json = json.dumps(accepted)
    task.status = "running"
    task.fence = claim.fence
    task.updated_at = _now()
    db.flush()

    append_event(
        db,
        conversation_id=task.conversation_id,
        run_id=claim.run_id,
        event_type="task.attempt_recorded",
        payload={
            "run_id": str(claim.run_id),
            "revision": task.current_revision,
            "step_id": step_id,
            "attempt": attempt,
            "status": outcome,
            "operation_id": str(operation.id),
            "evidence_refs": list(evidence),
        },
    )
    db.flush()
    append_event(
        db,
        conversation_id=task.conversation_id,
        run_id=claim.run_id,
        event_type="task.progress",
        payload=_progress_payload(db, task, claim.run_id),
    )
    db.flush()
    return _commit_projection(db, task)


def record_attempt_result(
    db,
    claim: Claim,
    *,
    step_id: str,
    attempt: int,
    operation_id: uuid.UUID,
    context: TaskExecutionContext | None = None,
    transaction_effect: Callable[[Session], None] | None = None,
) -> TaskProgressProjection:
    """Record attempt authority and an optional same-transaction side effect."""
    return _run_mutation(
        db,
        context,
        lambda tx: _record_attempt_result(
            tx,
            claim,
            step_id=step_id,
            attempt=attempt,
            operation_id=operation_id,
            context=context,
            transaction_effect=transaction_effect,
        ),
    )


def _record_task_call(
    db,
    claim: Claim,
    *,
    binding: TaskCallBinding,
    context: TaskExecutionContext | None = None,
) -> TaskProgressProjection:
    """Commit the logical call a step is about to make, before it dispatches.

    The binding is what lets a later reader say "this step may have run": a
    worker that dies between here and the gateway leaves the call recorded,
    and the missing result is uncertainty, never absence of work. The
    identity is checked against the current plan and the step's committed
    attempts, so a stale checkpoint cannot approve a new plan or re-number
    an attempt.
    """
    if not isinstance(binding, TaskCallBinding):
        raise TaskStateError("invalid_binding", "a strict call binding is required")
    state = _claim_state(db, claim, context)
    task = state.task
    if task is None:
        raise TaskStateError("task_missing", "no plan has been saved for this run")
    plan_row = _current_plan(db, task)
    if plan_row is None:
        raise TaskStateError("plan_missing", "the current plan is missing")
    plan = _load_plan(plan_row)
    if binding.plan_revision != task.current_revision:
        raise TaskStateError(
            "stale_revision", "the call binds a plan revision the run is not on"
        )
    if binding.step_id not in {step.id for step in plan.steps}:
        raise TaskStateError(
            "step_unknown", "the call binds a step outside the current plan"
        )
    if state.run.graph_version == 6:
        _validated_attempt_cycle(db, task, context, binding.attempt)

    recorded = _call_bindings(task)
    for existing in recorded:
        if (
            existing.logical_call_id == binding.logical_call_id
            and existing.run_id == binding.run_id
        ):
            if (
                existing.step_id == binding.step_id
                and existing.attempt == binding.attempt
                and existing.plan_revision == binding.plan_revision
            ):
                return _project(db, task)
            raise TaskStateError(
                "call_binding_conflict",
                "that logical call is already bound to another step attempt",
            )
    if (
        context is not None
        and context.graph_version == 6
        and binding.run_id != claim.run_id
    ):
        raise TaskStateError(
            "call_binding_scope", "the call binding does not name the current run"
        )

    attempts = (
        db.query(TaskStepAttempt)
        .filter_by(task_id=task.id, step_id=binding.step_id)
        .count()
    )
    if binding.attempt != attempts + 1:
        raise TaskStateError(
            "attempt_order",
            "the call would skip or repeat a step attempt ordinal",
        )

    task.call_bindings_json = json.dumps(
        [
            *(item.model_dump(mode="json") for item in recorded),
            binding.model_dump(mode="json"),
        ],
        sort_keys=True,
    )
    task.fence = claim.fence
    task.updated_at = _now()
    db.flush()
    return _commit_projection(db, task)


def record_task_call(
    db,
    claim: Claim,
    *,
    binding: TaskCallBinding,
    context: TaskExecutionContext | None = None,
) -> TaskProgressProjection:
    """Record a call binding in an isolated v6 authority transaction."""
    return _run_mutation(
        db,
        context,
        lambda tx: _record_task_call(
            tx,
            claim,
            binding=binding,
            context=context,
        ),
    )


def _verification_byte_snapshot(
    db, *, claim: Claim, step_id: str, context: TaskExecutionContext | None
) -> dict:
    """Read stored bytes before authority row locks; return identities to recheck."""
    from .verification import _result_only_evidence, _stored_bytes

    task = (
        _task_from_context(db, context)
        if context is not None and context.graph_version == 6
        else db.query(TaskRecord).filter_by(run_id=claim.run_id).one_or_none()
    )
    if task is None:
        raise TaskStateError("task_missing", "no plan has been saved for this run")
    if step_id in _json(task.skipped_steps_json, []):
        raise TaskStateError(
            "skip_not_verifiable",
            "a skipped step is recorded as skipped and never as verified",
        )
    plan_row = _current_plan(db, task)
    if plan_row is None:
        raise TaskStateError("plan_missing", "the current plan is missing")
    plan = _load_plan(plan_row)
    step = next((item for item in plan.steps if item.id == step_id), None)
    if step is None:
        raise TaskStateError("step_unknown", "the step is not in the current plan")
    latest = (
        db.query(TaskStepAttempt)
        .filter_by(task_id=task.id, step_id=step_id)
        .order_by(TaskStepAttempt.ordinal.desc())
        .first()
    )
    if latest is None:
        raise TaskStateError(
            "verification_conflict", "a passing verdict requires a committed attempt"
        )
    operation = db.query(ToolOperation).filter_by(id=latest.operation_id).one_or_none()
    if operation is None or operation.status != "succeeded":
        raise TaskStateError(
            "verification_conflict", "a passing verdict requires a committed operation"
        )
    raw = _json(operation.output_artifact_ids, [])
    if not isinstance(raw, list):
        raise TaskStateError("state_corrupt", "operation artifact ids are not a list")
    artifact_ids: list[uuid.UUID] = []
    for value in raw:
        try:
            artifact_ids.append(uuid.UUID(str(value)))
        except (TypeError, ValueError) as invalid:
            raise TaskStateError(
                "state_corrupt", "operation artifact id is invalid"
            ) from invalid
    rows = (
        db.query(Artifact).filter(Artifact.id.in_(artifact_ids)).all()
        if artifact_ids
        else []
    )
    if len(rows) != len(set(artifact_ids)):
        raise TaskStateError("artifact_scope", "a published artifact is missing")
    identities = {}
    for row in rows:
        if (
            row.status != "ready"
            or row.project_id != operation.project_id
            or row.conversation_id != operation.conversation_id
            or row.originating_run_id != operation.run_id
            or row.originating_operation_id != operation.id
        ):
            raise TaskStateError(
                "artifact_scope", "a published artifact is out of scope"
            )
        if not step.is_result_only and _stored_bytes(row) is None:
            raise TaskStateError(
                "verification_conflict",
                "a passing verdict requires stored bytes that prove the artifact identity",
            )
        identities[row.id] = (
            row.sha256,
            row.size_bytes,
            row.media_type,
            row.status,
            row.originating_run_id,
            row.originating_operation_id,
        )
    result_only_ok = True
    result_artifact_identity = None
    if step.is_result_only:
        result_only_ok, _reason = _result_only_evidence(operation, db)
        if not result_only_ok:
            raise TaskStateError(
                "verification_conflict",
                "a passing result-only verdict requires committed evidence that "
                "still matches the stored artifact",
            )
        try:
            committed_result = json.loads(operation.result_json or "{}")
            raw_result_artifact_id = committed_result.get("artifact_id")
        except (TypeError, ValueError):
            raw_result_artifact_id = None
        if raw_result_artifact_id is not None:
            try:
                result_artifact_id = uuid.UUID(str(raw_result_artifact_id))
            except (TypeError, ValueError) as invalid:
                raise TaskStateError(
                    "verification_conflict",
                    "the result references an invalid artifact",
                ) from invalid
            result_artifact = (
                db.query(Artifact)
                .filter(
                    Artifact.id == result_artifact_id,
                    Artifact.project_id == operation.project_id,
                    Artifact.conversation_id == operation.conversation_id,
                )
                .one_or_none()
            )
            if result_artifact is None or result_artifact.status != "ready":
                raise TaskStateError(
                    "verification_conflict",
                    "the result references a missing or unready artifact",
                )
            result_artifact_identity = (
                result_artifact.id,
                result_artifact.project_id,
                result_artifact.conversation_id,
                result_artifact.sha256,
                result_artifact.size_bytes,
                result_artifact.media_type,
                result_artifact.status,
                result_artifact.originating_run_id,
                result_artifact.originating_operation_id,
            )
    return {
        "operation_id": operation.id,
        "request_digest": operation.request_digest,
        "result_digest": operation.result_digest,
        "result_json": operation.result_json,
        "artifacts": identities,
        "result_artifact": result_artifact_identity,
        "result_only_ok": result_only_ok,
    }


def _record_verification(
    db,
    claim: Claim,
    *,
    step_id: str,
    report: VerificationReport,
    context: TaskExecutionContext | None = None,
) -> TaskProgressProjection:
    """Commit one step's verdict, recording only evidence the records hold.

    The report is a verdict over durable records, so recording cannot add
    evidence: a passing verdict only names the step and the ready artifacts its
    own committed operation published, and a failing verdict keeps the step
    unverified while recording the disposition the records support. A skipped
    step is refused outright, because a user's skip is never a verified success.
    """
    if not isinstance(report, VerificationReport):
        raise TaskStateError(
            "invalid_report", "a strict verification report is required"
        )
    byte_snapshot = (
        _verification_byte_snapshot(db, claim=claim, step_id=step_id, context=context)
        if report.passed
        else None
    )
    state = _claim_state(db, claim, context)
    task = state.task
    if task is None:
        raise TaskStateError("task_missing", "no plan has been saved for this run")
    plan_row = _current_plan(db, task)
    if plan_row is None:
        raise TaskStateError("plan_missing", "the current plan is missing")
    plan = _load_plan(plan_row)
    step = next((item for item in plan.steps if item.id == step_id), None)
    if step is None or report.step_id != step_id:
        raise TaskStateError(
            "step_unknown",
            "the report does not name a step of the current plan",
        )
    skipped = [item for item in _json(task.skipped_steps_json, [])]
    if step_id in skipped:
        raise TaskStateError(
            "skip_not_verifiable",
            "a skipped step is recorded as skipped and never as verified",
        )

    attempts = (
        db.query(TaskStepAttempt)
        .filter_by(task_id=task.id, step_id=step_id)
        .order_by(TaskStepAttempt.ordinal)
        .all()
    )
    latest = attempts[-1] if attempts else None
    counters = _counters(task)

    if not report.passed:
        disposition = "none"
        if latest is not None and latest.status == "failed":
            disposition = "known_failure"
        elif latest is not None and latest.status == "uncertain":
            disposition = "uncertain"
        repairs = dict(counters.repairs_by_step)
        if latest is not None:
            repairs[step_id] = max(0, len(attempts) - 1)
        task.counters_json = counters.model_copy(
            update={"repairs_by_step": repairs}
        ).model_dump_json()
        task.last_disposition = disposition
        task.fence = claim.fence
        task.updated_at = _now()
        db.flush()
        append_event(
            db,
            conversation_id=task.conversation_id,
            run_id=claim.run_id,
            event_type="task.verification_recorded",
            payload={
                "run_id": str(claim.run_id),
                "revision": task.current_revision,
                "step_id": step_id,
                "passed": False,
                "missing": list(report.missing),
                "disposition": disposition,
            },
        )
        db.flush()
        append_event(
            db,
            conversation_id=task.conversation_id,
            run_id=claim.run_id,
            event_type="task.disposition",
            payload={
                "schema_version": 1,
                "run_id": str(claim.run_id),
                "revision": task.current_revision,
                "step_id": step_id,
                "disposition": disposition,
            },
        )
        db.flush()
        append_event(
            db,
            conversation_id=task.conversation_id,
            run_id=claim.run_id,
            event_type="task.progress",
            payload=_progress_payload(db, task, claim.run_id),
        )
        db.flush()
        return _commit_projection(db, task)

    latest = attempts[-1] if attempts else None
    if latest is None or latest.status != "succeeded":
        raise TaskStateError(
            "verification_conflict",
            "a passing verdict requires a committed successful attempt",
        )
    operation = (
        db.query(ToolOperation)
        .filter_by(id=latest.operation_id)
        .populate_existing()
        .one_or_none()
    )
    if (
        operation is None
        or operation.status != "succeeded"
        or byte_snapshot is None
        or operation.id != byte_snapshot["operation_id"]
        or operation.request_digest != byte_snapshot["request_digest"]
        or operation.result_digest != byte_snapshot["result_digest"]
        or operation.result_json != byte_snapshot["result_json"]
    ):
        raise TaskStateError(
            "verification_conflict", "verification evidence changed before commit"
        )
    published = _json(operation.output_artifact_ids, [])
    if not isinstance(published, list):
        raise TaskStateError("state_corrupt", "operation artifact ids are not a list")
    rows = []
    for item in published:
        try:
            identity = uuid.UUID(str(item))
        except (TypeError, ValueError):
            raise TaskStateError(
                "state_corrupt", "operation artifact id is invalid"
            ) from None
        row = (
            db.query(Artifact).filter_by(id=identity).populate_existing().one_or_none()
        )
        if (
            row is None
            or row.status != "ready"
            or row.project_id != operation.project_id
            or row.conversation_id != operation.conversation_id
            or row.originating_run_id != operation.run_id
            or row.originating_operation_id != operation.id
        ):
            raise TaskStateError(
                "artifact_scope",
                "a published artifact is missing, unready or belongs to another scope",
            )
        if byte_snapshot["artifacts"].get(row.id) != (
            row.sha256,
            row.size_bytes,
            row.media_type,
            row.status,
            row.originating_run_id,
            row.originating_operation_id,
        ):
            raise TaskStateError(
                "verification_conflict", "artifact identity changed before commit"
            )
        rows.append(row)
    if step.is_result_only:
        if not byte_snapshot["result_only_ok"]:
            raise TaskStateError(
                "verification_conflict",
                "a passing result-only verdict requires committed evidence that "
                "still matches the stored artifact",
            )
        result_artifact_identity = byte_snapshot["result_artifact"]
        if result_artifact_identity is not None:
            referenced = (
                db.query(Artifact)
                .filter(Artifact.id == result_artifact_identity[0])
                .with_for_update()
                .populate_existing()
                .one_or_none()
            )
            current_identity = (
                None
                if referenced is None
                else (
                    referenced.id,
                    referenced.project_id,
                    referenced.conversation_id,
                    referenced.sha256,
                    referenced.size_bytes,
                    referenced.media_type,
                    referenced.status,
                    referenced.originating_run_id,
                    referenced.originating_operation_id,
                )
            )
            if current_identity != result_artifact_identity:
                raise TaskStateError(
                    "verification_conflict",
                    "the referenced artifact changed after its bytes were verified",
                )
    else:
        if not rows:
            raise TaskStateError(
                "verification_conflict",
                "a passing verdict requires published evidence to record",
            )

    recorded = {ref.id for ref in _verified_outputs(task)}
    additions = [
        ArtifactRef(
            id=row.id,
            sha256=row.sha256,
            size_bytes=row.size_bytes,
            media_type=row.media_type,
        )
        for row in rows
        if row.id not in recorded
    ]
    steps = [item for item in _verified_steps(task)]
    if step_id not in steps:
        steps.append(step_id)
    outputs = [ref.model_dump(mode="json") for ref in _verified_outputs(task)]
    outputs.extend(ref.model_dump(mode="json") for ref in additions)
    task.verified_steps_json = json.dumps(steps)
    task.verified_outputs_json = json.dumps(outputs)

    plan_steps = [item.id for item in plan.steps]
    covered = all(item in steps for item in plan_steps)
    task.status = "completed" if covered else "verification_pending"
    task.last_disposition = "none"
    task.fence = claim.fence
    task.updated_at = _now()
    db.flush()
    append_event(
        db,
        conversation_id=task.conversation_id,
        run_id=claim.run_id,
        event_type="task.verification_recorded",
        payload={
            "run_id": str(claim.run_id),
            "revision": task.current_revision,
            "step_id": step_id,
            "passed": True,
            "artifact_ids": [str(row.id) for row in rows],
            "task_status": task.status,
        },
    )
    db.flush()
    append_event(
        db,
        conversation_id=task.conversation_id,
        run_id=claim.run_id,
        event_type="task.disposition",
        payload={
            "schema_version": 1,
            "run_id": str(claim.run_id),
            "revision": task.current_revision,
            "step_id": step_id,
            "disposition": task.last_disposition,
        },
    )
    db.flush()
    append_event(
        db,
        conversation_id=task.conversation_id,
        run_id=claim.run_id,
        event_type="task.progress",
        payload=_progress_payload(db, task, claim.run_id),
    )
    db.flush()
    return _commit_projection(db, task)


def record_verification(
    db,
    claim: Claim,
    *,
    step_id: str,
    report: VerificationReport,
    context: TaskExecutionContext | None = None,
) -> TaskProgressProjection:
    """Record a verdict in an isolated v6 authority transaction."""
    return _run_mutation(
        db,
        context,
        lambda tx: _record_verification(
            tx,
            claim,
            step_id=step_id,
            report=report,
            context=context,
        ),
    )
