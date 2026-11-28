"""Durable clarification replies and fenced assessment scheduling."""

import json
import uuid
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from ...chat.models import Conversation, Message
from ...events.service import append_event
from ...messaging.models import MessageTransportState
from ...messaging.outbox import enqueue_run
from ...workspace.models import Project
from ..inbox.models import ConversationInboxEntry
from ..models import Run, RunJob
from ..queue import Claim
from .contracts import ClarificationAssessment, TaskCounters
from .models import TaskDecisionRecord, TaskRecord, TaskRunBinding
from .state import TaskStateError, _current_plan, _default_context
from .v6_contracts import TaskDecisionRequestV2
from .v6_decisions import prepare_continuation_request
from .v6_state import bind_task_run, task_for_run


def clarification_replies(
    db: Session, *, decision_id: uuid.UUID
) -> tuple[ConversationInboxEntry, ...]:
    return tuple(
        db.query(ConversationInboxEntry)
        .filter_by(decision_id=decision_id, disposition="clarification")
        .order_by(ConversationInboxEntry.sequence)
        .all()
    )


def enqueue_clarification_reply(
    db: Session,
    *,
    run_id: uuid.UUID,
    decision_id: uuid.UUID,
    message_id: uuid.UUID,
    now: datetime,
) -> None:
    """Schedule one fenced assessment without resolving the bound request."""
    run = db.query(Run).filter_by(id=run_id).with_for_update().populate_existing().one()
    job = (
        db.query(RunJob)
        .filter_by(run_id=run_id)
        .with_for_update()
        .populate_existing()
        .one()
    )
    task = (
        db.query(TaskRecord)
        .filter_by(run_id=run_id)
        .with_for_update()
        .populate_existing()
        .one()
    )
    decision = (
        db.query(TaskDecisionRecord)
        .filter_by(id=decision_id, run_id=run_id)
        .with_for_update()
        .populate_existing()
        .one()
    )
    entry = (
        db.query(ConversationInboxEntry)
        .filter_by(message_id=message_id, decision_id=decision_id)
        .one()
    )
    deadline = decision.expires_at
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=UTC)
    if (
        decision.kind != "clarification"
        or decision.state != "open"
        or deadline <= now
        or run.ended_at is not None
        or task.fence > run.fence
        or job.fence != run.fence
        or (run.status == "waiting_input" and task.fence != run.fence)
    ):
        raise HTTPException(
            status_code=409,
            detail={
                "error": {
                    "code": "decision_conflict",
                    "message": "Clarification is no longer available",
                }
            },
        )
    assessed = json.loads(decision.request_json).get("assessed_sequence", -1)
    if entry.sequence <= assessed or run.status in ("queued", "running"):
        return
    if (
        run.status != "waiting_input"
        or job.owner_id is not None
        or job.lease_until is not None
    ):
        raise HTTPException(
            status_code=409,
            detail={
                "error": {
                    "code": "decision_conflict",
                    "message": "Clarification is no longer available",
                }
            },
        )
    run.status = "queued"
    job.available_at = now
    job.dispatch_generation += 1
    transport = db.query(MessageTransportState).filter_by(id=1).one()
    enqueue_run(db, run.id, job.dispatch_generation, epoch=transport.transport_epoch)
    db.flush()


def _latest_reply_sequence(db: Session, decision_id: uuid.UUID) -> int:
    latest = (
        db.query(func.max(ConversationInboxEntry.sequence))
        .filter_by(decision_id=decision_id, disposition="clarification")
        .scalar()
    )
    return int(latest) if latest is not None else -1


def _lock_decision_scope(db: Session, *, run_id: uuid.UUID, decision_id: uuid.UUID):
    """Lock conversation → project and the run's durable rows, in that order."""
    run = (
        db.query(Run)
        .filter_by(id=run_id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if run is None:
        return None
    conversation = (
        db.query(Conversation)
        .filter_by(id=run.conversation_id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    project = (
        db.query(Project)
        .filter_by(id=run.project_id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    job = (
        db.query(RunJob)
        .filter_by(run_id=run_id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    task = (
        db.query(TaskRecord)
        .filter_by(run_id=run_id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if task is None:
        # A v6 successor run reaches the task it resumed through the durable
        # binding, so the wait it owns is still in the locked scope.
        binding = db.query(TaskRunBinding).filter_by(run_id=run_id).one_or_none()
        if binding is not None:
            task = (
                db.query(TaskRecord)
                .filter_by(id=binding.task_id)
                .with_for_update()
                .populate_existing()
                .one_or_none()
            )
    decision = (
        db.query(TaskDecisionRecord)
        .filter_by(id=decision_id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if (
        decision is not None
        and decision.run_id != run_id
        # A v6 schema-2 request stays owned by the run that parked the wait;
        # only the run that resumed that task may assess it.
        and decision.resuming_run_id != run_id
    ):
        decision = None
    if not all((conversation, project, job, task, decision)):
        return None
    return conversation, project, run, job, task, decision


def _expired(decision: TaskDecisionRecord, now: datetime) -> bool:
    deadline = decision.expires_at
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=UTC)
    return deadline <= now


def _request_fence(db: Session, decision: TaskDecisionRecord) -> int:
    """The fence of the run that OWNS the request, not the run assessing it.

    A v6 schema-2 request stays owned by the run that parked the wait; the
    claim that judges it belongs to the run that resumed the task, whose fence
    numbering says nothing about the task. The task fence only ever moved with
    the owning run, so a moved task is read against that run - and for a legacy
    request the two runs are the same row, which keeps the old rule exactly.
    """
    row = db.query(Run.fence).filter_by(id=decision.run_id).one_or_none()
    return row[0] if row is not None else -1



def apply_clarification_assessment(
    db: Session,
    claim,
    *,
    decision_id: uuid.UUID,
    included_sequence: int,
    assessment: ClarificationAssessment,
    now: datetime,
) -> bool:
    """Apply one assessment only while the reply high-water and fence still match.

    ``False`` means a newer reply (or a lost lease) beat this assessment: the
    caller reloads and evaluates again, so the reply is never lost and a stale
    verdict never resolves the request.
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("an aware timestamp is required")
    now = now.astimezone(UTC)
    identity = (
        db.query(TaskDecisionRecord.run_id, TaskDecisionRecord.resuming_run_id)
        .filter_by(id=decision_id)
        .one_or_none()
    )
    if identity is None or claim.run_id not in (
        identity.run_id,
        identity.resuming_run_id,
    ):
        # A v6 schema-2 request is owned by the run that parked the wait and
        # assessed by the run that resumed the task; a legacy row names only
        # the one run, so its claim is still the only one that fits.
        return False
    scope = _lock_decision_scope(db, run_id=claim.run_id, decision_id=decision_id)
    if scope is None:
        return False
    conversation, project, run, job, task, decision = scope
    if (
        decision.kind != "clarification"
        or decision.state != "open"
        or _expired(decision, now)
        or run.ended_at is not None
        or run.status != "running"
        or run.fence != claim.fence
        or job.fence != claim.fence
        or job.owner_id != claim.worker_id
        or task.fence > _request_fence(db, decision)
        or conversation.archived_at is not None
        or project.archived_at is not None
        or task.project_id != project.id
    ):
        return False
    if _latest_reply_sequence(db, decision_id) > included_sequence:
        return False

    if assessment.verdict == "insufficient":
        request = json.loads(decision.request_json)
        if not isinstance(request, dict) or assessment.follow_up is None:
            return False
        request["prompt"] = assessment.follow_up
        request["assessed_sequence"] = included_sequence
        decision.request_json = json.dumps(request, sort_keys=True)
        follow_up = Message(
            conversation_id=conversation.id,
            run_id=run.id,
            role="assistant",
            message_kind="clarification_follow_up",
            content=assessment.follow_up,
        )
        db.add(follow_up)
        db.flush()
        task.status = "waiting"
        task.updated_at = now
        run.status = "waiting_input"
        run.fence = claim.fence + 1
        job.fence = task.fence = run.fence
        job.owner_id = job.lease_until = None
        job.available_at = now
        deadline = decision.expires_at
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=UTC)
        append_event(
            db,
            conversation_id=conversation.id,
            run_id=run.id,
            event_type="task.decision_updated",
            payload={
                "schema_version": 1,
                "run_id": str(run.id),
                "revision": decision.plan_revision,
                "request_id": str(decision.request_id),
                "kind": "clarification",
                "prompt": assessment.follow_up,
                "message_id": str(follow_up.id),
                "expires_at": deadline.isoformat(),
            },
        )
        db.flush()
        return True

    decision.state = "answered"
    decision.resolved_at = now
    if task.graph_version == 6:
        # v6 reads the durable rows, not the revision counter: revision 1 of a
        # task shell is RESERVED for the first plan, so an answered pre-plan
        # request only clears the wait and leaves the task unknown until a plan
        # is actually saved. A task already running keeps the status its work
        # left it in - an answered wait is not a new plan.
        if _current_plan(db, task) is None:
            task.status = "unknown"
    else:
        task.status = "planned" if task.current_revision else "unknown"
    task.updated_at = now
    task.fence = run.fence
    append_event(
        db,
        conversation_id=conversation.id,
        run_id=run.id,
        event_type="task.decision_resolved",
        payload={
            "schema_version": 1,
            "run_id": str(run.id),
            "revision": decision.plan_revision,
            "request_id": str(decision.request_id),
            "state": "answered",
        },
    )
    db.flush()
    return True


def release_clarification_claim(
    db: Session,
    claim,
    *,
    decision_id: uuid.UUID,
    now: datetime,
) -> bool:
    """Return the run to its wait without changing the request or its replies.

    A transient inference failure keeps everything durable: the same request
    stays open, every reply stays bound, and only the worker's claim is fenced
    back so another turn can try again.
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("an aware timestamp is required")
    now = now.astimezone(UTC)
    identity = (
        db.query(TaskDecisionRecord.run_id, TaskDecisionRecord.resuming_run_id)
        .filter_by(id=decision_id)
        .one_or_none()
    )
    if identity is None or claim.run_id not in (
        identity.run_id,
        identity.resuming_run_id,
    ):
        # A v6 schema-2 request is owned by the run that parked the wait and
        # assessed by the run that resumed the task; a legacy row names only
        # the one run, so its claim is still the only one that fits.
        return False
    scope = _lock_decision_scope(db, run_id=claim.run_id, decision_id=decision_id)
    if scope is None:
        return False
    _conversation, _project, run, job, task, decision = scope
    if (
        decision.kind != "clarification"
        or decision.state != "open"
        or run.status != "running"
        or run.fence != claim.fence
        or job.fence != claim.fence
        or job.owner_id != claim.worker_id
    ):
        return False
    run.status = "waiting_input"
    run.fence = claim.fence + 1
    job.fence = task.fence = run.fence
    job.owner_id = job.lease_until = None
    job.available_at = now
    db.flush()
    return True


def create_pre_plan_clarification(
    db: Session,
    claim: Claim,
    *,
    prompt: str,
    now: datetime,
) -> TaskDecisionRequestV2:
    """Mint the deterministic task shell that owns a clarification asked before any plan.

    A turn with actionable missing intent has nothing to plan against yet, so
    the shell is the honest shape and the only shape: revision 1 is the task's
    RESERVED first revision, no ``TaskPlanRecord`` row and no empty dummy plan
    is written to park a wait, and ``digest`` stays ``None`` - the explicit
    no-plan marker the durable request binds. The request itself is minted by
    the maintained v6 door, so it carries that marker, the goal/frontier and
    evidence the run admitted in its pinned snapshot, the task and session
    identity, the actor the wait waits on, and the expiry it carries.
    Informational or invalid turns never reach this door: a blank question is
    refused, so ordinary chat cannot mint a task.

    Idempotent - a run whose task already exists answers the open request the
    ledger holds, never a second row. The caller owns the commit.
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("an aware timestamp is required")
    now = now.astimezone(UTC)
    if not isinstance(prompt, str) or not prompt.strip():
        raise TaskStateError(
            "clarification_prompt_missing",
            "an actionable clarification question is required",
        )
    if not isinstance(claim, Claim) or claim.user_id is None:
        raise TaskStateError("invalid_claim", "a worker claim is required")
    run = db.get(Run, claim.run_id)
    if run is None:
        raise TaskStateError("run_not_found", "the claimed run does not exist")
    if (run.graph_version or 1) != 6:
        raise TaskStateError(
            "graph_version", "only a v6 run may own a pre-plan task shell"
        )
    task = task_for_run(db, claim.run_id)
    if task is not None:
        if _current_plan(db, task) is not None:
            raise TaskStateError(
                "plan_present",
                "a task that already has a plan clarifies through its own wait",
            )
    else:
        context = _default_context(run, claim)
        if context["graph_version"] != 6:
            raise TaskStateError(
                "state_corrupt",
                "the v6 run pins no admitted task context to bind the shell to",
            )
        task = TaskRecord(
            run_id=run.id,
            project_id=run.project_id,
            conversation_id=run.conversation_id,
            initiator_id=claim.user_id,
            scope=context["scope"],
            mode=context["mode"],
            graph_version=6,
            # Revision 1 is reserved for the first canonical plan; it is not a
            # plan the task has, and nothing here invents one to park a wait.
            current_revision=1,
            digest=None,
            status="waiting",
            fence=claim.fence,
            context_json=json.dumps(context),
            counters_json=TaskCounters().model_dump_json(),
        )
        db.add(task)
        db.flush()
        bind_task_run(db, task_id=task.id, run_id=run.id)
    request = prepare_continuation_request(
        db,
        task_id=task.id,
        originating_run_id=run.id,
        kind="clarification",
        now=now,
        prompt=prompt,
    )
    row = (
        db.query(TaskDecisionRecord)
        .filter_by(task_id=task.id, request_id=request.request_id)
        .one()
    )
    if row.actor_id is None:
        # The wait names the person it waits on: the shell has no other actor
        # to read, and the request stays open for exactly this one.
        row.actor_id = claim.user_id
    return request
