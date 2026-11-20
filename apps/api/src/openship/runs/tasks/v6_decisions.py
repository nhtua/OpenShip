"""Bound v6 continuation decision requests: at most one open request per task.

``prepare_continuation_request`` reads the task's durable ledger - session
identity, run lineage, pinned base allowance, usage and reservations, the
limiting dimensions, the exact grants this kind would mint, and the pinned
hard caps - and either returns the task's already-open v6 request as-is or
mints exactly one open ``TaskDecisionRecord`` row with ``schema_version = 2``.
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
from ..models import Run
from ..sessions.models import ConversationSession
from .allowances import DIMENSIONS, AllowanceSnapshot, allowance_snapshot
from .models import TaskDecisionRecord, TaskRecord, TaskRepairCycle, TaskRunBinding
from .v6_contracts import TaskDecisionRequestV2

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
    cycle_ordinals = db.query(TaskRepairCycle.ordinal).filter_by(task_id=task_id).all()
    payload = _request_payload(
        task=task,
        session=session,
        origin=origin,
        kind=kind,
        snapshot=snapshot,
        next_cycle_ordinal=max((ordinal for (ordinal,) in cycle_ordinals), default=1)
        + 1,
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


def _request_view(row: TaskDecisionRecord) -> TaskDecisionRequestV2:
    """Project one durable request row onto the frozen contract."""
    return TaskDecisionRequestV2(
        schema_version=2,
        request_id=row.request_id,
        task_id=row.task_id,
        origin_run_id=row.run_id,
        kind=row.kind,
        state=row.state,
        plan_revision=int(row.plan_revision),
        expected_digest=row.expected_digest,
        expires_at=row.expires_at,
    )
