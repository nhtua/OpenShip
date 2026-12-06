"""Durable lookup and binding helpers for conversation-continuous v6 tasks."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.orm import Session

from ...config import settings
from ..queue import Claim
from .models import TaskPlanRecord, TaskRecord, TaskRepairCycle, TaskRunBinding
from .v6_contracts import TaskPlanV3, VerificationReportV2, parse_canonical_plan


class TaskCycleError(ValueError):
    """An attempt does not fit within its pinned repair cycle."""

    def __init__(self, code: str, message: str | None = None):
        self.code = code
        super().__init__(message or code)


def create_initial_repair_cycle(
    db: Session, *, task: TaskRecord
) -> TaskRepairCycle:
    """Create the initial cycle from the operator's configured allowance."""
    if task.graph_version != 6:
        raise TaskCycleError("cycle_version", "repair cycles are only for v6 tasks")
    existing = (
        db.query(TaskRepairCycle)
        .filter(TaskRepairCycle.task_id == task.id)
        .one_or_none()
    )
    if existing is not None:
        return existing
    cycle = TaskRepairCycle(
        task_id=task.id,
        ordinal=1,
        total_attempts=settings.planning_v2_total_attempts_per_cycle,
        grant_id=None,
        status="active",
    )
    db.add(cycle)
    db.flush()
    return cycle


def task_for_run(db: Session, run_id: UUID) -> TaskRecord | None:
    """Resolve a v6 continuation binding or a legacy task's origin run."""
    binding = (
        db.query(TaskRunBinding)
        .filter(TaskRunBinding.run_id == run_id)
        .one_or_none()
    )
    if binding is not None:
        return db.get(TaskRecord, binding.task_id)
    return db.query(TaskRecord).filter(TaskRecord.run_id == run_id).one_or_none()


def _decoded_ids(value: str | None) -> tuple[str, ...]:
    try:
        decoded = json.loads(value or "[]")
    except (TypeError, ValueError):
        return ()
    return tuple(str(item) for item in decoded) if isinstance(decoded, list) else ()


def record_v6_step_verification(
    db: Session,
    *,
    claim: Claim,
    task_id: UUID,
    verified_step_ids: tuple[str, ...],
    report: VerificationReportV2 | None = None,
) -> None:
    """Land the durable v6 verification state for one step verdict.

    The verify edge owns the gate: this writer is only reached after the
    step's ``VerificationReportV2`` passed and the completion gate said the
    task may advance. It reuses the existing rows - no new storage - and
    commits only what the passing verdicts support: the step is recorded
    verified, its published outputs gain a durable verified-output entry
    owned by the step (so a later revision can keep citing them while the
    step stays current), and the verdict itself lands as a durable
    ``task.verification_recorded`` event naming the report's identity -
    task, step, plan revision, verdict and evidence - so a later reader
    reads the RECORD the product created, not a re-derivation. The task
    reaches ``completed`` only once EVERY plan step is verified, never
    before.
    """
    task = db.get(TaskRecord, task_id)
    if task is None or task.graph_version != 6:
        raise ValueError("only a v6 task carries durable step verification")
    if not verified_step_ids or not claim:
        raise ValueError("verification needs the claim and at least one step")
    plan_row = (
        db.query(TaskPlanRecord)
        .filter_by(task_id=task_id, revision=task.current_revision)
        .one_or_none()
    )
    if plan_row is None or plan_row.status != "validated":
        raise ValueError("the task has no current validated plan to complete against")
    plan = parse_canonical_plan(plan_row.plan_json)
    if (
        plan.revision != plan_row.revision
        or plan_row.digest
        != hashlib.sha256(plan_row.plan_json.encode("utf-8")).hexdigest()
        or task.digest != plan_row.digest
    ):
        raise ValueError("the current plan identity does not match the task's")
    verified = dict.fromkeys(
        (*_decoded_ids(task.verified_steps_json), *verified_step_ids)
    )
    allowed_step_ids = {step.id for step in plan.steps}
    if isinstance(plan, TaskPlanV3):
        allowed_step_ids |= {
            archived_id
            for milestone in plan.milestones
            for archived_id in milestone.archived_step_ids
        }
    unknown = set(verified) - allowed_step_ids
    if unknown:
        raise ValueError("verified steps must belong to the current plan")
    task.verified_steps_json = json.dumps(list(verified))
    if report is not None:
        _record_verified_outputs(db, task, report)
        from ...events.service import append_event

        append_event(
            db,
            conversation_id=task.conversation_id,
            run_id=claim.run_id,
            event_type="task.verification_recorded",
            payload={
                "task_id": str(task_id),
                "run_id": str(claim.run_id),
                "step_id": report.step_id,
                "plan_revision": report.plan_revision,
                "status": report.status,
                "criterion_ids": [outcome.criterion_id for outcome in report.outcomes],
                "evidence_refs": [str(item) for item in report.evidence_refs],
                "task_status": task.status,
            },
        )
    if {step.id for step in plan.steps} <= set(verified):
        task.status = "completed"
    task.updated_at = datetime.now(UTC)
    db.commit()


def _record_verified_outputs(db: Session, task: TaskRecord, report) -> None:
    """Give the step's published outputs a durable verified-output entry.

    The entry names the OWNING step so the revision writer can keep the
    output current exactly while that step (and its ancestors) stay current
    - the same rule ``_invalidate_revision_verdicts`` applies.
    """
    from ...artifacts.models import Artifact
    from ...execution.models import ToolOperation
    from ..tasks.models import TaskStepAttempt

    attempt = (
        db.query(TaskStepAttempt)
        .filter_by(task_id=task.id, step_id=report.step_id)
        .order_by(TaskStepAttempt.ordinal.desc())
        .first()
    )
    if attempt is None or attempt.status != "succeeded":
        return
    operation = db.get(ToolOperation, attempt.operation_id)
    if operation is None:
        return
    checked = {
        str(item)
        for outcome in report.outcomes
        if outcome.status == "passed"
        for item in outcome.evidence_refs
    }
    entries = json.loads(task.verified_outputs_json or "[]")
    if not isinstance(entries, list):
        entries = []
    recorded = {
        str(item["id"])
        for item in entries
        if isinstance(item, dict) and item.get("id")
    }
    for artifact_id in json.loads(operation.output_artifact_ids or "[]"):
        if str(artifact_id) not in checked:
            # An artifact no passing criterion checked is not a verified
            # output: it stays out of the ledger, so no later reader or
            # revision can cite it as verified.
            continue
        row = db.get(Artifact, UUID(str(artifact_id)))
        if row is None or row.status != "ready" or str(row.id) in recorded:
            continue
        entries.append(
            {
                "id": str(row.id),
                "sha256": row.sha256,
                "size_bytes": row.size_bytes,
                "media_type": row.media_type,
            }
        )
        recorded.add(str(row.id))
    task.verified_outputs_json = json.dumps(entries)


def bind_task_run(
    db: Session, *, task_id: UUID, run_id: UUID
) -> TaskRunBinding:
    """Bind a successor run to a v6 task; the caller owns transaction commit."""
    task = db.get(TaskRecord, task_id)
    if task is None or task.graph_version != 6:
        raise ValueError("only an existing v6 task can be bound to a run")

    binding = (
        db.query(TaskRunBinding)
        .filter(TaskRunBinding.run_id == run_id)
        .one_or_none()
    )
    if binding is not None:
        if binding.task_id != task_id:
            raise ValueError("run is already bound to a different task")
        return binding

    binding = TaskRunBinding(task_id=task_id, run_id=run_id)
    db.add(binding)
    db.flush()
    return binding


def validate_attempt_cycle(
    *,
    attempt_ordinal: int,
    cycle_ordinal: int,
    total_attempts: int,
    grant_id: UUID | None,
) -> None:
    """Reject attempts outside their pinned cycle and ungranted repair cycles.

    The initial cycle still refuses any grant reference (fabricated grant), and a
    non-initial cycle with no grant named stays refused with the pinned
    ``cycle_grant_unavailable`` prose: that leg is blocker 5's observation and the
    journeys pin keeps it. A non-initial cycle that DOES name a grant is admitted
    by this authority: naming is the durable ledger's job, so the decision
    surface (``apply_task_decision_v2``) matches the id against an unconsumed
    ``TaskGrantRecord`` for the command's task and cycle and marks it consumed.
    """
    if cycle_ordinal < 1 or total_attempts < 1 or attempt_ordinal < 1:
        raise TaskCycleError("attempt and cycle values must be positive")
    if cycle_ordinal == 1 and grant_id is not None:
        raise TaskCycleError(
            "cycle_grant_invalid",
            "the initial cycle cannot carry a fabricated grant reference",
        )
    if cycle_ordinal > 1 and grant_id is None:
        raise TaskCycleError(
            "cycle_grant_unavailable",
            "repair-cycle grant authority is not implemented; non-initial cycles are refused",
        )
    first_ordinal = (cycle_ordinal - 1) * total_attempts + 1
    last_ordinal = cycle_ordinal * total_attempts
    if not first_ordinal <= attempt_ordinal <= last_ordinal:
        raise TaskCycleError(
            "cycle_attempt_limit", "attempt exceeds the cycle's pinned total"
        )
