"""Read-only task summary contracts and the shared durable projection.

The frozen contracts stay byte-stable; ``project_task_summary_v2`` is the ONE
DB→contract function every public surface must call (spec D3): it composes the
existing ``TaskSummaryV2`` only from durable 046 records (task row, plan+attempt
counts, run-lineage bindings, decision ledger, allowance ledger) through
maintained accessors. It never reads client-supplied payload fields and never
adds an error family: an unknown or non-v6 ``task_id`` simply projects ``None``.

Projection decisions, pinned by ``tests/test_planning_v2_public_api.py``:

* ``disposition`` reuses the maintained ``TASK_DISPOSITION`` vocabulary - run
  status is never consulted (a succeeded run over a partially verified task
  stays ``partial``; verification lands only via the durable step record).
* ``pending_decision_id`` is the task's OPEN schema-2 decision request's PUBLIC
  ``request_id`` (no ``request_json`` payload ever crosses the boundary).
* ``source_links`` are the current revision's ``TaskInputBinding`` artifact ids;
  ``report_links`` are the current revision's attempt diagnostic artifact ids -
  both already-public link references.
* ``verified_outputs`` come only from the durable ``verified_outputs_json``
  written by the maintained verification writers.
* ``hard_cap`` reports the DURABLE carried cap: the versioned key inside
  ``task_allowances.base_json`` written by the maintained first-use door
  (M4 landed by Task 18F - no new column, Alembic head stays ``planning046``),
  read through the ledger's own accessor. A dimension the carrier does not
  name keeps the documented equality stand-in, so pre-carrier rows stay
  byte-compatible; grants raise ``effective_limit`` only, never the carried
  cap.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from pydantic import Field
from sqlalchemy.orm import Session

from ...artifacts.contracts import ArtifactRef
from ...capabilities.contracts import FrozenModel

if TYPE_CHECKING:
    # Annotation-only: the binding contract lives in ``v6_contracts``, which
    # imports THIS module at its top level - a runtime import here would
    # close the cycle, so the read keeps its function-local import and the
    # signature just names the shape.
    from .v6_contracts import TaskDecisionBindingV2


class AllowanceLine(FrozenModel):
    dimension: str = Field(min_length=1, max_length=64)
    consumed: int = Field(ge=0)
    reserved: int = Field(ge=0)
    effective_limit: int = Field(ge=0)
    hard_cap: int = Field(ge=0)


class TaskSummaryV2(FrozenModel):
    schema_version: Literal[2] = 2
    task_id: UUID
    origin_run_id: UUID
    current_run_id: UUID
    plan_revision: int = Field(ge=1)
    disposition: Literal["pending", "verified", "partial", "blocked", "stopped"]
    step_count: int = Field(ge=0)
    attempt_count: int = Field(ge=0)
    cycle_count: int = Field(ge=0)
    source_links: tuple[str, ...] = ()
    report_links: tuple[str, ...] = ()
    verified_outputs: tuple[ArtifactRef, ...] = ()
    allowance_lines: tuple[AllowanceLine, ...] = ()
    pending_decision_id: UUID | None = None


def project_task_summary_v2(db: Session, *, task_id: UUID) -> TaskSummaryV2 | None:
    """The ONE durable read for the public task surface (spec D3, P3 pins here).

    Returns ``None`` for an unknown or non-v6 ``task_id`` - the plain call-site
    handling, no new error family. Disposition is the durable task status mapped
    through the maintained ``TASK_DISPOSITION`` vocabulary, so a succeeded run
    never implies a verified task, and counts come from the committed ledger
    rows only (plan current revision, step attempts, repair cycles).
    """
    from .allowances import DIMENSIONS, TaskAllowanceRecord, carried_hard_caps
    from .models import (
        TaskDecisionRecord,
        TaskGrantRecord,
        TaskInputBinding,
        TaskPlanRecord,
        TaskRecord,
        TaskRepairCycle,
        TaskRunBinding,
        TaskStepAttempt,
    )
    from .v6_contracts import parse_canonical_plan
    from .v6_decisions import TASK_DISPOSITION

    task = db.get(TaskRecord, task_id)
    if task is None or task.graph_version != 6:
        return None
    current_revision = int(task.current_revision)

    plan_row = (
        db.query(TaskPlanRecord)
        .filter_by(task_id=task.id, revision=current_revision)
        .one_or_none()
    )
    step_count = (
        len(parse_canonical_plan(plan_row.plan_json).steps)
        if plan_row is not None
        else 0
    )
    bound = (
        db.query(TaskRunBinding.created_at, TaskRunBinding.run_id)
        .filter_by(task_id=task.id)
        .all()
    )
    current_run_id = max(bound, key=lambda entry: entry[0])[1] if bound else task.run_id

    source_links = tuple(
        str(artifact_id)
        for (artifact_id,) in db.query(TaskInputBinding.artifact_id)
        .filter_by(task_id=task.id, plan_revision=current_revision)
        .order_by(TaskInputBinding.created_at, TaskInputBinding.artifact_id)
        .all()
    )
    report_links = tuple(
        str(diagnostic_artifact_id)
        for (diagnostic_artifact_id,) in db.query(
            TaskStepAttempt.diagnostic_artifact_id
        )
        .filter_by(
            task_id=task.id,
            plan_revision=current_revision,
        )
        .filter(TaskStepAttempt.diagnostic_artifact_id.is_not(None))
        .order_by(
            TaskStepAttempt.created_at,
            TaskStepAttempt.diagnostic_artifact_id,
        )
        .all()
    )

    verified_outputs = []
    for item in _decoded_list(task.verified_outputs_json):
        if (
            not isinstance(item, dict)
            or item.get("sha256") is None
            or item.get("size_bytes") is None
            or item.get("media_type") is None
        ):
            continue
        try:
            verified_outputs.append(
                ArtifactRef(
                    id=_as_uuid(item.get("id")),
                    sha256=item["sha256"],
                    size_bytes=item["size_bytes"],
                    media_type=item["media_type"],
                )
            )
        except ValueError:
            continue

    allowance_row = (
        db.query(TaskAllowanceRecord).filter_by(task_id=task.id).one_or_none()
    )
    allowance_lines = ()
    if allowance_row is not None:
        base = _decoded_map(allowance_row.base_json)
        consumed = _decoded_map(allowance_row.consumed_json)
        reserved = _decoded_map(allowance_row.reserved_json)
        granted: dict[str, int] = {}
        for (increments_json,) in (
            db.query(TaskGrantRecord.increments_json).filter_by(task_id=task.id).all()
        ):
            increments = _decoded_map(increments_json)
            for dimension, amount in increments.items():
                granted[dimension] = granted.get(dimension, 0) + amount
        count = int(allowance_row.count)
        # M4 (Task 18F, landed with the pin flip in ``tests/``): ``hard_cap`` is
        # the DURABLE carried cap - the versioned key inside this same column,
        # read through the ledger's own accessor, so a grant can only ever raise
        # ``effective_limit``. A dimension the carrier does not name (a row
        # written before the carrier existed, or a partial carry) has no durable
        # cap to report and keeps the documented equality stand-in: this read is
        # read-only and byte-compatible, so the stand-in stays honestly labelled
        # rather than dressed up as a pinned ceiling.
        carried = carried_hard_caps(allowance_row)
        lines: list[AllowanceLine] = []
        for dimension in DIMENSIONS:
            effective = base.get(dimension, 0) * count + granted.get(dimension, 0)
            lines.append(
                AllowanceLine(
                    dimension=dimension,
                    consumed=consumed.get(dimension, 0),
                    reserved=reserved.get(dimension, 0),
                    effective_limit=effective,
                    hard_cap=carried.get(dimension, effective),
                )
            )
        allowance_lines = tuple(lines)

    # 17A-3 (O5 carried seam): the pending-decision read tolerates the
    # ledger's multiplicity instead of trusting singularity - a singular
    # ``.one_or_none()`` here would surface SQLAlchemy's leaky
    # ``MultipleResultsFound`` as a 500 if a corrupt lane ever persisted
    # two OPEN schema-2 rows. ``uq_task_decisions_open_task`` refuses that
    # seed today, so this guard is defensive hardening on the same pattern
    # the delivery hook already carries (MIN-1's ``.all()`` + coded
    # multiplicity refusal): the read renders NO id rather than an
    # arbitrary one, reusing the maintained code family with no seventh
    # code. The function-local import keeps this read-only module's top
    # level free of the decision family.
    from .v6_decisions import TaskDecisionError

    open_rows = (
        db.query(TaskDecisionRecord)
        .filter_by(task_id=task.id, state="open")
        .filter(TaskDecisionRecord.schema_version == 2)
        .all()
    )
    if len(open_rows) > 1:
        raise TaskDecisionError(
            "policy_change_before_claim",
            "the ledger records several open decisions for this task",
        )
    open_request = open_rows[0] if open_rows else None

    return TaskSummaryV2(
        schema_version=2,
        task_id=task.id,
        origin_run_id=task.run_id,
        current_run_id=current_run_id,
        plan_revision=current_revision,
        disposition=TASK_DISPOSITION[str(task.status)],
        step_count=step_count,
        attempt_count=db.query(TaskStepAttempt).filter_by(task_id=task.id).count(),
        cycle_count=db.query(TaskRepairCycle).filter_by(task_id=task.id).count(),
        source_links=source_links,
        report_links=report_links,
        verified_outputs=tuple(verified_outputs),
        allowance_lines=allowance_lines,
        pending_decision_id=(
            open_request.request_id if open_request is not None else None
        ),
    )


def project_task_decision_binding_v2(db: Session, *, task_id: UUID) -> TaskDecisionBindingV2 | None:
    """The ONE durable read of a task's OPEN v6 decision binding (19D).

    Returns ``None`` for an unknown or non-v6 ``task_id`` and for a task
    without an OPEN schema-2 request row - the same plain call-site
    handling as ``project_task_summary_v2``, no new error family. The
    OPEN read tolerates the ledger's multiplicity exactly like the
    pending-decision field above: the conditional unique
    (``uq_task_decisions_open_task``) keeps the set singular, and the
    maintained coded refusal stands as defensive hardening.

    The request is composed ONLY from the row's own columns; the session
    identity fields come ONLY from the validated allowlist keys inside
    ``request_json`` (``session_id``/``session_epoch``/``allowance_revision``
    written by the maintained allocation door). Nothing is re-allocated or
    recomputed on read, no other payload field crosses, and a row whose
    allowlist is absent, partial or un-decodable - or whose public columns
    fail the contracts - projects NO binding at all: fail closed, never a
    partial render and never a leak of the raw payload.
    """
    from pydantic import ValidationError

    from .models import TaskDecisionRecord, TaskRecord
    from .v6_contracts import TaskDecisionBindingV2, TaskDecisionRequestV2
    from .v6_decisions import TaskDecisionError

    task = db.get(TaskRecord, task_id)
    if task is None or task.graph_version != 6:
        return None
    open_rows = (
        db.query(TaskDecisionRecord)
        .filter_by(task_id=task.id, state="open")
        .filter(TaskDecisionRecord.schema_version == 2)
        .all()
    )
    if len(open_rows) > 1:
        raise TaskDecisionError(
            "policy_change_before_claim",
            "the ledger records several open decisions for this task",
        )
    if not open_rows:
        return None
    row = open_rows[0]
    try:
        payload = json.loads(row.request_json or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    epoch = payload.get("session_epoch")
    allowance_revision = payload.get("allowance_revision")
    if type(epoch) is not int or type(allowance_revision) is not int:
        return None
    raw_prompt = payload.get("prompt")
    raw_diagnosis = payload.get("diagnosis")
    prompt = raw_prompt.strip() if isinstance(raw_prompt, str) and raw_prompt.strip() else None
    diagnosis = (
        raw_diagnosis.strip()
        if isinstance(raw_diagnosis, str) and raw_diagnosis.strip()
        else None
    )
    try:
        return TaskDecisionBindingV2(
            request=TaskDecisionRequestV2(
                schema_version=row.schema_version,
                request_id=row.request_id,
                task_id=task.id,
                origin_run_id=row.run_id,
                kind=row.kind,
                state=row.state,
                plan_revision=row.plan_revision,
                expected_digest=row.expected_digest,
                expires_at=row.expires_at,
                prompt=prompt,
                diagnosis=diagnosis,
            ),
            session_id=_as_uuid(payload.get("session_id")),
            epoch=epoch,
            allowance_revision=allowance_revision,
        )
    except (ValidationError, TypeError, ValueError):
        return None


def _decoded_list(value: str | None) -> list:
    try:
        decoded = json.loads(value or "[]")
    except (TypeError, ValueError):
        return []
    return decoded if isinstance(decoded, list) else []


def _decoded_map(value: str | None) -> dict[str, int]:
    try:
        decoded = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    if not isinstance(decoded, dict):
        return {}
    return {
        key: amount
        for key, amount in decoded.items()
        if type(amount) is int and amount >= 0
    }


def _as_uuid(value) -> UUID:
    if isinstance(value, UUID):
        return value
    return UUID(str(value))
