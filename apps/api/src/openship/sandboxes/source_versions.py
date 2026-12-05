"""Durable source-series contracts for gated Python repair integration."""

import hashlib
import re
import uuid
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import (
    CheckConstraint,
    Column,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PGUUID

from ..artifacts.contracts import ArtifactRef
from ..auth.models import Base


class SourceVersionRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    series_id: UUID
    version: int = Field(ge=1)
    artifact: ArtifactRef
    parent_source_id: UUID | None
    originating_operation_id: UUID
    reason_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_id: UUID | None = None


class SourceSeries(Base):
    """Immutable one-to-one identity between a task step and its source series."""

    __tablename__ = "python_source_series"

    series_id = Column(PGUUID(as_uuid=True), primary_key=True)
    task_id = Column(
        PGUUID(as_uuid=True),
        ForeignKey("task_records.id", ondelete="RESTRICT"),
        nullable=False,
    )
    step_id = Column(String(64), nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "task_id", "step_id", name="uq_python_source_series_task_step"
        ),
        UniqueConstraint(
            "series_id", "task_id", "step_id",
            name="uq_python_source_series_scoped_identity",
        ),
    )


class SourceVersion(Base):
    """Immutable ready source identity, or a private pending capture reservation."""

    __tablename__ = "python_source_versions"

    id = Column(PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    series_id = Column(PGUUID(as_uuid=True), nullable=False)
    task_id = Column(
        PGUUID(as_uuid=True), ForeignKey("task_records.id", ondelete="CASCADE"), nullable=False
    )
    step_id = Column(String(64), nullable=False)
    version = Column(Integer, nullable=False)
    source_sha256 = Column(String(64), nullable=False)
    capture_state = Column(String(16), nullable=False, server_default="capturing")
    artifact_id = Column(PGUUID(as_uuid=True), nullable=True)
    artifact_sha256 = Column(String(64), nullable=True)
    artifact_size_bytes = Column(Integer, nullable=True)
    artifact_media_type = Column(String(127), nullable=True)
    parent_source_id = Column(
        PGUUID(as_uuid=True),
        ForeignKey("python_source_versions.id", ondelete="RESTRICT"),
        nullable=True,
    )
    originating_operation_id = Column(
        PGUUID(as_uuid=True),
        ForeignKey("tool_operations.id", ondelete="RESTRICT"),
        nullable=False,
    )
    reason_digest = Column(String(64), nullable=False)

    __table_args__ = (
        ForeignKeyConstraint(
            [
                "artifact_id",
                "artifact_sha256",
                "artifact_size_bytes",
                "artifact_media_type",
            ],
            [
                "artifacts.id",
                "artifacts.sha256",
                "artifacts.size_bytes",
                "artifacts.media_type",
            ],
            ondelete="RESTRICT",
            name="fk_python_source_versions_exact_artifact",
        ),
        ForeignKeyConstraint(
            ["series_id", "task_id", "step_id"],
            [
                "python_source_series.series_id",
                "python_source_series.task_id",
                "python_source_series.step_id",
            ],
            ondelete="RESTRICT",
            name="fk_python_source_versions_series_identity",
        ),
        UniqueConstraint(
            "task_id",
            "step_id",
            "version",
            name="uq_python_source_versions_task_step_version",
        ),
        UniqueConstraint(
            "series_id", "version", name="uq_python_source_versions_series_version"
        ),
        UniqueConstraint(
            "originating_operation_id", name="uq_python_source_versions_operation"
        ),
        CheckConstraint("version >= 1", name="ck_python_source_versions_version"),
        CheckConstraint(
            "capture_state IN ('capturing', 'ready')",
            name="ck_python_source_versions_capture_state",
        ),
        CheckConstraint(
            "length(source_sha256) = 64",
            name="ck_python_source_versions_source_digest",
        ),
        CheckConstraint(
            "(capture_state = 'capturing' AND artifact_id IS NULL "
            "AND artifact_sha256 IS NULL AND artifact_size_bytes IS NULL "
            "AND artifact_media_type IS NULL) OR "
            "(capture_state = 'ready' AND artifact_id IS NOT NULL "
            "AND artifact_sha256 IS NOT NULL AND artifact_size_bytes IS NOT NULL "
            "AND artifact_size_bytes >= 0 AND artifact_media_type IS NOT NULL "
            "AND source_sha256 = artifact_sha256)",
            name="ck_python_source_versions_artifact_shape",
        ),
        CheckConstraint(
            "artifact_sha256 IS NULL OR length(artifact_sha256) = 64",
            name="ck_python_source_versions_digest",
        ),
        CheckConstraint(
            "length(reason_digest) = 64",
            name="ck_python_source_versions_reason_digest",
        ),
        Index("ix_python_source_versions_series", "series_id", "version"),
    )


_SERIES_NAMESPACE = uuid.UUID("84803903-0644-4282-8b7f-4881fbc48c88")


def _assert_capture_claim_live_at_db_clock(db, claim) -> None:
    """Recheck the locked run/job fence against the database wall clock."""
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        lease_predicate = "job.lease_until > clock_timestamp()"
    elif dialect == "sqlite":
        lease_predicate = "julianday(job.lease_until) > julianday('now')"
    else:
        raise RuntimeError(
            f"database-clock capture fencing is unsupported on {dialect}"
        )
    run_id = claim.run_id if dialect == "postgresql" else claim.run_id.hex
    live = db.execute(
        text(
            "SELECT 1 FROM runs run JOIN run_jobs job ON job.run_id=run.id "
            f"WHERE run.id=:run_id AND run.status='running' "
            "AND run.fence=:fence AND job.fence=:fence "
            f"AND job.owner_id=:worker_id AND {lease_predicate}"
        ),
        {"run_id": run_id, "fence": claim.fence, "worker_id": claim.worker_id},
    ).first()
    if live is None:
        raise ValueError("live run claim expired or changed before source-lineage commit")


def _lock_capture_claim(db, claim):
    """Lock run then job in the shared execution authority order."""
    from ..execution.admission import require_live_claim

    return require_live_claim(db, claim, lock=True)


def capture_source_version(
    context,
    claim,
    *,
    operation_id: UUID,
    task_id: UUID,
    step_id: str,
    source: bytes,
    parent_source_id: UUID | None,
    reason_digest: str,
) -> SourceVersionRef:
    """Capture exactly the source bound to a current validated task call.

    Allocation commits a private pending row before artifact I/O. A retry for
    the same operation reconciles it; pending rows are never returned to callers.
    """
    from ..artifacts.models import Artifact
    from ..capabilities.contracts import canonical_digest
    from ..execution.admission import require_live_claim
    from ..execution.models import ToolOperation
    from ..runs.tasks.contracts import TaskPlan, task_call_bindings_from_json
    from ..runs.tasks.models import (
        TaskDecisionRecord,
        TaskPlanRecord,
        TaskRecord,
        TaskRunBinding,
    )
    from ..runs.tasks.v6_contracts import read_canonical_plan
    from .python_tool import PythonArguments, capture_python_source

    if (
        not step_id
        or len(step_id) > 64
        or re.fullmatch(r"[A-Za-z0-9_-]+", step_id) is None
        or not source
        or len(source) > 256 * 1024
        or re.fullmatch(r"[0-9a-f]{64}", reason_digest) is None
    ):
        raise ValueError("invalid source version input")

    digest = hashlib.sha256(source).hexdigest()

    def validate(db, *, lock_task: bool, lock_operation: bool):
        # Global lock order is run -> job -> task -> operation. These authority
        # locks remain held through the caller's short reservation/final commit.
        run = (
            _lock_capture_claim(db, claim)
            if lock_task or lock_operation
            else require_live_claim(db, claim, lock=False)
        )
        task_query = db.query(TaskRecord).filter_by(id=task_id)
        if lock_task:
            task_query = task_query.with_for_update()
        task = task_query.first()
        task_run = db.query(TaskRunBinding).filter_by(
            task_id=task_id, run_id=run.id
        ).first()
        if (
            task is None
            or task.graph_version != 6
            or (task.run_id != run.id and task_run is None)
            or task.project_id != run.project_id
            or task.conversation_id != run.conversation_id
        ):
            raise ValueError("source task is not bound to the live run")
        operation_query = db.query(ToolOperation).filter_by(
            id=operation_id,
            run_id=run.id,
            project_id=run.project_id,
            conversation_id=run.conversation_id,
            capability_id="python_execute",
            status="running",
        )
        if lock_operation:
            operation_query = operation_query.with_for_update()
        operation = operation_query.first()
        if operation is None:
            raise ValueError("source operation is not active in this run")
        try:
            arguments = PythonArguments.model_validate_json(operation.arguments_json)
            call_bindings = task_call_bindings_from_json(task.call_bindings_json)
            plan_row = db.query(TaskPlanRecord).filter_by(
                task_id=task.id, revision=task.current_revision
            ).one_or_none()
            # The one canonical executable plan: a v6 row is read through the
            # integrity-checked canonical reader, so the row's own ``digest``
            # must be the SHA-256 of exactly the bytes its ``plan_json`` carries.
            # A row from the maintained v5 era keeps its own document and its own
            # ``status``/``digest`` checks for the manual callers that still use
            # that contract; the row's ``status``/``digest`` against the task are
            # required in the check below either way.
            plan = read_canonical_plan(plan_row)
            if plan is None and plan_row is not None:
                legacy = None
                try:
                    legacy = TaskPlan.model_validate_json(plan_row.plan_json)
                except (TypeError, ValueError):
                    legacy = None
                if (
                    legacy is None
                    or legacy.status != "validated"
                    or legacy.digest != plan_row.digest
                ):
                    raise ValueError("operation source/task plan binding is invalid") from None
                plan = legacy
        except (TypeError, ValueError):
            raise ValueError("operation source/task plan binding is invalid") from None
        matching = [
            item
            for item in call_bindings
            if item.logical_call_id == operation.logical_call_id
        ]
        if (
            operation.arguments_digest
            != canonical_digest(arguments.model_dump(mode="json"))
            or arguments.source_id is not None
            or arguments.source is None
            or arguments.source.encode("utf-8") != source
            or plan_row is None
            or plan_row.status != "validated"
            or task.digest != plan_row.digest
            or plan is None
            or plan.revision != task.current_revision
            or step_id not in {step.id for step in plan.steps}
            or len(matching) != 1
            or matching[0].plan_revision != task.current_revision
            or matching[0].step_id != step_id
        ):
            raise ValueError(
                "source bytes or step are not bound to the authorized operation"
            )
        if task.mode == "copilot":
            # The approval this revision needs is a settled plan-confirmation
            # request. A legacy row pinned the plan digest itself as its
            # ``expected_digest``; a v6 (schema 2) request pins its digest over
            # the whole ledger preimage, so the plan it approved is the request's
            # own canonical ``plan.digest`` marker, read from the persisted
            # request payload -- never re-derived here.
            import json

            approved_digests = []
            for row in db.query(TaskDecisionRecord).filter_by(
                task_id=task.id,
                kind="plan_confirmation",
                plan_revision=task.current_revision,
                state="confirmed",
            ).all():
                if row.schema_version != 2:
                    approved_digests.append(row.expected_digest)
                    continue
                try:
                    carried = json.loads(row.request_json)
                except (TypeError, ValueError):
                    continue
                plan = carried.get("plan") if isinstance(carried, dict) else None
                if isinstance(plan, dict) and plan.get("state") == "canonical":
                    approved_digests.append(plan.get("digest"))
            if plan_row.digest not in approved_digests:
                raise ValueError("current Copilot plan has no confirmed approval")
        return run, task

    # Predictable authorization, parent, replay, and byte conflicts fail before
    # any artifact reservation or storage operation.
    with context.session_factory() as db:
        _, task = validate(db, lock_task=False, lock_operation=False)
        persisted_series = db.query(SourceSeries).filter_by(
            task_id=task_id, step_id=step_id
        ).one_or_none()
        series_id = (
            persisted_series.series_id
            if persisted_series is not None
            else uuid.uuid5(_SERIES_NAMESPACE, f"{task_id}:{step_id}")
        )
        existing = db.query(SourceVersion).filter_by(
            originating_operation_id=operation_id
        ).first()
        if existing is not None:
            if (
                existing.task_id != task_id
                or existing.step_id != step_id
                or existing.series_id != series_id
                or existing.source_sha256 != digest
                or existing.parent_source_id != parent_source_id
                or existing.reason_digest != reason_digest
            ):
                raise ValueError("operation replay conflicts with reserved source version")
            if existing.capture_state not in ("capturing", "ready"):
                raise ValueError("source capture state is invalid")
            source_version_id = existing.id
            if existing.capture_state == "capturing":
                latest = db.query(SourceVersion).filter_by(
                    task_id=task_id, step_id=step_id, series_id=series_id
                ).order_by(SourceVersion.version.desc()).first()
                if latest is None or latest.id != existing.id:
                    raise ValueError("pending source reservation is not latest")
        else:
            if db.query(SourceVersion).filter_by(
                task_id=task_id, step_id=step_id, source_sha256=digest
            ).first():
                raise ValueError("identical source requires explicit authorized reuse")
            latest = db.query(SourceVersion).filter_by(
                task_id=task_id, step_id=step_id, series_id=series_id
            ).order_by(SourceVersion.version.desc()).first()
            if latest is None:
                if parent_source_id is not None:
                    raise ValueError("first source version cannot name a parent")
                next_version = 1
            else:
                if latest.capture_state != "ready":
                    raise ValueError("prior source capture requires reconciliation")
                if parent_source_id != latest.id:
                    raise ValueError("source parent must be the latest same-step version")
                next_version = latest.version + 1
            source_version_id = None

    # Serialize version allocation with task row locks, then release all locks
    # before the existing artifact reserve/stage/publish path is entered.
    if source_version_id is None:
        with context.session_factory() as db:
            _, task = validate(db, lock_task=True, lock_operation=True)
            existing = db.query(SourceVersion).filter_by(
                originating_operation_id=operation_id
            ).with_for_update().first()
            if existing is None:
                latest = db.query(SourceVersion).filter_by(
                    task_id=task_id, step_id=step_id, series_id=series_id
                ).order_by(SourceVersion.version.desc()).first()
                expected_version = latest.version + 1 if latest else 1
                if expected_version != next_version or (
                    latest is not None and latest.capture_state != "ready"
                ):
                    raise ValueError("source series changed during version allocation")
                series_row = db.query(SourceSeries).filter_by(
                    task_id=task_id, step_id=step_id
                ).first()
                if series_row is None:
                    db.add(
                        SourceSeries(
                            series_id=series_id,
                            task_id=task_id,
                            step_id=step_id,
                        )
                    )
                    db.flush()
                elif series_row.series_id != series_id:
                    raise ValueError("source series mapping changed during allocation")
                row = SourceVersion(
                    series_id=series_id,
                    task_id=task_id,
                    step_id=step_id,
                    version=next_version,
                    source_sha256=digest,
                    capture_state="capturing",
                    parent_source_id=parent_source_id,
                    originating_operation_id=operation_id,
                    reason_digest=reason_digest,
                )
                db.add(row)
                db.flush()
                source_version_id = row.id
            else:
                if (
                    existing.task_id != task_id
                    or existing.step_id != step_id
                    or existing.source_sha256 != digest
                    or existing.parent_source_id != parent_source_id
                    or existing.reason_digest != reason_digest
                ):
                    raise ValueError("operation replay conflicts with source reservation")
                source_version_id = existing.id
            db.flush()
            _assert_capture_claim_live_at_db_clock(db, claim)
            db.commit()

    # Storage calls occur after allocation transactions have closed. If the
    # process dies after file publication, retry verifies the operation-keyed
    # ready artifact and finalizes this same pending row.
    artifact = capture_python_source(context, claim, operation_id, source)

    with context.session_factory() as db:
        run, task = validate(db, lock_task=True, lock_operation=True)
        row = db.query(SourceVersion).filter_by(
            id=source_version_id,
            originating_operation_id=operation_id,
        ).with_for_update().first()
        if (
            row is None
            or row.task_id != task.id
            or row.step_id != step_id
            or row.series_id != series_id
            or row.source_sha256 != digest
        ):
            raise ValueError("source reservation changed during artifact capture")
        if row.capture_state == "ready":
            if (
                row.artifact_id != artifact.id
                or row.artifact_sha256 != artifact.sha256
                or row.artifact_size_bytes != artifact.size_bytes
                or row.artifact_media_type != artifact.media_type
            ):
                raise ValueError("operation replay conflicts with ready source reference")
            db.flush()
            _assert_capture_claim_live_at_db_clock(db, claim)
            db.commit()
            return _ready_reference(row)
        if row.capture_state != "capturing":
            raise ValueError("source capture state is invalid")
        if row.parent_source_id is not None and db.query(SourceVersion).filter_by(
            id=row.parent_source_id,
            task_id=task.id,
            step_id=step_id,
            series_id=series_id,
            capture_state="ready",
        ).first() is None:
            raise ValueError("source parent is outside the ready same-step series")
        artifact_row = db.query(Artifact).filter_by(
            id=artifact.id,
            project_id=run.project_id,
            conversation_id=run.conversation_id,
            status="ready",
            sha256=digest,
            size_bytes=len(source),
            media_type=artifact.media_type,
        ).first()
        if artifact_row is None:
            raise ValueError("captured source artifact is not ready in this scope")
        artifact_row.display_name = f"{step_id}_v{row.version}.py"
        row.artifact_id = artifact.id
        row.artifact_sha256 = artifact.sha256
        row.artifact_size_bytes = artifact.size_bytes
        row.artifact_media_type = artifact.media_type
        row.capture_state = "ready"
        db.flush()
        _assert_capture_claim_live_at_db_clock(db, claim)
        db.commit()
        return _ready_reference(row)


def _ready_reference(row: SourceVersion) -> SourceVersionRef:
    if (
        row.capture_state != "ready"
        or row.artifact_id is None
        or row.artifact_sha256 is None
        or row.artifact_size_bytes is None
        or row.artifact_media_type is None
    ):
        raise ValueError("source version is not ready")
    return SourceVersionRef(
        series_id=row.series_id,
        version=row.version,
        artifact=ArtifactRef(
            id=row.artifact_id,
            sha256=row.artifact_sha256,
            size_bytes=row.artifact_size_bytes,
            media_type=row.artifact_media_type,
        ),
        parent_source_id=row.parent_source_id,
        originating_operation_id=row.originating_operation_id,
        reason_digest=row.reason_digest,
        source_id=row.id,
    )
