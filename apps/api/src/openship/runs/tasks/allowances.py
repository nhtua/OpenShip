"""Monotonic task-wide work allowances for conversation-continuous runs."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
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
from ...execution.admission import (
    require_live_claim,
    require_live_claim_at_db_clock,
)
from ..models import Run
from ..queue import Claim
from .v6_contracts import ExecutionConfigV6
from .v6_state import task_for_run

MAX_DB_INTEGER = 2**63 - 1
MAX_ALLOWANCE_COUNT = 2**31 - 1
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
    episode_limits: dict[str, int] = field(default_factory=dict)
    episode_used: dict[str, int] = field(default_factory=dict)
    episode_reserved: dict[str, int] = field(default_factory=dict)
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
    active_run_id = Column(UUID(as_uuid=True), nullable=True)
    active_fence = Column(Integer, nullable=True)
    __table_args__ = (
        CheckConstraint(
            f"count BETWEEN 1 AND {MAX_ALLOWANCE_COUNT} AND "
            f"revision BETWEEN 1 AND {MAX_ALLOWANCE_COUNT}",
            name="ck_task_allowances_count_bounds",
        ),
        CheckConstraint(
            "active_ms BETWEEN 0 AND 9223372036854775807",
            name="ck_task_allowances_active_ms_bounds",
        ),
        CheckConstraint(
            "(active_started_at IS NULL AND active_deadline_at IS NULL "
            "AND active_run_id IS NULL AND active_fence IS NULL) OR "
            "(active_started_at IS NOT NULL AND active_deadline_at IS NOT NULL "
            "AND active_run_id IS NOT NULL AND active_fence IS NOT NULL "
            "AND active_fence >= 1)",
            name="ck_task_allowances_active_owner_shape",
        ),
    )


class TaskWorkReservation(Base):
    __tablename__ = "task_work_reservations"
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    task_id = Column(UUID(as_uuid=True), ForeignKey("task_allowances.task_id", ondelete="CASCADE"), nullable=False)
    run_id = Column(UUID(as_uuid=True), ForeignKey("runs.id", ondelete="CASCADE"), nullable=False)
    reservation_key = Column(String(192), nullable=False)
    charge_json = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    __table_args__ = (
        UniqueConstraint(
            "task_id", "run_id", "reservation_key",
            name="uq_task_work_reservation_run_key",
        ),
    )


def evaluate_allowance(snapshot: AllowanceSnapshot, charge: WorkCharge) -> AllowanceAdmission:
    values = charge.values()
    if type(snapshot.count) is not int or not 1 <= snapshot.count <= MAX_ALLOWANCE_COUNT:
        raise ValueError("allowance count is outside database bounds")
    if (
        type(snapshot.revision) is not int
        or not 1 <= snapshot.revision <= MAX_ALLOWANCE_COUNT
    ):
        raise ValueError("allowance revision is outside database bounds")
    base_values = {
        dimension: getattr(snapshot.base, dimension) for dimension in DIMENSIONS
    }
    for dimension, base in base_values.items():
        if type(base) is not int or not 0 <= base <= MAX_DB_INTEGER:
            raise ValueError(f"base allowance for {dimension} is invalid")
        if base * snapshot.count > MAX_DB_INTEGER:
            raise ValueError(f"task allowance for {dimension} exceeds database bounds")
    for limits in (
        snapshot.consumed,
        snapshot.reserved,
        snapshot.episode_used,
        snapshot.episode_reserved,
        snapshot.episode_limits,
        snapshot.hard_caps,
        snapshot.usage,
    ):
        if any(
            dimension not in DIMENSIONS
            or type(value) is not int
            or not 0 <= value <= MAX_DB_INTEGER
            for dimension, value in limits.items()
        ):
            raise ValueError("allowance counters or limits are invalid")

    # Hard request limits are independent and have precedence over both
    # episode and task exhaustion.
    for dimension, amount in values.items():
        hard_cap = snapshot.hard_caps.get(dimension)
        if hard_cap is not None and amount > hard_cap:
            return AllowanceAdmission(False, "hard", dimension)
    for dimension, amount in values.items():
        task_limit = base_values[dimension] * snapshot.count
        task_used = (
            snapshot.consumed.get(dimension, 0)
            + snapshot.reserved.get(dimension, 0)
        )
        if task_used + amount > task_limit:
            return AllowanceAdmission(False, "task", dimension)
    for dimension, amount in values.items():
        episode_limit = snapshot.episode_limits.get(dimension)
        if episode_limit is None:
            continue
        episode_used = (
            snapshot.episode_used.get(dimension, 0)
            + snapshot.episode_reserved.get(dimension, 0)
        )
        if episode_used + amount > episode_limit:
            return AllowanceAdmission(False, "episode", dimension)
    return AllowanceAdmission(True)


def _json(value: str | None) -> dict:
    result = json.loads(value or "{}")
    if not isinstance(result, dict):
        raise TypeError("task allowance data is corrupt")
    return result


def _base_from_json(value: str) -> TaskBaseAllowance:
    data = _json(value)
    if set(data) != set(DIMENSIONS):
        raise ValueError("persisted base allowance is incomplete")
    for dimension, amount in data.items():
        if type(amount) is not int or not 0 <= amount <= MAX_DB_INTEGER:
            raise ValueError(f"persisted base allowance for {dimension} is invalid")
    return TaskBaseAllowance(**data)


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
        .populate_existing()
        .one()
    )


def _episode_limits(run: Run) -> dict[str, int]:
    try:
        execution = ExecutionConfigV6.model_validate_json(
            run.execution_configuration or ""
        )
    except (TypeError, ValueError) as invalid:
        raise ValueError("pinned v6 episode limits are unavailable") from invalid
    limits = execution.episode_limits
    return {
        "steps": limits.max_plan_steps,
        "tool_calls": limits.max_tool_calls,
        "model_turns": limits.max_model_turns,
        "generation_attempts": limits.max_generation_attempts,
        "output_tokens": limits.max_output_tokens,
    }


def _episode_reservations(
    db: Session, *, task_id: uuid.UUID, run_id: uuid.UUID
) -> dict[str, int]:
    used = {dimension: 0 for dimension in DIMENSIONS}
    rows = db.query(TaskWorkReservation.charge_json).filter_by(
        task_id=task_id, run_id=run_id
    )
    for (charge_json,) in rows:
        for dimension, amount in _json(charge_json).items():
            if dimension not in DIMENSIONS or type(amount) is not int or amount < 0:
                raise ValueError("persisted work reservation is corrupt")
            total = used[dimension] + amount
            if total > MAX_DB_INTEGER:
                raise ValueError("episode allowance counters exceed database bounds")
            used[dimension] = total
    return used


def reserve_task_work(
    db: Session,
    *,
    claim: Claim,
    task_id: uuid.UUID,
    reservation_key: str,
    charge: WorkCharge,
) -> WorkReservation:
    run = require_live_claim(db, claim, lock=True)
    task = task_for_run(db, run.id)
    if run.graph_version != 6 or task is None or task.id != task_id:
        raise ValueError("task allowance is unavailable for this run")
    if not reservation_key or len(reservation_key) > 192:
        raise ValueError("reservation key must be non-empty and at most 192 characters")
    values = charge.values()
    row = allowance_row(db, task_id)
    require_live_claim_at_db_clock(db, claim)
    if row.count != 1:
        raise ValueError(
            "continuation grant authority is not integrated; allowance count must remain one"
        )
    existing = db.query(TaskWorkReservation).filter_by(
        task_id=task_id, run_id=run.id, reservation_key=reservation_key
    ).one_or_none()
    if existing is not None:
        if _json(existing.charge_json) != values:
            raise ValueError("reservation key was reused with a different charge")
        return WorkReservation(reservation_key, values, replayed=True)
    snapshot = AllowanceSnapshot(
        base=_base_from_json(row.base_json),
        consumed=_json(row.consumed_json),
        reserved=_json(row.reserved_json),
        count=int(row.count),
        episode_limits=_episode_limits(run),
        episode_reserved=_episode_reservations(
            db, task_id=task_id, run_id=run.id
        ),
    )
    admission = evaluate_allowance(snapshot, charge)
    if not admission.allowed:
        raise ValueError(f"{admission.blocker}_allowance_exhausted:{admission.dimension}")
    reserved = _json(row.reserved_json)
    for dimension, amount in values.items():
        reserved[dimension] = reserved.get(dimension, 0) + amount
    row.reserved_json = json.dumps(reserved, sort_keys=True)
    db.add(
        TaskWorkReservation(
            task_id=task_id,
            run_id=run.id,
            reservation_key=reservation_key,
            charge_json=json.dumps(values, sort_keys=True),
        )
    )
    db.flush()
    return WorkReservation(reservation_key, values)


def active_deadline(now: datetime, *, active_ms: int, base_active_ms: int = 24 * 60 * 60 * 1000) -> datetime:
    """Return a fresh interval deadline from remaining active allowance."""
    if (
        type(active_ms) is not int
        or type(base_active_ms) is not int
        or not 0 <= active_ms <= MAX_DB_INTEGER
        or not 0 <= base_active_ms <= MAX_DB_INTEGER
    ):
        raise ValueError("active allowance is outside database bounds")
    try:
        return now + timedelta(milliseconds=max(0, base_active_ms - active_ms))
    except OverflowError as error:
        raise ValueError("active deadline exceeds datetime bounds") from error
