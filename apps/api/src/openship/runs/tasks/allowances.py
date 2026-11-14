"""Monotonic task-wide work allowances for conversation-continuous runs."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import (
    BigInteger,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Session

from ...auth.models import Base
from ...execution.admission import require_live_claim
from .v6_state import task_for_run

DIMENSIONS = (
    "steps",
    "tool_calls",
    "model_turns",
    "generation_attempts",
    "output_tokens",
    "active_ms",
)


@dataclass(frozen=True)
class TaskBaseAllowance:
    steps: int = 32
    tool_calls: int = 64
    model_turns: int = 128
    generation_attempts: int = 256
    output_tokens: int = 48_000
    active_ms: int = 24 * 60 * 60 * 1000


@dataclass(frozen=True)
class WorkCharge:
    steps: int = 0
    tool_calls: int = 0
    model_turns: int = 0
    generation_attempts: int = 0
    output_tokens: int = 0
    active_ms: int = 0

    def values(self) -> dict[str, int]:
        values = {dimension: getattr(self, dimension) for dimension in DIMENSIONS}
        if any(type(value) is not int or value < 0 for value in values.values()):
            raise ValueError("work charges must be non-negative integers")
        return values


@dataclass(frozen=True)
class AllowanceSnapshot:
    base: TaskBaseAllowance = field(default_factory=TaskBaseAllowance)
    consumed: dict[str, int] = field(default_factory=dict)
    reserved: dict[str, int] = field(default_factory=dict)
    revision: int = 1
    usage: dict[str, int] = field(default_factory=dict)
    count: int = 1
    effective_limits: dict[str, int] = field(default_factory=dict)
    hard_caps: dict[str, int] = field(default_factory=lambda: {"output_tokens": 4000})


@dataclass(frozen=True)
class AllowanceAdmission:
    allowed: bool
    blocker: str | None = None
    dimension: str | None = None


@dataclass(frozen=True)
class WorkReservation:
    reservation_key: str
    charges: dict[str, int]
    replayed: bool = False


class TaskAllowanceRecord(Base):
    __tablename__ = "task_allowances"
    task_id = Column(UUID(as_uuid=True), ForeignKey("task_records.id", ondelete="CASCADE"), primary_key=True)
    base_json = Column(Text, nullable=False)
    consumed_json = Column(Text, nullable=False, server_default="{}")
    reserved_json = Column(Text, nullable=False, server_default="{}")
    usage_json = Column(Text, nullable=False, server_default="{}")
    revision = Column(Integer, nullable=False, server_default="1")
    count = Column(Integer, nullable=False, server_default="1")
    active_started_at = Column(DateTime(timezone=True), nullable=True)
    active_deadline_at = Column(DateTime(timezone=True), nullable=True)
    active_ms = Column(BigInteger, nullable=False, server_default="0")


class TaskWorkReservation(Base):
    __tablename__ = "task_work_reservations"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    task_id = Column(UUID(as_uuid=True), ForeignKey("task_allowances.task_id", ondelete="CASCADE"), nullable=False)
    reservation_key = Column(String(192), nullable=False)
    charge_json = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    __table_args__ = (UniqueConstraint("task_id", "reservation_key", name="uq_task_work_reservation_key"),)


def evaluate_allowance(snapshot: AllowanceSnapshot, charge: WorkCharge) -> AllowanceAdmission:
    values = charge.values()
    for dimension, amount in values.items():
        base_limit = getattr(snapshot.base, dimension)
        limit = snapshot.effective_limits.get(dimension, base_limit)
        hard_cap = snapshot.hard_caps.get(dimension)
        if hard_cap is not None and amount > hard_cap:
            return AllowanceAdmission(False, "hard", dimension)
        used = snapshot.consumed.get(dimension, 0) + snapshot.reserved.get(dimension, 0)
        if used + amount > limit:
            blocker = "episode" if limit < base_limit else "task"
            return AllowanceAdmission(False, blocker, dimension)
    return AllowanceAdmission(True)


def _json(value: str | None) -> dict:
    result = json.loads(value or "{}")
    if not isinstance(result, dict):
        raise TypeError("task allowance data is corrupt")
    return result


def allowance_row(db: Session, task_id: uuid.UUID) -> TaskAllowanceRecord:
    """Get or initialize the shared row without racing first-use inserts."""
    base = TaskBaseAllowance()
    values = {
        "task_id": task_id,
        "base_json": json.dumps(base.__dict__, sort_keys=True),
    }
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert

        db.execute(
            insert(TaskAllowanceRecord)
            .values(**values)
            .on_conflict_do_nothing(index_elements=["task_id"])
        )
    elif dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert

        db.execute(
            insert(TaskAllowanceRecord)
            .values(**values)
            .on_conflict_do_nothing(index_elements=["task_id"])
        )
    else:
        if db.get(TaskAllowanceRecord, task_id) is None:
            db.add(TaskAllowanceRecord(**values))
            db.flush()
    return (
        db.query(TaskAllowanceRecord)
        .filter_by(task_id=task_id)
        .with_for_update()
        .one()
    )


def reserve_task_work(
    db: Session, *, claim, task_id: uuid.UUID, reservation_key: str, charge: WorkCharge
) -> WorkReservation:
    run = require_live_claim(db, claim, lock=True)
    task = task_for_run(db, run.id)
    if run.graph_version != 6 or task is None or task.id != task_id:
        raise ValueError("task allowance is unavailable for this run")
    if not reservation_key or len(reservation_key) > 192:
        raise ValueError("reservation key must be non-empty and at most 192 characters")
    values = charge.values()
    row = allowance_row(db, task_id)
    existing = db.query(TaskWorkReservation).filter_by(
        task_id=task_id, reservation_key=reservation_key
    ).one_or_none()
    if existing is not None:
        if _json(existing.charge_json) != values:
            raise ValueError("reservation key was reused with a different charge")
        return WorkReservation(reservation_key, values, replayed=True)
    base_data = _json(row.base_json)
    snapshot = AllowanceSnapshot(
        base=TaskBaseAllowance(**base_data),
        consumed=_json(row.consumed_json),
        reserved=_json(row.reserved_json),
    )
    admission = evaluate_allowance(snapshot, charge)
    if not admission.allowed:
        raise ValueError(f"{admission.blocker}_allowance_exhausted:{admission.dimension}")
    reserved = _json(row.reserved_json)
    for dimension, amount in values.items():
        reserved[dimension] = reserved.get(dimension, 0) + amount
    row.reserved_json = json.dumps(reserved, sort_keys=True)
    db.add(TaskWorkReservation(task_id=task_id, reservation_key=reservation_key,
                               charge_json=json.dumps(values, sort_keys=True)))
    db.flush()
    return WorkReservation(reservation_key, values)


def active_deadline(now: datetime, *, active_ms: int, base_active_ms: int = 24 * 60 * 60 * 1000) -> datetime:
    """Return a fresh interval deadline from remaining active allowance."""
    if active_ms < 0 or base_active_ms < 0:
        raise ValueError("active allowance cannot be negative")
    return now + timedelta(milliseconds=max(0, base_active_ms - active_ms))
