"""Bound v6 continuation decision requests: at most one open request per task.

``prepare_continuation_request`` reads the task's durable ledger - session
identity, run lineage, pinned base allowance, usage and reservations, the
limiting dimensions, the exact grants this kind would mint, and the pinned
hard caps - and either returns the task's already-open v6 request as-is or
mints exactly one open ``TaskDecisionRecord`` row with ``schema_version = 2``.
``apply_task_decision_v2`` then consumes one bound request atomically: grants
minted server-side from the task's pinned base, the allowance revision bumped,
the task transitioned and the command/result recorded (successor intent arrives
with Task 15D). Allocation itself consumes nothing: no grant row, no allowance
revision bump, no task transition.
The guarded uniqueness over ``task_id`` where ``state = 'open' AND
schema_version = 2`` backs the lookup at the durable layer. Allocation
consumes nothing: no grant row, no allowance revision bump, no task
transition. The caller owns the commit boundary; consumption
(``apply_task_decision_v2``) arrives with Task 15C.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy.orm import Session

from ...capabilities.contracts import canonical_digest, canonical_json
from ...chat.models import Conversation
from ...execution.models import ToolOperation
from ...messaging.models import MessageTransportState
from ...messaging.outbox import enqueue_run
from ...workspace.models import Project
from ..models import Run, RunJob
from ..sessions.models import ConversationSession
from ..sessions.reconcile import (
    DispatchRecord,
    operation_dispatch_status,
    reconcile_pending_dispatch,
)
from .allowances import (
    DIMENSIONS,
    AllowanceSnapshot,
    TaskAllowanceRecord,
    allowance_snapshot,
)
from .models import (
    TaskDecisionCommandRecord,
    TaskDecisionRecord,
    TaskGrantRecord,
    TaskPlanRecord,
    TaskRecord,
    TaskRepairCycle,
    TaskRunBinding,
    TaskStepAttempt,
)
from .v6_contracts import (
    TaskDecisionCommandV2,
    TaskDecisionRequestV2,
    TaskDecisionResultV2,
    TaskPlanV2,
    TaskSummaryV2,
)
from .v6_state import TaskCycleError, bind_task_run, validate_attempt_cycle

REQUEST_EXPIRY = timedelta(hours=24)
#: The dimensions a grant can grow: linear allowance growth only, per spec §5.
GRANT_DIMENSIONS = ("model_turns", "generation_attempts")


def _request_payload(
    *,
    task: TaskRecord,
    session: ConversationSession,
    origin: Run,
    kind: Literal[
        "execution_continuation",
        "repair_cycle",
        "combined_continuation",
    ],
    snapshot: AllowanceSnapshot,
    next_cycle_ordinal: int,
    now: datetime,
) -> dict:
    """The canonical JSON preimage one v6 request digest is computed over.

    Every input is a read of the durable ledger, so a changed ledger moves
    the digest: session/epoch, task/origin, the plan and allowance revisions,
    evidence refs, usage and reservations, the limiting dimensions, the
    exact grants this kind would mint (base increments only, P6), the pinned
    hard caps and the expiry the request will carry.
    """
    base = {dimension: getattr(snapshot.base, dimension) for dimension in DIMENSIONS}
    used = {
        dimension: snapshot.consumed.get(dimension, 0)
        + snapshot.reserved.get(dimension, 0)
        for dimension in DIMENSIONS
    }
    limiting = tuple(
        dimension
        for dimension in DIMENSIONS
        if used[dimension] >= base[dimension] * snapshot.count
    )
    try:
        evidence = json.loads(task.accepted_evidence_json)
    except (TypeError, ValueError) as corrupt:
        raise ValueError("persisted task evidence is corrupt") from corrupt
    if not isinstance(evidence, list):
        # The ledger's corrupt-data family is ValueError, as in allowances.py:
        # a corrupt evidence field fails closed as an unavailable ledger, not
        # as an unclassified crash.
        raise ValueError("persisted task evidence is corrupt")  # noqa: TRY004
    increments = {dimension: base[dimension] for dimension in GRANT_DIMENSIONS}
    grants: dict[str, dict[str, int]] = {}
    if kind in ("execution_continuation", "combined_continuation"):
        grants["execution_continuation"] = increments
    if kind in ("repair_cycle", "combined_continuation"):
        grants["repair_cycle"] = {
            **increments,
            "cycle_ordinal": next_cycle_ordinal,
        }
    expires_at = now + REQUEST_EXPIRY
    return {
        "schema_version": 2,
        "session_id": str(session.id),
        "session_epoch": session.epoch,
        "task_id": str(task.id),
        "origin_run_id": str(origin.id),
        "kind": kind,
        "plan_revision": int(task.current_revision),
        "allowance_revision": int(snapshot.revision),
        "allowance_count": int(snapshot.count),
        "base": base,
        "consumed": dict(snapshot.consumed),
        "reserved": dict(snapshot.reserved),
        "usage": dict(snapshot.usage),
        "episode_limits": dict(snapshot.episode_limits),
        "limiting_dimensions": list(limiting),
        "evidence_refs": evidence,
        "proposed_grants": grants,
        "hard_caps": dict(snapshot.hard_caps),
        "expires_at": expires_at.isoformat(),
    }


def prepare_continuation_request(
    db: Session,
    *,
    task_id: UUID,
    originating_run_id: UUID,
    kind: Literal[
        "execution_continuation",
        "repair_cycle",
        "combined_continuation",
    ],
    now: datetime,
) -> TaskDecisionRequestV2:
    """Return the task's open v6 request, minting one only when none is open.

    Idempotent: while an open ``schema_version = 2`` request exists for the
    task, ANY further allocation - of any kind - returns that same request,
    never a second row. Inputs are validated against durable rows: the task
    and origin must exist, the origin must belong to the task's run lineage
    (its origin run or a maintained ``TaskRunBinding``), and the session
    identity and epoch come from the persisted session row. Allocation
    consumes no generation and mutates no ledger; the caller commits.
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("an aware timestamp is required")
    now = now.astimezone(UTC)
    task = db.get(TaskRecord, task_id)
    if task is None or task.graph_version != 6:
        raise ValueError("only a durable v6 task can own a continuation request")
    origin = db.get(Run, originating_run_id)
    if origin is None:
        raise ValueError("the originating run does not exist")
    if origin.graph_version != 6:
        raise ValueError("continuation requests bind to v6 runs")
    if origin.id != task.run_id and (
        db.query(TaskRunBinding)
        .filter_by(task_id=task_id, run_id=originating_run_id)
        .one_or_none()
        is None
    ):
        raise ValueError("the originating run must belong to the task's run lineage")
    open_request = (
        db.query(TaskDecisionRecord)
        .filter_by(task_id=task_id, state="open")
        .filter(TaskDecisionRecord.schema_version == 2)
        .one_or_none()
    )
    if open_request is not None:
        return _request_view(open_request)
    session = (
        db.get(ConversationSession, origin.session_id)
        if origin.session_id is not None
        else None
    )
    if session is None:
        raise ValueError("the origin run carries no persisted session identity")
    snapshot = allowance_snapshot(db, task_id=task_id, run=origin)
    payload = _request_payload(
        task=task,
        session=session,
        origin=origin,
        kind=kind,
        snapshot=snapshot,
        next_cycle_ordinal=_next_cycle_ordinal(db, task_id),
        now=now,
    )
    record = TaskDecisionRecord(
        task_id=task_id,
        run_id=originating_run_id,
        request_id=uuid.uuid4(),
        kind=kind,
        plan_revision=int(task.current_revision),
        expected_digest=canonical_digest(payload),
        state="open",
        request_json=canonical_json(payload).decode("utf-8"),
        expires_at=now + REQUEST_EXPIRY,
        schema_version=2,
    )
    db.add(record)
    db.flush()
    return _request_view(record)


#: The durable ``TaskDecisionRecord.state`` a consumed v6 request carries.
#: ``consumed`` is not in the legacy ``ck_task_decisions_state`` vocabulary, and
#: widening that CHECK would mean editing the already-stamped 046 revision
#: (forbidden), so consumption is recorded with the existing vocabulary - the
#: command record being the authoritative ledger of what the request settled -
#: and the contract's ``consumed`` name stays a projection (see ``_request_view``).
CONSUMED_STATE = "confirmed"


def _request_view(row: TaskDecisionRecord) -> TaskDecisionRequestV2:
    """Project one durable request row onto the frozen contract.

    ``open`` and ``expired`` read through; anything else the ledger recorded
    (``CONSUMED_STATE`` or a legacy terminal state) is the contract's ``consumed``.
    """
    return TaskDecisionRequestV2(
        schema_version=2,
        request_id=row.request_id,
        task_id=row.task_id,
        origin_run_id=row.run_id,
        kind=row.kind,
        state="open" if row.state == "open" else "expired" if row.state == "expired" else "consumed",
        plan_revision=int(row.plan_revision),
        expected_digest=row.expected_digest,
        expires_at=row.expires_at,
    )


#: The v6 actions that mint grants, and the request kind each must be consumed
#: from (the request-kind/action compatibility set of spec §6).
GRANT_BEARING_ACTIONS = (
    "continue_execution",
    "authorize_repair_cycle",
    "continue_and_repair",
)
ACTION_REQUEST_KIND = {
    "continue_execution": "execution_continuation",
    "authorize_repair_cycle": "repair_cycle",
    "continue_and_repair": "combined_continuation",
}
#: Which grant kinds each grant-bearing action mints, in minting order: the
#: combined command mints exactly two under ONE decision (ruling R1, spec §4).
ACTION_GRANT_KINDS = {
    "continue_execution": ("execution_continuation",),
    "authorize_repair_cycle": ("repair_cycle",),
    "continue_and_repair": ("execution_continuation", "repair_cycle"),
}
#: The durable ``TaskRecord.status`` each v6 action lands, in the vocabulary the
#: existing ``ck_task_records_status`` CHECK already admits. The task-level
#: ``continued``/``repaired``/``stopped`` words of spec §4 are display vocabulary:
#: a grant-bearing action resumes the waiting task, stopping cancels it, and
#: guidance leaves it where it waits, so no new durable status name is needed.
ACTION_TASK_STATUS = {
    "continue_execution": "running",
    "authorize_repair_cycle": "running",
    "continue_and_repair": "running",
    "stop_task": "cancelled",
}
#: Durable task status as the ``TaskSummaryV2.disposition`` the result reports.
TASK_DISPOSITION = {
    "unknown": "pending",
    "planned": "pending",
    "running": "partial",
    "waiting": "pending",
    "verification_pending": "partial",
    "completed": "verified",
    "blocked": "blocked",
    "failed": "blocked",
    "cancelled": "stopped",
}


class TaskDecisionError(ValueError):
    """One apply refusal, carrying the stable code 15D maps to HTTP."""

    def __init__(self, code: str, message: str | None = None):
        self.code = code
        super().__init__(message or code)


def _utc(value: datetime) -> datetime:
    """One stamp as an aware UTC datetime (SQLite hands naive ones back)."""
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _command_payload(command: TaskDecisionCommandV2) -> str:
    """The canonical fingerprint of one command, for the replay ledger.

    ``client_request_id`` is the idempotency key itself, so it stays out of the
    fingerprint: the same client id, or a different client id replaying the same
    consumed request and command payload, names the SAME committed command
    (spec §7), while any other field moving is a different payload.
    """
    payload = command.model_dump(mode="json")
    payload.pop("client_request_id", None)
    return canonical_json(payload).decode("utf-8")


def _granted_increments(db: Session, task_id: UUID) -> dict[str, int]:
    """The allowance grants already raised, summed per dimension.

    Open and consumed grants both count: a grant raises the task's ceiling and
    stays raised once consumed, so grants disable rather than reset (P6). This
    sum plus the pinned base is the effective allowance; ``usage``/``consumed``
    stay independent of it.
    """
    totals: dict[str, int] = {}
    for (increments_json,) in db.query(TaskGrantRecord.increments_json).filter_by(
        task_id=task_id
    ).all():
        increments = json.loads(increments_json)
        if not isinstance(increments, dict):
            raise ValueError("persisted grant increments are corrupt")  # noqa: TRY004
        for dimension, amount in increments.items():
            if dimension not in DIMENSIONS or type(amount) is not int or amount < 0:
                raise ValueError("persisted grant increments are corrupt")
            totals[dimension] = totals.get(dimension, 0) + amount
    return totals


def _next_cycle_ordinal(db: Session, task_id: UUID) -> int:
    """One past every repair cycle the ledger knows, granted or materialized."""
    granted = db.query(TaskGrantRecord.cycle_ordinal).filter_by(
        task_id=task_id, kind="repair_cycle"
    ).all()
    materialized = db.query(TaskRepairCycle.ordinal).filter_by(task_id=task_id).all()
    known = [ordinal for (ordinal,) in granted if ordinal is not None]
    known += [ordinal for (ordinal,) in materialized]
    return max(known, default=1) + 1


def consume_repair_cycle_grant(
    db: Session,
    *,
    task_id: UUID,
    cycle_ordinal: int,
    grant_id: UUID | None,
    attempt_ordinal: int | None = None,
    now: datetime,
) -> TaskGrantRecord:
    """The durable half of the cycle authority: name a grant, consume it once.

    The cycle authority proper (``validate_attempt_cycle``) keeps its exact
    signature and cannot read a ledger, so it admits the grant-bearing shape
    (spec P3) and this door is what NAMES the grant: the initial cycle's
    fabricated reference refuses first (``cycle_grant_invalid``), a cycle with
    no grant named stays refused (``cycle_grant_unavailable``, blocker 5's
    pinned leg), and only an unconsumed ``repair_cycle`` grant carrying that
    very ordinal for THIS task is admitted. The first attempt to claim it marks
    it ``consumed``; a second claim refuses. ``attempt_ordinal`` defaults to the
    cycle's own first attempt ordinal under its pinned total.
    """
    cycle_row = (
        db.query(TaskRepairCycle).filter_by(task_id=task_id, ordinal=1).one_or_none()
    )
    total_attempts = int(cycle_row.total_attempts) if cycle_row is not None else 1
    try:
        validate_attempt_cycle(
            attempt_ordinal=(
                attempt_ordinal
                if attempt_ordinal is not None
                else (cycle_ordinal - 1) * total_attempts + 1
            ),
            cycle_ordinal=cycle_ordinal,
            total_attempts=total_attempts,
            grant_id=grant_id,
        )
    except TaskCycleError as invalid:
        raise TaskDecisionError(invalid.code, str(invalid)) from invalid
    grant = (
        db.query(TaskGrantRecord)
        .filter_by(task_id=task_id, kind="repair_cycle", cycle_ordinal=cycle_ordinal)
        .filter(TaskGrantRecord.state == "open")
        .one_or_none()
    )
    if grant is None or (grant_id is not None and grant.id != grant_id):
        raise TaskDecisionError(
            "cycle_grant_unavailable",
            "no unconsumed repair-cycle grant names that cycle for this task",
        )
    grant.state = "consumed"
    grant.consumed_at = now
    db.flush()
    return grant


def _task_summary(db: Session, *, task: TaskRecord, origin: Run) -> TaskSummaryV2:
    """Read the task's durable record back into the result's task summary."""
    plan_row = (
        db.query(TaskPlanRecord)
        .filter_by(task_id=task.id, revision=task.current_revision)
        .one_or_none()
    )
    step_count = (
        len(TaskPlanV2.model_validate_json(plan_row.plan_json).steps)
        if plan_row is not None
        else 0
    )
    bound = db.query(TaskRunBinding.created_at, TaskRunBinding.run_id).filter_by(
        task_id=task.id
    ).all()
    current_run_id = max(bound, key=lambda entry: entry[0])[1] if bound else task.run_id
    return TaskSummaryV2(
        schema_version=2,
        task_id=task.id,
        origin_run_id=task.run_id,
        current_run_id=current_run_id,
        plan_revision=int(task.current_revision),
        disposition=TASK_DISPOSITION[str(task.status)],
        step_count=step_count,
        attempt_count=db.query(TaskStepAttempt).filter_by(task_id=task.id).count(),
        cycle_count=db.query(TaskRepairCycle).filter_by(task_id=task.id).count(),
    )


def _uncertain_lane_dispatches(
    db: Session, *, task_id: UUID, origin_run_id: UUID
) -> bool:
    """True when the task's lane holds a dispatch the ledger has not settled.

    The lane is the run the decision request belongs to plus every maintained
    ``TaskRunBinding`` lineage row for the task. A durable tool operation whose
    status names a dispatch (5A's pending/dispatched/started) and that no
    committed ``TaskStepAttempt`` names is uncertain in 5A's own
    reconciliation - the guard borrows that classification, it does not
    invent a second one.
    """
    lane_run_ids = [origin_run_id] + [
        bound_run_id
        for (bound_run_id,) in db.query(TaskRunBinding.run_id).filter_by(
            task_id=task_id
        ).all()
    ]
    operations = (
        db.query(ToolOperation)
        .filter(ToolOperation.run_id.in_(lane_run_ids))
        .all()
    )
    dispatches = tuple(
        DispatchRecord(
            operation_id=operation.id,
            status=operation_dispatch_status(operation.status),
        )
        for operation in operations
        if operation_dispatch_status(operation.status) is not None
    )
    if not dispatches:
        return False
    committed_operation_ids = {
        operation_id
        for (operation_id,) in db.query(TaskStepAttempt.operation_id).filter_by(
            task_id=task_id
        ).all()
        if operation_id is not None
    }
    return bool(
        reconcile_pending_dispatch(
            dispatches,
            committed_operation_ids=committed_operation_ids,
        ).uncertain
    )


def _create_successor_run(
    db: Session,
    *,
    task: TaskRecord,
    session: ConversationSession,
    origin: Run,
) -> Run:
    """The authorized successor: one queued v6 run plus one command intent.

    The shape mirrors the maintained admission door: the run carries the
    session identity and the graph thread it resumes, fenced one past the run
    the consumed request belongs to, with a fresh ``RunJob`` at its fence and
    the maintained outbox door creating the single ``run.execute`` command
    intent for that queued generation (idempotent per run and generation).
    The lineage binding goes through 14's maintained door so a later decision
    can name the successor as its own origin. What the successor may spend
    is the granted allowance; re-pinning its own execution configuration is
    Task 16/18 material (spec §11), so the run's stays unrecorded here.
    """
    successor = Run(
        conversation_id=task.conversation_id,
        project_id=task.project_id,
        session_id=session.id,
        graph_thread_id=str(session.id),
        status="queued",
        attempt=0,
        fence=int(origin.fence or 0) + 1,
        kind="chat",
        graph_version=6,
    )
    db.add(successor)
    db.flush()
    job = RunJob(run_id=successor.id, fence=successor.fence)
    db.add(job)
    db.flush()
    transport = db.query(MessageTransportState).filter_by(id=1).one()
    enqueue_run(
        db,
        successor.id,
        job.dispatch_generation,
        epoch=transport.transport_epoch,
    )
    bind_task_run(db, task_id=task.id, run_id=successor.id)
    return successor


def apply_task_decision_v2(
    db: Session,
    *,
    principal_id: UUID,
    task_id: UUID,
    command: TaskDecisionCommandV2,
    now: datetime,
) -> TaskDecisionResultV2:
    """Consume one bound request into server-minted grants, in one transaction.

    The caller commits. Every validation runs before any ledger row is mutated,
    so a refusal leaves nothing the caller could commit. The order is spec §4:
    validate → consume the open request (or allocate one for a grant-bearing
    action) → mint grants from the task's pinned base → bump the allowance
    revision → transition the task → record the command and its result →
    successor intent + dispatch/outbox through the maintained machinery (P5).
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise TaskDecisionError("an aware timestamp is required")
    now = now.astimezone(UTC)
    if command.task_id != task_id:
        raise TaskDecisionError(
            "scope_mismatch",
            "the command names a task other than the one the surface is bound to",
        )
    task = db.get(TaskRecord, task_id)
    if task is None or task.graph_version != 6:
        raise TaskDecisionError(
            "scope_mismatch", "only a durable v6 task can own a continuation decision"
        )
    if principal_id != task.initiator_id:
        raise TaskDecisionError(
            "scope_mismatch", "the principal is not the task's persisted initiator"
        )
    origin = db.get(Run, command.originating_run_id)
    if origin is None:
        raise TaskDecisionError("unknown_command_binding", "the originating run does not exist")
    if origin.graph_version != 6:
        raise TaskDecisionError("scope_mismatch", "continuation decisions bind to v6 runs")
    if origin.id != task.run_id and (
        db.query(TaskRunBinding)
        .filter_by(task_id=task_id, run_id=command.originating_run_id)
        .one_or_none()
        is None
    ):
        raise TaskDecisionError(
            "scope_mismatch", "the originating run must belong to the task's run lineage"
        )
    session = (
        db.get(ConversationSession, origin.session_id)
        if origin.session_id is not None
        else None
    )
    if session is None:
        raise TaskDecisionError(
            "unknown_command_binding", "the origin run carries no persisted session identity"
        )
    if command.session_id != session.id or command.epoch != session.epoch:
        raise TaskDecisionError(
            "command_binding_mismatch",
            "the command's session identity and epoch must match the persisted session's",
        )

    open_request = (
        db.query(TaskDecisionRecord)
        .filter_by(task_id=task_id, state="open")
        .filter(TaskDecisionRecord.schema_version == 2)
        .one_or_none()
    )
    named = (
        db.query(TaskDecisionRecord)
        .filter_by(task_id=task_id, request_id=command.request_id)
        .filter(TaskDecisionRecord.schema_version == 2)
        .one_or_none()
    )
    committed = (
        db.query(TaskDecisionCommandRecord)
        .filter_by(task_id=task_id)
        .filter(TaskDecisionCommandRecord.schema_version == 2)
        .filter(
            (TaskDecisionCommandRecord.client_request_id == command.client_request_id)
            | (TaskDecisionCommandRecord.request_id == command.request_id)
        )
        .all()
    )
    payload = _command_payload(command)
    for row in committed:
        envelope = json.loads(row.result_json)
        if canonical_json(envelope.get("command", {})).decode("utf-8") == payload:
            # Spec §7: the same client id, or a different client id replaying the
            # same consumed request and payload, returns the ONE committed result.
            return TaskDecisionResultV2.model_validate(envelope["result"], strict=False)
    # Expiry closes the request before a fresh command can spend it (P7), so the
    # 410 refusals come ahead of the id-conflict refusal: a consumed-and-expired
    # request replayed by a NEW command refuses expired, while the exact replay
    # above already returned its committed result and granted nothing.
    if open_request is not None and now > _utc(open_request.expires_at):
        raise TaskDecisionError(
            "request_expired", "the task's open request has passed its expiry"
        )
    if named is not None and named.state != "open" and now > _utc(named.expires_at):
        raise TaskDecisionError(
            "request_expired", "the request this command names has passed its expiry"
        )
    if committed:
        raise TaskDecisionError(
            "command_conflict",
            "the same command ids carry a different payload than the committed command",
        )
    if open_request is not None and command.request_id != open_request.request_id:
        raise TaskDecisionError(
            "command_conflict", "the command names a request other than the task's open one"
        )
    # Spec §6: the staleness pins are checked after the replay ledger, so a
    # committed command keeps replaying its result after the ledger moved.
    if command.plan_revision != int(task.current_revision):
        raise TaskDecisionError(
            "revision_stale", "the command's plan revision is not the task's current one"
        )
    snapshot = allowance_snapshot(db, task_id=task_id, run=origin)
    allowance = db.query(TaskAllowanceRecord).filter_by(task_id=task_id).one()
    if command.allowance_revision != int(allowance.revision):
        raise TaskDecisionError(
            "revision_stale", "the command's allowance revision is not the ledger's current one"
        )
    grant_bearing = command.action in GRANT_BEARING_ACTIONS
    required_kind = ACTION_REQUEST_KIND.get(command.action)
    if not grant_bearing and open_request is None:
        raise TaskDecisionError(
            "command_conflict", "no open request carries this stopping or guidance command"
        )
    request = open_request
    if request is None:
        if named is not None:
            raise TaskDecisionError(
                "command_conflict", "that request is already consumed: grants come once per request"
            )
        # Spec §4 step 2: allocate through the maintained door when the ledger
        # holds no open request, so the digest cannot drift; the minted row
        # carries exactly the request identity the command claims.
        prepare_continuation_request(
            db,
            task_id=task_id,
            originating_run_id=command.originating_run_id,
            kind=required_kind,
            now=now,
        )
        request = (
            db.query(TaskDecisionRecord)
            .filter_by(task_id=task_id, state="open")
            .filter(TaskDecisionRecord.schema_version == 2)
            .one()
        )
        request.request_id = command.request_id
    allocated = open_request is None
    if not allocated and command.expected_digest != request.expected_digest:
        # A command that restates an already-displayed request must restate its
        # digest exactly; a freshly allocated one carries the ledger's own.
        raise TaskDecisionError(
            "stale_evidence", "the command's digest is not the request's"
        )
    ledger_now = _utc(request.expires_at) - REQUEST_EXPIRY
    current_digest = canonical_digest(
        _request_payload(
            task=task,
            session=session,
            origin=db.get(Run, request.run_id),
            kind=request.kind,
            snapshot=snapshot,
            next_cycle_ordinal=_next_cycle_ordinal(db, task_id),
            now=ledger_now,
        )
    )
    if current_digest != request.expected_digest:
        raise TaskDecisionError(
            "stale_evidence",
            "the ledger the request was allocated against has moved",
        )

    # The lifecycle refusals come with the staleness pins, after the replay
    # ledger: an archived lane or a cancelled task holds nothing for a grant,
    # and both map onto the 409 family at the route (spec §6: archive/cancel
    # dispatch nothing).
    project = db.get(Project, task.project_id)
    if project is None or project.archived_at is not None:
        raise TaskDecisionError(
            "project_archived",
            "the task's project is archived or gone: a grant would reach nothing",
        )
    conversation = db.get(Conversation, task.conversation_id)
    if conversation is None or conversation.archived_at is not None:
        raise TaskDecisionError(
            "conversation_archived",
            "the task's conversation is archived or gone: a grant would reach nothing",
        )
    if task.status == "cancelled":
        raise TaskDecisionError(
            "task_cancelled",
            "the task was cancelled: a continuation decision grants nothing",
        )

    # P4, before any grant: an unsettled dispatch on the task's lane (5A's
    # reconciliation vocabulary) refuses with its own code - a grant may not
    # paper over uncertainty, so reconciliation comes first.
    if _uncertain_lane_dispatches(db, task_id=task_id, origin_run_id=request.run_id):
        raise TaskDecisionError(
            "decision_uncertainty",
            "the lane carries a dispatch the ledger has not settled",
        )

    base = {dimension: getattr(snapshot.base, dimension) for dimension in GRANT_DIMENSIONS}
    granted = _granted_increments(db, task_id)
    grant_kinds = ACTION_GRANT_KINDS.get(command.action, ())
    cycle_ordinal = (
        _next_cycle_ordinal(db, task_id) if "repair_cycle" in grant_kinds else None
    )
    revision = int(allowance.revision)

    # P6 first, before anything moves: a pinned hard cap DISABLES the grant, it
    # never resets a counter, so a refusal here leaves the ledger untouched. The
    # rule reads the EFFECTIVE allowance - the pinned base plus every grant
    # already raised, projected forward by the one base unit this grant carries.
    effective = {
        dimension: base[dimension] + granted.get(dimension, 0)
        for dimension in GRANT_DIMENSIONS
    }
    for grant_kind in grant_kinds:
        for dimension in GRANT_DIMENSIONS:
            cap = snapshot.hard_caps.get(dimension)
            if cap is None:
                continue
            raised = effective[dimension] + base[dimension]
            if raised > cap:
                raise TaskDecisionError(
                    "grant_hard_cap",
                    f"the pinned grant would push {dimension} past its pinned hard cap",
                )
        for dimension in GRANT_DIMENSIONS:
            effective[dimension] += base[dimension]

    # Spec §4 step 2: consume the request before the grants it spends exist.
    request.state = CONSUMED_STATE
    request.actor_id = principal_id
    request.resolved_at = now
    db.flush()

    minted: list[TaskGrantRecord] = []
    for grant_kind in grant_kinds:
        increments = {dimension: base[dimension] for dimension in GRANT_DIMENSIONS}
        revision += 1
        grant = TaskGrantRecord(
            task_id=task_id,
            origin_run_id=request.run_id,
            decision_id=request.id,
            kind=grant_kind,
            cycle_ordinal=(
                cycle_ordinal if grant_kind == "repair_cycle" else None
            ),
            increments_json=json.dumps(increments, sort_keys=True),
            allowance_revision=revision,
            state="open",
        )
        db.add(grant)
        minted.append(grant)
    if minted:
        # Grants raise the pinned ceiling and bump the ledger revision once per
        # grant: ``usage``, ``consumed``, ``reserved`` and the approved count
        # never move (P6), so the maintained charge path keeps its pinned
        # count-one discipline and its counters stay where they were charged.
        allowance.revision = revision
        db.flush()

    status = ACTION_TASK_STATUS.get(command.action)
    if status is not None:
        task.status = status
    task.updated_at = now

    # Spec §4 step 6 (P5), last of the consumption legs: a grant-bearing
    # decision records its authorized successor. One resuming run per lineage,
    # not one stacked per grant: if the lineage already holds its authorized
    # queued successor, this decision resumes through that recorded intent -
    # the maintained one-active-run-per-conversation invariant keeps its place,
    # and a replay returned above so a request either grants nothing or
    # records exactly one successor.
    resuming_run_id = None
    if grant_kinds:
        pending_successor = None
        for binding in db.query(TaskRunBinding).filter_by(task_id=task_id).all():
            candidate = db.get(Run, binding.run_id)
            if candidate is not None and candidate.status == "queued":
                pending_successor = candidate
                break
        if pending_successor is not None:
            resuming_run_id = pending_successor.id
        else:
            successor = _create_successor_run(
                db,
                task=task,
                session=session,
                origin=db.get(Run, request.run_id),
            )
            resuming_run_id = successor.id
        request.resuming_run_id = resuming_run_id
        db.flush()

    result = TaskDecisionResultV2(
        schema_version=2,
        request_id=request.request_id,
        task_id=task_id,
        originating_run_id=request.run_id,
        resuming_run_id=resuming_run_id,
        grant_id=(minted[0].id if minted else None),
        allowance_revision=revision,
        task=_task_summary(db, task=task, origin=origin),
    )
    db.add(
        TaskDecisionCommandRecord(
            task_id=task_id,
            run_id=request.run_id,
            decision_id=request.id,
            client_request_id=command.client_request_id,
            request_id=request.request_id,
            action=command.action,
            plan_revision=command.plan_revision,
            expected_digest=command.expected_digest,
            answer=command.answer,
            result_json=canonical_json(
                {
                    "command": json.loads(_command_payload(command)),
                    "result": result.model_dump(mode="json"),
                }
            ).decode("utf-8"),
            schema_version=2,
        )
    )
    db.flush()
    return result
