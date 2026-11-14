"""Task-scoped active-time accounting; durable waits never spend active time."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.orm import Session

from ...execution.admission import require_live_claim
from .allowances import TaskAllowanceRecord, TaskBaseAllowance, active_deadline
from .v6_state import task_for_run


def _row_for_claim(db: Session, claim, task_id: UUID):
    run = require_live_claim(db, claim, lock=True)
    task = task_for_run(db, run.id)
    if run.graph_version != 6 or task is None or task.id != task_id:
        raise ValueError("task allowance is unavailable for this run")
    row = db.query(TaskAllowanceRecord).filter_by(task_id=task_id).with_for_update().one_or_none()
    if row is None:
        base = TaskBaseAllowance()
        row = TaskAllowanceRecord(task_id=task_id, base_json=__import__("json").dumps(base.__dict__, sort_keys=True))
        db.add(row)
        db.flush()
    return row


def open_active_interval(db: Session, *, claim, task_id: UUID, now: datetime) -> datetime:
    row = _row_for_claim(db, claim, task_id)
    if row.active_started_at is None:
        deadline = active_deadline(now, active_ms=int(row.active_ms or 0))
        row.active_started_at = now
        row.active_deadline_at = deadline
    else:
        deadline = row.active_deadline_at
    db.flush()
    return deadline


def close_active_interval(db: Session, *, claim, task_id: UUID, now: datetime) -> None:
    row = _row_for_claim(db, claim, task_id)
    if row.active_started_at is None or row.active_deadline_at is None:
        return
    started = row.active_started_at
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    deadline = row.active_deadline_at
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=UTC)
    current = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    row.active_ms = int(row.active_ms or 0) + max(
        0, int((min(current, deadline) - started).total_seconds() * 1000)
    )
    row.active_started_at = None
    row.active_deadline_at = None
    consumed = __import__("json").loads(row.consumed_json or "{}")
    consumed["active_ms"] = int(row.active_ms)
    row.consumed_json = __import__("json").dumps(consumed, sort_keys=True)
    db.flush()
