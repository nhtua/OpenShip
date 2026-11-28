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
from .models import TaskGrantRecord
from .v6_contracts import ExecutionConfigV6
from .v6_state import task_for_run

MAX_DB_INTEGER = 2**63 - 1
MAX_ALLOWANCE_COUNT = 2**31 - 1
DISPATCH_PHASES = ("model_turn", "tool_call")
#: The namespace the per-run consumed totals live under inside the allowance
#: record's usage map. A dimension name never contains a colon, so a
#: namespaced key can never be mistaken for a dimension by a consumer that
#: only reads the dimension-keyed totals.
RUN_USAGE_PREFIX = "run:"
DIMENSIONS = (
    "steps",
    "tool_calls",
    "model_turns",
    "generation_attempts",
    "output_tokens",
    "active_ms",
)
#: M4's durable hard-cap carrier: ONE versioned key inside the allowance
#: record's ``base_json`` (the pinned caps need no new column and no new
#: Alembic revision - head stays ``planning046``). The name can never collide
#: with a dimension, so a consumer that only reads dimension-keyed totals
#: never mistakes it for work, and the readers below validate it as ledger
#: data. The version suffix is the carrier's own contract version.
#:
#: D10 (Task 6): the carrier holds OPERATOR ceilings only. The first-use door
#: pins none, so the pinned base never masquerades as a cap that blocks
#: continuation - grants raise the effective allowance, nothing raises a cap.
HARD_CAP_CARRIER_KEY = "_hard_cap_v1"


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
    #: D10 (Task 6): the execution allowance the approved grants already
    #: raised, per dimension. Only ``kind == "execution_continuation"`` grant
    #: rows carry it - a repair grant names a cycle, it never buys work - so the
    #: effective task ceiling is the pinned base times the approved count plus
    #: these increments, never the base alone.
    granted: dict[str, int] = field(default_factory=dict)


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
    task_id = Column(
        UUID(as_uuid=True),
        ForeignKey("task_records.id", ondelete="CASCADE"),
        primary_key=True,
    )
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
    task_id = Column(
        UUID(as_uuid=True),
        ForeignKey("task_allowances.task_id", ondelete="CASCADE"),
        nullable=False,
    )
    run_id = Column(
        UUID(as_uuid=True), ForeignKey("runs.id", ondelete="CASCADE"), nullable=False
    )
    reservation_key = Column(String(192), nullable=False)
    charge_json = Column(Text, nullable=False)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    __table_args__ = (
        UniqueConstraint(
            "task_id",
            "run_id",
            "reservation_key",
            name="uq_task_work_reservation_run_key",
        ),
    )


def evaluate_allowance(
    snapshot: AllowanceSnapshot, charge: WorkCharge
) -> AllowanceAdmission:
    values = charge.values()
    if (
        type(snapshot.count) is not int
        or not 1 <= snapshot.count <= MAX_ALLOWANCE_COUNT
    ):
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
        snapshot.granted,
        snapshot.usage,
    ):
        if any(
            dimension not in DIMENSIONS
            or type(value) is not int
            or not 0 <= value <= MAX_DB_INTEGER
            for dimension, value in limits.items()
        ):
            raise ValueError("allowance counters or limits are invalid")

    # D10: the task ceiling is the pinned base times the approved count PLUS
    # what the approved execution grants raised - linear growth, bounded by the
    # operator's pinned caps, never by the base itself.
    task_limits: dict[str, int] = {}
    for dimension, base in base_values.items():
        limit = base * snapshot.count + snapshot.granted.get(dimension, 0)
        if limit > MAX_DB_INTEGER:
            raise ValueError(f"task allowance for {dimension} exceeds database bounds")
        task_limits[dimension] = limit

    # Hard request limits are independent and have precedence over both
    # episode and task exhaustion.
    for dimension, amount in values.items():
        hard_cap = snapshot.hard_caps.get(dimension)
        if hard_cap is not None and amount > hard_cap:
            return AllowanceAdmission(False, "hard", dimension)
    for dimension, amount in values.items():
        task_limit = task_limits[dimension]
        task_used = snapshot.consumed.get(dimension, 0) + snapshot.reserved.get(
            dimension, 0
        )
        if task_used + amount > task_limit:
            return AllowanceAdmission(False, "task", dimension)
    for dimension, amount in values.items():
        episode_limit = snapshot.episode_limits.get(dimension)
        if episode_limit is None:
            continue
        episode_used = snapshot.episode_used.get(
            dimension, 0
        ) + snapshot.episode_reserved.get(dimension, 0)
        if episode_used + amount > episode_limit:
            return AllowanceAdmission(False, "episode", dimension)
    return AllowanceAdmission(True)


def _json(value: str | None) -> dict:
    result = json.loads(value or "{}")
    if not isinstance(result, dict):
        raise TypeError("task allowance data is corrupt")
    return result


def _hard_cap_carrier(payload: dict) -> dict[str, int]:
    """Validate and return the versioned hard-cap key one base column carries.

    M4 (Task 18F): the durable hard caps ride INSIDE ``task_allowances.base_json``
    as ONE versioned key, so Alembic head stays ``planning046`` - no new column
    and no new revision carries them. The carrier is ledger data, so a value
    that is not a dimension-to-non-negative-integer map fails closed with the
    ledger's own :exc:`ValueError` family rather than being ignored, and an
    absent key honestly means "no durable cap pinned for any dimension" (the
    projection keeps its documented equality stand-in for those rows).
    """
    carried = payload.get(HARD_CAP_CARRIER_KEY, {})
    if not isinstance(carried, dict):
        raise ValueError("persisted hard-cap carrier is corrupt")  # noqa: TRY004
    caps: dict[str, int] = {}
    for dimension, amount in carried.items():
        if (
            dimension not in DIMENSIONS
            or type(amount) is not int
            or not 0 <= amount <= MAX_DB_INTEGER
        ):
            raise ValueError(f"persisted hard-cap carrier for {dimension} is invalid")
        caps[dimension] = amount
    return caps


def carried_hard_caps(row: TaskAllowanceRecord) -> dict[str, int]:
    """The durable hard caps one ledger row pins, dimension by dimension.

    Only pinned dimensions appear: a row that predates the carrier, or a
    dimension the carrier does not name, has NO durable cap, and callers say
    so instead of inventing one. Grants are never part of this map - they raise
    the effective allowance through their own rows, never the pinned cap.
    """
    return _hard_cap_carrier(_json(row.base_json))


def execution_grant_authority(db: Session, task_id: uuid.UUID) -> tuple[int, dict[str, int]]:
    """How many execution grants the ledger holds, and what they raised.

    D10 (Task 6): ONLY ``kind == "execution_continuation"`` rows count. A
    ``repair_cycle`` grant names the cycle it unlocks and carries no execution
    increment, so a combined decision raises the execution ceiling exactly once
    and a repair never expands execution allowance. Open and consumed grants
    both count: a grant disables rather than resets (spec P6), so growth never
    refunds itself.
    """
    rows = db.query(TaskGrantRecord.increments_json).filter_by(
        task_id=task_id, kind="execution_continuation"
    ).all()
    totals: dict[str, int] = {}
    for (increments_json,) in rows:
        increments = json.loads(increments_json)
        if not isinstance(increments, dict):
            raise ValueError("persisted grant increments are corrupt")  # noqa: TRY004
        for dimension, amount in increments.items():
            if dimension not in DIMENSIONS or type(amount) is not int or amount < 0:
                raise ValueError("persisted grant increments are corrupt")
            totals[dimension] = totals.get(dimension, 0) + amount
    return len(rows), totals


def _base_from_json(value: str) -> TaskBaseAllowance:
    """The pinned base, with the versioned hard-cap carrier validated beside it.

    The carrier shares this column, so it is validated here (corrupt ledger
    data refuses with the ledger's own family) and left OUT of the base map:
    the six-dimension base - the value the next charge is evaluated against -
    stays exactly as it was before the carrier landed.
    """
    payload = _json(value)
    _hard_cap_carrier(payload)
    data = {
        key: amount for key, amount in payload.items() if key != HARD_CAP_CARRIER_KEY
    }
    if set(data) != set(DIMENSIONS):
        raise ValueError("persisted base allowance is incomplete")
    for dimension, amount in data.items():
        if type(amount) is not int or not 0 <= amount <= MAX_DB_INTEGER:
            raise ValueError(f"persisted base allowance for {dimension} is invalid")
    return TaskBaseAllowance(**data)


def run_usage_key(run_id: uuid.UUID) -> str:
    """The usage-map key that holds one run's settled work totals.

    Episode limits are per run, so the settled work of a run has to survive
    the settlement that released it. The key is namespaced by the run so one
    task's other member runs never inflate this run's episode usage.
    """
    return f"{RUN_USAGE_PREFIX}{run_id}"


def run_consumed(usage: dict, run_id: uuid.UUID) -> dict[str, int]:
    """The work one run has already settled, keyed by dimension.

    Only the dimension-keyed totals of this run's namespace are returned, so
    the caller reads the same shape ``evaluate_allowance`` validates. A
    persisted namespace that is not a dimension map is corrupt data and fails
    closed instead of silently counting as zero.
    """
    totals = usage.get(run_usage_key(run_id))
    if totals is None:
        return {}
    if not isinstance(totals, dict):
        # The ledger's corrupt-data family is ValueError, so a corrupt
        # namespace fails closed as an unavailable ledger rather than as an
        # unclassified crash.
        raise ValueError("persisted run work usage is corrupt")  # noqa: TRY004
    result: dict[str, int] = {}
    for dimension, amount in totals.items():
        if dimension not in DIMENSIONS or type(amount) is not int or amount < 0:
            raise ValueError("persisted run work usage is corrupt")
        result[dimension] = amount
    return result


def _add_run_usage(usage: dict, run_id: uuid.UUID, charge: dict[str, int]) -> None:
    """Add one settled charge to the run's namespace inside the usage map."""
    key = run_usage_key(run_id)
    totals = usage.get(key)
    if totals is None:
        totals = {}
    elif not isinstance(totals, dict):
        raise ValueError("persisted run work usage is corrupt")
    for dimension, amount in charge.items():
        totals[dimension] = totals.get(dimension, 0) + amount
    usage[key] = totals


def allowance_row(db: Session, task_id: uuid.UUID) -> TaskAllowanceRecord:
    """Get or initialize the shared row without racing first-use inserts."""
    base = TaskBaseAllowance()
    values = {
        "task_id": task_id,
        # D10 (Task 6): the durable carrier is pinned at first use BESIDE the
        # base, inside this one column, so the ledger can never lose a cap an
        # operator pins - but it pins NONE of its own. The pinned base is a
        # starting allowance, not a ceiling: grants move the effective
        # allowance through their own rows, and only an operator-pinned cap in
        # this carrier bounds the linear growth.
        "base_json": json.dumps(
            {**base.__dict__, HARD_CAP_CARRIER_KEY: {}},
            sort_keys=True,
        ),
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


def allowance_snapshot(
    db: Session, *, task_id: uuid.UUID, run: Run
) -> AllowanceSnapshot:
    """The durable ledger as one read-back snapshot: settled, reserved, limits."""
    row = allowance_row(db, task_id)
    _, granted = execution_grant_authority(db, task_id)
    return AllowanceSnapshot(
        base=_base_from_json(row.base_json),
        consumed=_json(row.consumed_json),
        reserved=_json(row.reserved_json),
        count=int(row.count),
        episode_limits=_episode_limits(run),
        episode_used=run_consumed(_json(row.usage_json), run.id),
        episode_reserved=_episode_reservations(db, task_id=task_id, run_id=run.id),
        granted=granted,
    )


def assess_work_admission(
    db: Session,
    *,
    claim: Claim,
    task_id: uuid.UUID,
    charge: WorkCharge,
) -> AllowanceAdmission:
    """Read the ledger's yes/no for one work charge without charging it.

    The repair routing asks the same evaluator ``reserve_task_work`` uses -
    same limits, same precedence - so a refusal it names is the refusal the
    eventual charge would give. Nothing is reserved, consumed, or written.
    """
    run = require_live_claim(db, claim, lock=False)
    task = task_for_run(db, run.id)
    if run.graph_version != 6 or task is None or task.id != task_id:
        raise ValueError("task allowance is unavailable for this run")
    return evaluate_allowance(allowance_snapshot(db, task_id=task_id, run=run), charge)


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
    grants, granted = execution_grant_authority(db, task_id)
    if int(row.count) > 1 + grants:
        raise ValueError(
            "continuation grant authority is not integrated; the persisted "
            "allowance count exceeds the approved grants"
        )
    existing = (
        db.query(TaskWorkReservation)
        .filter_by(task_id=task_id, run_id=run.id, reservation_key=reservation_key)
        .one_or_none()
    )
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
        episode_used=run_consumed(_json(row.usage_json), run.id),
        episode_reserved=_episode_reservations(db, task_id=task_id, run_id=run.id),
        granted=granted,
    )
    admission = evaluate_allowance(snapshot, charge)
    if not admission.allowed:
        raise ValueError(
            f"{admission.blocker}_allowance_exhausted:{admission.dimension}"
        )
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


def dispatch_reservation_key(step_id: str, attempt_ordinal: int, phase: str) -> str:
    """The stable ledger key for one dispatch phase of one step attempt.

    Attempt identity plus phase is the whole key, so replaying a crashed step
    re-charges the same reservation instead of adding a second tally, and each
    of the two dispatch phases a step attempt runs (the model turn, then the
    tool call) owns exactly one immutable charge row.
    """
    if attempt_ordinal < 1:
        raise ValueError("attempt ordinal must count one-based attempts")
    key = f"step:{step_id}:attempt:{attempt_ordinal}:{phase}"
    if not step_id or len(key) > 192:
        raise ValueError("reservation key must be non-empty and at most 192 characters")
    return key


def charge_dispatch_reservation(
    db: Session,
    *,
    claim: Claim,
    task_id: uuid.UUID,
    step_id: str,
    attempt_ordinal: int,
    phase: str,
    charge: WorkCharge,
) -> WorkReservation:
    """Charge one dispatch phase's work before its provider or sandbox call.

    The caller owns the transaction; the charge commits before the call it
    authorizes, so a worker that dies mid-dispatch still shows the work that
    may have run. Replay re-admits the identical key as a replay, never a
    second tally.
    """
    if phase not in DISPATCH_PHASES:
        raise ValueError("dispatch charge phase must be one of the dispatch phases")
    return reserve_task_work(
        db,
        claim=claim,
        task_id=task_id,
        reservation_key=dispatch_reservation_key(step_id, attempt_ordinal, phase),
        charge=charge,
    )


def _finish_dispatch_reservations(
    db: Session,
    *,
    claim: Claim,
    task_id: uuid.UUID,
    step_id: str,
    attempt_ordinal: int,
    consume: bool,
) -> dict[str, int]:
    run = require_live_claim(db, claim, lock=True)
    task = task_for_run(db, run.id)
    if task is None or task.id != task_id or run.graph_version != 6:
        raise ValueError("task allowance is unavailable for this run")
    keys = [
        dispatch_reservation_key(step_id, attempt_ordinal, phase)
        for phase in DISPATCH_PHASES
    ]
    rows = (
        db.query(TaskWorkReservation)
        .filter(
            TaskWorkReservation.task_id == task_id,
            TaskWorkReservation.run_id == run.id,
            TaskWorkReservation.reservation_key.in_(keys),
        )
        .with_for_update()
        .all()
    )
    if not rows:
        # Nothing is reserved for this attempt: the other settlement site
        # already released it, or this attempt never charged anything. The
        # ledger is left exactly as it is.
        return {}
    # The shared allowance row is locked after the reservation rows it
    # accounts for. A charge locks that row first and only reads the
    # reservations, so the two paths queue behind each other instead of
    # deadlocking.
    row = (
        db.query(TaskAllowanceRecord)
        .filter(TaskAllowanceRecord.task_id == task_id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if row is None:
        raise ValueError("task allowance is unavailable for this run")
    require_live_claim_at_db_clock(db, claim)
    consumed = _json(row.consumed_json) if consume else None
    reserved = _json(row.reserved_json)
    usage = _json(row.usage_json) if consume else None
    released: dict[str, int] = {}
    for reservation in rows:
        charge = _json(reservation.charge_json)
        for dimension, amount in charge.items():
            if dimension not in DIMENSIONS or type(amount) is not int or amount < 0:
                raise ValueError("persisted work reservation is corrupt")
            reserved[dimension] = max(0, reserved.get(dimension, 0) - amount)
            released[dimension] = released.get(dimension, 0) + amount
            if consume:
                consumed[dimension] = consumed.get(dimension, 0) + amount
                usage[dimension] = usage.get(dimension, 0) + amount
        # The episode's limits are per run, so the settled work of this run
        # is recorded under the run's namespace in the same transaction that
        # releases the reservation row: the row deletion keeps the settlement
        # exactly-once, and the namespace keeps the episode usage lifetime.
        if consume:
            _add_run_usage(usage, run.id, charge)
        db.delete(reservation)
    if consume:
        row.consumed_json = json.dumps(consumed, sort_keys=True)
        row.usage_json = json.dumps(usage, sort_keys=True)
    row.reserved_json = json.dumps(reserved, sort_keys=True)
    row.revision = int(row.revision) + 1
    db.flush()
    return released


def settle_dispatch_reservations(
    db: Session,
    *,
    claim: Claim,
    task_id: uuid.UUID,
    step_id: str,
    attempt_ordinal: int,
) -> dict[str, int]:
    """Move one step attempt's dispatch charges from reserved to consumed.

    Settlement runs where the attempt's outcome is committed - completion in
    the dispatch node, or a published failure inside the same transaction
    that releases the operation's slot and staging reservations - and it
    releases each reservation row exactly once: the row itself is the
    authority, so a second settlement site finds no row and stays a no-op.
    The same transaction records the settled work under the run's namespace
    in the usage map, so this run's episode usage stays lifetime even though
    the reservation rows are released.
    """
    return _finish_dispatch_reservations(
        db,
        claim=claim,
        task_id=task_id,
        step_id=step_id,
        attempt_ordinal=attempt_ordinal,
        consume=True,
    )


def release_dispatch_reservations(
    db: Session,
    *,
    claim: Claim,
    task_id: uuid.UUID,
    step_id: str,
    attempt_ordinal: int,
) -> dict[str, int]:
    """Release un-started dispatch reservations without consuming allowance."""
    return _finish_dispatch_reservations(
        db,
        claim=claim,
        task_id=task_id,
        step_id=step_id,
        attempt_ordinal=attempt_ordinal,
        consume=False,
    )


def active_deadline(
    now: datetime, *, active_ms: int, base_active_ms: int = 24 * 60 * 60 * 1000
) -> datetime:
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
