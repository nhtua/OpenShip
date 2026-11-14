"""Durable source-series contracts for later, gated Python repair integration."""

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


class SourceVersion(Base):
    """Immutable mapping from one task-step version to its ready source artifact."""

    __tablename__ = "python_source_versions"

    id = Column(PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    series_id = Column(PGUUID(as_uuid=True), nullable=False)
    task_id = Column(
        PGUUID(as_uuid=True), ForeignKey("task_records.id", ondelete="CASCADE"), nullable=False
    )
    step_id = Column(String(64), nullable=False)
    version = Column(Integer, nullable=False)
    artifact_id = Column(PGUUID(as_uuid=True), nullable=False)
    artifact_sha256 = Column(String(64), nullable=False)
    artifact_size_bytes = Column(Integer, nullable=False)
    artifact_media_type = Column(String(127), nullable=False)
    parent_source_id = Column(
        PGUUID(as_uuid=True), ForeignKey("python_source_versions.id", ondelete="RESTRICT"),
        nullable=True,
    )
    originating_operation_id = Column(
        PGUUID(as_uuid=True), ForeignKey("tool_operations.id", ondelete="RESTRICT"), nullable=False
    )
    reason_digest = Column(String(64), nullable=False)

    __table_args__ = (
        ForeignKeyConstraint(
            ["artifact_id", "artifact_sha256"],
            ["artifacts.id", "artifacts.sha256"],
            ondelete="RESTRICT",
            name="fk_python_source_versions_exact_artifact",
        ),
        UniqueConstraint(
            "task_id", "step_id", "version",
            name="uq_python_source_versions_task_step_version",
        ),
        UniqueConstraint(
            "originating_operation_id", name="uq_python_source_versions_operation"
        ),
        CheckConstraint("version >= 1", name="ck_python_source_versions_version"),
        CheckConstraint("artifact_size_bytes >= 0", name="ck_python_source_versions_size"),
        CheckConstraint("length(artifact_sha256) = 64", name="ck_python_source_versions_digest"),
        CheckConstraint("length(reason_digest) = 64", name="ck_python_source_versions_reason_digest"),
        Index("ix_python_source_versions_series", "series_id", "version"),
    )


_SERIES_NAMESPACE = uuid.UUID("84803903-0644-4282-8b7f-4881fbc48c88")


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
    """Persist source lineage after the existing operation-scoped artifact capture.

    This records evidence only. It does not authorize source selection, create an
    attempt, or dispatch a sandbox command; those remain separately gated.
    """
    from ..artifacts.models import Artifact
    from ..execution.admission import require_live_claim
    from ..execution.models import ToolOperation
    from ..runs.tasks.models import TaskRecord, TaskRunBinding
    from .python_tool import capture_python_source

    if (
        not step_id
        or len(step_id) > 64
        or re.fullmatch(r"[A-Za-z0-9_-]+", step_id) is None
        or not source
        or len(source) > 256 * 1024
        or re.fullmatch(r"[0-9a-f]{64}", reason_digest) is None
    ):
        raise ValueError("invalid source version input")

    # Use the established fenced, immutable artifact reserve/stage/publish path.
    artifact = capture_python_source(context, claim, operation_id, source)
    digest = hashlib.sha256(source).hexdigest()
    series_id = uuid.uuid5(_SERIES_NAMESPACE, f"{task_id}:{step_id}")
    with context.session_factory() as db:
        run = require_live_claim(db, claim, lock=True)
        task = db.query(TaskRecord).filter(TaskRecord.id == task_id).with_for_update().first()
        binding = db.query(TaskRunBinding).filter_by(task_id=task_id, run_id=run.id).first()
        if (
            task is None
            or task.graph_version != 6
            or (task.run_id != run.id and binding is None)
            or task.project_id != run.project_id
            or task.conversation_id != run.conversation_id
        ):
            raise ValueError("source task is not bound to the live run")
        operation = db.query(ToolOperation).filter_by(
            id=operation_id,
            run_id=run.id,
            capability_id="python_execute",
            status="running",
        ).first()
        if operation is None:
            raise ValueError("source operation is not active")
        existing = db.query(SourceVersion).filter_by(
            originating_operation_id=operation_id
        ).first()
        if existing is not None:
            if (
                existing.task_id != task_id
                or existing.step_id != step_id
                or existing.artifact_sha256 != digest
                or existing.artifact_id != artifact.id
                or existing.parent_source_id != parent_source_id
                or existing.reason_digest != reason_digest
            ):
                raise ValueError("operation replay conflicts with saved source version")
            return SourceVersionRef(
                series_id=existing.series_id,
                version=existing.version,
                artifact=artifact,
                parent_source_id=existing.parent_source_id,
                originating_operation_id=operation_id,
                reason_digest=existing.reason_digest,
            )

        parent = None
        if parent_source_id is not None:
            parent = db.query(SourceVersion).filter_by(
                id=parent_source_id, task_id=task_id, step_id=step_id, series_id=series_id
            ).first()
            if parent is None:
                raise ValueError("parent source is outside this task-step series")
        latest = db.query(SourceVersion).filter_by(
            task_id=task_id, step_id=step_id, series_id=series_id
        ).order_by(SourceVersion.version.desc()).first()
        version = 1 if latest is None else latest.version + 1
        artifact_row = db.query(Artifact).filter(
            Artifact.id == artifact.id,
            Artifact.project_id == run.project_id,
            Artifact.conversation_id == run.conversation_id,
            Artifact.status == "ready",
            Artifact.sha256 == digest,
            Artifact.size_bytes == len(source),
        ).with_for_update().first()
        if artifact_row is None:
            raise ValueError("captured source artifact is not ready in this scope")
        artifact_row.display_name = f"{step_id}_v{version}.py"
        row = SourceVersion(
            series_id=series_id,
            task_id=task_id,
            step_id=step_id,
            version=version,
            artifact_id=artifact.id,
            artifact_sha256=artifact.sha256,
            artifact_size_bytes=artifact.size_bytes,
            artifact_media_type=artifact.media_type,
            parent_source_id=parent.id if parent is not None else None,
            originating_operation_id=operation_id,
            reason_digest=reason_digest,
        )
        db.add(row)
        db.flush()
        db.commit()
        return SourceVersionRef(
            series_id=series_id,
            version=version,
            artifact=artifact,
            parent_source_id=row.parent_source_id,
            originating_operation_id=operation_id,
            reason_digest=reason_digest,
        )
