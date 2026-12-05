"""Experimental task-scoped active-time accounting.

These helpers are not production-integrated. Persisted DB wall-clock endpoints
cannot reveal a backward clock adjustment that happened and recovered between
observations, so they do not provide a monotonic-time security guarantee.
Production use remains disabled until a bounded monotonic runtime source and
crash-recovery contract are available.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from ...execution.admission import (
    require_live_claim,
    require_live_claim_at_db_clock,
)
from ..models import Run, RunJob
from ..queue import Claim
from .allowances import (
    MAX_DB_INTEGER,
    _base_from_json,
    active_deadline,
    allowance_row,
    execution_grant_authority,
)
from .v6_contracts import ExecutionConfigV6
from .v6_state import task_for_run


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def elapsed_active_ms(started_at: datetime, ended_at: datetime) -> int:
    """Round charged execution up to a millisecond; never erase backward time."""
    started, ended = _utc(started_at), _utc(ended_at)
    if ended < started:
        raise ValueError("active interval end is before interval start")
    elapsed = ended - started
    milliseconds = (
        elapsed.days * 86_400_000
        + elapsed.seconds * 1000
        + (elapsed.microseconds + 999) // 1000
    )
    if milliseconds > MAX_DB_INTEGER:
        raise ValueError("active interval exceeds database integer bounds")
    return milliseconds


def _database_now(db: Session, fallback: datetime) -> datetime:
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        value = db.execute(select(func.clock_timestamp())).scalar_one()
    elif dialect == "sqlite":
        value = db.execute(
            select(func.strftime("%Y-%m-%d %H:%M:%f", "now"))
        ).scalar_one()
        value = datetime.fromisoformat(value).replace(tzinfo=UTC)
    else:
        raise RuntimeError(f"database-clock active time is unsupported on {dialect}")
    return _utc(value if value is not None else fallback)


def _active_highwater(row) -> int:
    consumed = json.loads(row.consumed_json or "{}")
    persisted = row.active_ms
    observed = consumed.get("active_ms", 0)
    if any(
        type(value) is not int or not 0 <= value <= MAX_DB_INTEGER
        for value in (persisted, observed)
    ):
        raise ValueError("persisted active time is outside database bounds")
    return max(persisted, observed)


def _clear_active_interval(row) -> None:
    row.active_started_at = None
    row.active_deadline_at = None
    row.active_run_id = None
    row.active_fence = None


def _settle_interval(row, *, until: datetime, conservative: bool) -> None:
    if row.active_started_at is None or row.active_deadline_at is None:
        raise ValueError("active interval is incomplete")
    started, deadline, stop = (
        _utc(row.active_started_at),
        _utc(row.active_deadline_at),
        _utc(until),
    )
    if deadline < started:
        raise ValueError("active interval deadline precedes its start")
    stop = deadline if conservative else min(stop, deadline)
    elapsed = elapsed_active_ms(started, stop)
    accumulated = _active_highwater(row) + elapsed
    if accumulated > MAX_DB_INTEGER:
        raise ValueError("active time exceeds database integer bounds")
    row.active_ms = accumulated
    consumed = json.loads(row.consumed_json or "{}")
    observed = consumed.get("active_ms", 0)
    if type(observed) is not int or not 0 <= observed <= MAX_DB_INTEGER:
        raise ValueError("persisted active time is outside database bounds")
    consumed["active_ms"] = max(observed, accumulated)
    row.consumed_json = json.dumps(consumed, sort_keys=True)
    _clear_active_interval(row)


def _row_for_claim(db: Session, claim: Claim, task_id: UUID):
    run = require_live_claim(db, claim, lock=True)
    task = task_for_run(db, run.id)
    if run.graph_version != 6 or task is None or task.id != task_id:
        raise ValueError("task allowance is unavailable for this run")
    row = allowance_row(db, task_id)
    require_live_claim_at_db_clock(db, claim)
    return row, run


def _active_owner_is_live(db: Session, row) -> bool:
    if row.active_run_id is None or row.active_fence is None:
        raise ValueError("active interval owner is incomplete")
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        lease_live = RunJob.lease_until > func.clock_timestamp()
    elif dialect == "sqlite":
        lease_live = func.julianday(RunJob.lease_until) > func.julianday("now")
    else:
        raise RuntimeError(f"database-clock active time is unsupported on {dialect}")
    query = (
        select(Run.status, Run.fence, RunJob.fence, lease_live)
        .join(RunJob, RunJob.run_id == Run.id)
        .where(Run.id == row.active_run_id, RunJob.fence == row.active_fence)
    )
    if dialect == "postgresql":
        query = query.with_for_update(nowait=True, of=(Run, RunJob))
    try:
        owner = db.execute(query).one_or_none()
    except OperationalError as locked:
        raise ValueError(
            "active interval owner is changing; retry after its claim transition"
        ) from locked
    return bool(
        owner is not None
        and owner.status == "running"
        and owner.fence == row.active_fence
        and owner[3]
    )


def _open_active_interval(
    db: Session, *, claim: Claim, task_id: UUID, now: datetime
) -> datetime:
    row, run = _row_for_claim(db, claim, task_id)
    current = _database_now(db, now)
    grants, granted = execution_grant_authority(db, task_id)
    if int(row.count) > 1 + grants:
        raise ValueError(
            "continuation grant authority is not integrated; the persisted "
            "allowance count exceeds the approved grants"
        )
    try:
        execution = ExecutionConfigV6.model_validate_json(
            run.execution_configuration or ""
        )
    except (TypeError, ValueError) as invalid:
        raise ValueError("pinned v6 active episode deadline is unavailable") from invalid
    episode_deadline = execution.episode_limits.active_deadline_at
    if episode_deadline is not None and _utc(episode_deadline) <= current:
        raise ValueError("episode active deadline has expired")
    if row.active_started_at is not None:
        if row.active_run_id == claim.run_id and row.active_fence == claim.fence:
            return _utc(row.active_deadline_at)
        # The task row serializes clock transitions. Do not steal an interval
        # while its recorded run/fence still has a live lease.
        if _active_owner_is_live(db, row):
            raise ValueError("another live run owns the active interval")
        # Recovery is permitted only after the previous run is terminal,
        # replaced by a different fence, missing, or its lease has expired.
        _settle_interval(
            row, until=_utc(row.active_deadline_at), conservative=True
        )
    row.active_ms = _active_highwater(row)
    base_active_ms = (
        _base_from_json(row.base_json).active_ms * int(row.count)
        + granted.get("active_ms", 0)
    )
    if base_active_ms > MAX_DB_INTEGER:
        raise ValueError("active allowance exceeds database integer bounds")
    deadline = active_deadline(
        current,
        active_ms=int(row.active_ms),
        base_active_ms=base_active_ms,
    )
    if deadline <= current:
        # The task's own active allowance has already been spent. The only
        # clock consulted is the owned DB clock and the only elapsed source
        # is the persisted highwater, so this admission is monotonic by
        # construction, and the refusal carries the ledger's task-level
        # marker so callers map it exactly like an exhausted dimension.
        raise ValueError("task_allowance_exhausted:active_ms")
    if episode_deadline is not None:
        deadline = min(
            deadline, _utc(episode_deadline)
        )
    row.active_started_at = current
    row.active_deadline_at = deadline
    row.active_run_id = claim.run_id
    row.active_fence = claim.fence
    db.flush()
    return deadline


def open_active_interval(
    db: Session, *, claim: Claim, task_id: UUID, now: datetime
) -> datetime:
    """Open an interval atomically, rolling back allowance initialization on refusal.

    Callers may catch a refusal and commit unrelated work in their transaction.
    The savepoint ensures that a missing allowance row inserted during admission
    does not survive an expired deadline or any other failed open.
    """
    if db.get_bind().dialect.name == "sqlite":
        if db.in_nested_transaction():
            # SQLite does not expose whether an active DBAPI transaction began
            # with BEGIN or with a top-level SAVEPOINT. Do not risk releasing a
            # caller-owned top-level savepoint and committing outside its outer
            # transaction.
            raise ValueError(
                "active interval opening does not support a caller-owned SQLite savepoint"
            )
        # SQLite legacy transaction mode can leave SELECT-only ORM work without
        # a physical transaction. A first SAVEPOINT is then top-level, and
        # RELEASE commits it beyond the caller's rollback. Start the transaction
        # before begin_nested(); its normal pre-savepoint flush preserves pending
        # caller work in this outer transaction.
        connection = db.connection()
        driver_connection = connection.connection.driver_connection
        if not driver_connection.in_transaction:
            connection.exec_driver_sql("BEGIN")
    with db.begin_nested():
        return _open_active_interval(db, claim=claim, task_id=task_id, now=now)


def close_active_interval(
    db: Session, *, claim: Claim, task_id: UUID, now: datetime
) -> None:
    row, _run = _row_for_claim(db, claim, task_id)
    if row.active_started_at is None or row.active_deadline_at is None:
        return
    if row.active_run_id != claim.run_id or row.active_fence != claim.fence:
        # Recovery close: the interval belongs to a crashed owner, not this
        # claim. Only after its recorded run/fence is no longer live does the
        # recovery settle conservatively ONCE against the interval's stored
        # deadline - the single time source stays the owned-clock rows from
        # 044, so a rolled-back DB clock can neither negate nor lose elapsed
        # time. The settle clears the interval, so any later close charges
        # nothing new.
        if _active_owner_is_live(db, row):
            raise ValueError("active interval belongs to a different claim")
        _settle_interval(row, until=_utc(row.active_deadline_at), conservative=True)
        db.flush()
        return
    current = _database_now(db, now)
    _settle_interval(row, until=current, conservative=False)
    db.flush()
