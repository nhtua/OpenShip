"""SQLAlchemy records for durable task plans, attempts and decisions.

These tables are an index over the existing run, operation and artifact
ledgers; committed operation and artifact rows remain authoritative for
execution outcomes. Task rows only bind the logical plan identity to those
records and never copy their payloads.

Task 6 declares the decision tables so later tasks can build on the same
migration, but this module performs no decision transition.
"""

from __future__ import annotations

import uuid

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID

from ...auth.models import Base

TASK_STATUSES = (
    "unknown",
    "planned",
    "running",
    "waiting",
    "verification_pending",
    "completed",
    "blocked",
    "failed",
    "cancelled",
)
PLAN_STATUSES = ("proposed", "validated")
ATTEMPT_STATUSES = ("running", "succeeded", "failed", "interrupted", "uncertain")
DECISION_KINDS = ("plan_confirmation", "clarification", "configuration", "recovery")
DECISION_STATES = ("open", "confirmed", "rejected", "answered", "expired", "cancelled")
DECISION_ACTIONS = (
    "confirm",
    "reject",
    "answer",
    "resume_configuration",
    "abort",
    "repeat_step",
    "continue_next",
)
V6_DECISION_KINDS = ("execution_continuation", "repair_cycle", "combined_continuation")
V6_DECISION_ACTIONS = (
    "continue_execution",
    "authorize_repair_cycle",
    "continue_and_repair",
    "stop_task",
    "provide_guidance",
)
GRANT_KINDS = ("execution_continuation", "repair_cycle")
GRANT_STATES = ("open", "consumed")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(value) for value in values)})"


class TaskRecord(Base):
    """One durable task projection for one v5 root run."""

    __tablename__ = "task_records"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id = Column(
        UUID(as_uuid=True),
        ForeignKey("runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    project_id = Column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
    )
    conversation_id = Column(
        UUID(as_uuid=True),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    initiator_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    scope = Column(String(16), nullable=False, server_default="conversation")
    mode = Column(String(16), nullable=False, server_default="copilot")
    graph_version = Column(Integer, nullable=False, server_default="5")
    current_revision = Column(Integer, nullable=False, server_default="1")
    status = Column(String(32), nullable=False, server_default="unknown")
    digest = Column(String(64), nullable=True)
    fence = Column(Integer, nullable=False, server_default="0")
    context_json = Column(Text, nullable=False, server_default="{}")
    counters_json = Column(Text, nullable=False, server_default="{}")
    accepted_evidence_json = Column(Text, nullable=False, server_default="[]")
    verified_outputs_json = Column(Text, nullable=False, server_default="[]")
    verified_steps_json = Column(Text, nullable=False, server_default="[]")
    skipped_steps_json = Column(Text, nullable=False, server_default="[]")
    call_bindings_json = Column(Text, nullable=False, server_default="[]")
    last_disposition = Column(String(24), nullable=False, server_default="none")
    active_ms = Column(BigInteger, nullable=False, server_default="0")
    active_started_at = Column(DateTime(timezone=True), nullable=True)
    active_deadline_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint("run_id", name="uq_task_records_run_id"),
        CheckConstraint(
            "graph_version IN (5, 6)", name="ck_task_records_graph_version"
        ),
        CheckConstraint("current_revision >= 0", name="ck_task_records_revision"),
        CheckConstraint("fence >= 0", name="ck_task_records_fence"),
        CheckConstraint("active_ms >= 0", name="ck_task_records_active_ms"),
        CheckConstraint(
            "scope IN ('conversation', 'project')",
            name="ck_task_records_scope",
        ),
        CheckConstraint("mode IN ('auto', 'copilot')", name="ck_task_records_mode"),
        CheckConstraint(_in("status", TASK_STATUSES), name="ck_task_records_status"),
        CheckConstraint(
            _in(
                "last_disposition",
                (
                    "none",
                    "known_failure",
                    "material_revision",
                    "uncertain",
                    "denied",
                    "policy_revoked",
                    "budget_exhausted",
                ),
            ),
            name="ck_task_records_last_disposition",
        ),
        Index("ix_task_records_project_id", "project_id"),
        Index("ix_task_records_conversation_id", "conversation_id"),
        Index("ix_task_records_status", "status"),
    )


class TaskPlanRecord(Base):
    """An immutable reviewed plan revision for a task."""

    __tablename__ = "task_plans"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    task_id = Column(
        UUID(as_uuid=True),
        ForeignKey("task_records.id", ondelete="CASCADE"),
        nullable=False,
    )
    run_id = Column(
        UUID(as_uuid=True),
        ForeignKey("runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    revision = Column(Integer, nullable=False)
    digest = Column(String(64), nullable=False)
    status = Column(String(16), nullable=False, server_default="validated")
    plan_json = Column(Text, nullable=False)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint("run_id", "revision", name="uq_task_plans_run_revision"),
        UniqueConstraint("task_id", "revision", name="uq_task_plans_task_revision"),
        CheckConstraint("revision >= 1", name="ck_task_plans_revision"),
        CheckConstraint(_in("status", PLAN_STATUSES), name="ck_task_plans_status"),
        Index("ix_task_plans_task_id", "task_id"),
    )


class TaskStepAttempt(Base):
    """One logical step attempt bound to one committed tool operation."""

    __tablename__ = "task_step_attempts"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    task_id = Column(
        UUID(as_uuid=True),
        ForeignKey("task_records.id", ondelete="CASCADE"),
        nullable=False,
    )
    run_id = Column(
        UUID(as_uuid=True),
        ForeignKey("runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    plan_revision = Column(Integer, nullable=False)
    step_id = Column(String(64), nullable=False)
    ordinal = Column(Integer, nullable=False)
    graph_version = Column(Integer, nullable=False, server_default="5")
    cycle_id = Column(UUID(as_uuid=True), nullable=True)
    cycle_ordinal = Column(Integer, nullable=True)
    status = Column(String(16), nullable=False)
    operation_id = Column(
        UUID(as_uuid=True),
        ForeignKey("tool_operations.id", ondelete="RESTRICT"),
        nullable=False,
    )
    input_digest = Column(String(64), nullable=True)
    result_digest = Column(String(64), nullable=True)
    source_version_id = Column(
        UUID(as_uuid=True),
        ForeignKey("python_source_versions.id", ondelete="RESTRICT"),
        nullable=True,
    )
    diagnostic_artifact_id = Column(
        UUID(as_uuid=True),
        ForeignKey("artifacts.id", ondelete="RESTRICT"),
        nullable=True,
    )
    diagnostic_digest = Column(String(64), nullable=True)
    evidence_json = Column(Text, nullable=False, server_default="[]")
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    finished_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "run_id",
            "step_id",
            "ordinal",
            name="uq_task_step_attempts_run_step_ordinal",
        ),
        UniqueConstraint(
            "run_id",
            "operation_id",
            name="uq_task_step_attempts_run_operation",
        ),
        CheckConstraint("plan_revision >= 1", name="ck_task_step_attempts_revision"),
        CheckConstraint(
            "(graph_version = 5 AND ordinal BETWEEN 1 AND 3) OR "
            "(graph_version = 6 AND ordinal >= 1)",
            name="ck_task_step_attempts_ordinal",
        ),
        CheckConstraint(
            "graph_version IN (5, 6)", name="ck_task_step_attempts_graph_version"
        ),
        CheckConstraint(
            "(cycle_id IS NULL AND cycle_ordinal IS NULL) OR "
            "(cycle_id IS NOT NULL AND cycle_ordinal >= 1)",
            name="ck_task_step_attempts_cycle",
        ),
        UniqueConstraint(
            "task_id",
            "step_id",
            "ordinal",
            name="uq_task_step_attempts_task_step_ordinal",
        ),
        CheckConstraint(
            _in("status", ATTEMPT_STATUSES), name="ck_task_step_attempts_status"
        ),
        Index("ix_task_step_attempts_task_id", "task_id"),
        Index("ix_task_step_attempts_run_id", "run_id"),
        Index("ix_task_step_attempts_operation_id", "operation_id"),
    )


class TaskDecisionRecord(Base):
    """One exact durable decision request; identity is stable across replays."""

    __tablename__ = "task_decisions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    task_id = Column(
        UUID(as_uuid=True),
        ForeignKey("task_records.id", ondelete="CASCADE"),
        nullable=False,
    )
    run_id = Column(
        UUID(as_uuid=True),
        ForeignKey("runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    request_id = Column(UUID(as_uuid=True), nullable=False)
    kind = Column(String(24), nullable=False)
    plan_revision = Column(Integer, nullable=False)
    expected_digest = Column(String(64), nullable=False)
    state = Column(String(16), nullable=False, server_default="open")
    request_json = Column(Text, nullable=False, server_default="{}")
    actor_id = Column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    expires_at = Column(DateTime(timezone=True), nullable=False)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    resolved_at = Column(DateTime(timezone=True), nullable=True)
    schema_version = Column(Integer, nullable=True, server_default="1")
    resuming_run_id = Column(
        UUID(as_uuid=True),
        ForeignKey("runs.id", ondelete="SET NULL"),
        nullable=True,
    )

    __table_args__ = (
        UniqueConstraint("run_id", "request_id", name="uq_task_decisions_run_request"),
        CheckConstraint(
            "plan_revision >= 0 AND (kind NOT IN ('plan_confirmation', 'recovery') OR plan_revision >= 1)",
            name="ck_task_decisions_revision",
        ),
        CheckConstraint(
            _in("kind", DECISION_KINDS)
            + " OR (schema_version = 2 AND "
            + _in("kind", V6_DECISION_KINDS)
            + ")",
            name="ck_task_decisions_kind",
        ),
        CheckConstraint(_in("state", DECISION_STATES), name="ck_task_decisions_state"),
        CheckConstraint(
            "resuming_run_id IS NULL OR schema_version = 2",
            name="ck_task_decisions_resuming_run",
        ),
        Index("ix_task_decisions_task_id", "task_id"),
        Index("ix_task_decisions_run_id", "run_id"),
        Index(
            "uq_task_decisions_open_run",
            "run_id",
            unique=True,
            postgresql_where=text("state = 'open'"),
            sqlite_where=text("state = 'open'"),
        ),
        Index(
            "uq_task_decisions_open_task",
            "task_id",
            unique=True,
            postgresql_where=text("state = 'open' AND schema_version = 2"),
            sqlite_where=text("state = 'open' AND schema_version = 2"),
        ),
    )


class TaskDecisionCommandRecord(Base):
    """One exact decision command and the result it produced.

    This is the durable idempotency ledger, distinct from the public API
    ``TaskDecisionCommand`` contract: it also records the outcome so a lost
    response can replay the same result without consuming the request twice.
    """

    __tablename__ = "task_decision_commands"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    task_id = Column(
        UUID(as_uuid=True),
        ForeignKey("task_records.id", ondelete="CASCADE"),
        nullable=False,
    )
    run_id = Column(
        UUID(as_uuid=True),
        ForeignKey("runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    decision_id = Column(
        UUID(as_uuid=True),
        ForeignKey("task_decisions.id", ondelete="CASCADE"),
        nullable=False,
    )
    client_request_id = Column(UUID(as_uuid=True), nullable=False)
    request_id = Column(UUID(as_uuid=True), nullable=False)
    action = Column(String(24), nullable=False)
    plan_revision = Column(Integer, nullable=False)
    expected_digest = Column(String(64), nullable=False)
    answer = Column(Text, nullable=True)
    result_json = Column(Text, nullable=False, server_default="{}")
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    schema_version = Column(Integer, nullable=True, server_default="1")

    __table_args__ = (
        UniqueConstraint(
            "run_id",
            "client_request_id",
            name="uq_task_decision_commands_run_client_request",
        ),
        CheckConstraint(
            _in("action", DECISION_ACTIONS)
            + " OR (schema_version = 2 AND "
            + _in("action", V6_DECISION_ACTIONS)
            + ")",
            name="ck_task_decision_commands_action",
        ),
        CheckConstraint(
            "plan_revision >= 0", name="ck_task_decision_commands_revision"
        ),
        Index("ix_task_decision_commands_task_id", "task_id"),
        Index("ix_task_decision_commands_decision_id", "decision_id"),
    )


class TaskGrantRecord(Base):
    """One explicit, server-minted grant consumed from a bound v6 decision.

    The pinned per-dimension increments are carried only in ``increments_json``;
    no numeric allowance column exists so no client field can request one.
    """

    __tablename__ = "task_grants"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    task_id = Column(
        UUID(as_uuid=True),
        ForeignKey("task_records.id", ondelete="CASCADE"),
        nullable=False,
    )
    origin_run_id = Column(
        UUID(as_uuid=True),
        ForeignKey("runs.id", ondelete="SET NULL"),
        nullable=False,
    )
    decision_id = Column(
        UUID(as_uuid=True),
        ForeignKey("task_decisions.id", ondelete="CASCADE"),
        nullable=False,
    )
    kind = Column(String(24), nullable=False)
    cycle_ordinal = Column(Integer, nullable=True)
    increments_json = Column(Text, nullable=False, server_default="{}")
    allowance_revision = Column(Integer, nullable=False)
    state = Column(String(16), nullable=False, server_default="open")
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    consumed_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "task_id",
            "decision_id",
            "kind",
            name="uq_task_grants_task_decision_kind",
        ),
        Index(
            "uq_task_grants_repair_cycle",
            "task_id",
            "cycle_ordinal",
            unique=True,
            postgresql_where=text(
                "kind = 'repair_cycle' AND cycle_ordinal IS NOT NULL"
            ),
            sqlite_where=text("kind = 'repair_cycle' AND cycle_ordinal IS NOT NULL"),
        ),
        CheckConstraint(_in("kind", GRANT_KINDS), name="ck_task_grants_kind"),
        CheckConstraint(_in("state", GRANT_STATES), name="ck_task_grants_state"),
    )


class TaskRunBinding(Base):
    """A run that continues a durable v6 task without changing its origin."""

    __tablename__ = "task_run_bindings"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    task_id = Column(
        UUID(as_uuid=True),
        ForeignKey("task_records.id", ondelete="CASCADE"),
        nullable=False,
    )
    run_id = Column(
        UUID(as_uuid=True),
        ForeignKey("runs.id", ondelete="CASCADE"),
        nullable=False,
    )
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint("task_id", "run_id", name="uq_task_run_bindings_task_run"),
        UniqueConstraint("run_id", name="uq_task_run_bindings_run"),
        Index("ix_task_run_bindings_task_id", "task_id"),
    )


class TaskInputBinding(Base):
    """An immutable reference to an exact artifact revision used by a task."""

    __tablename__ = "task_input_bindings"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    task_id = Column(
        UUID(as_uuid=True),
        ForeignKey("task_records.id", ondelete="CASCADE"),
        nullable=False,
    )
    plan_revision = Column(Integer, nullable=False)
    plan_id = Column(
        UUID(as_uuid=True),
        ForeignKey("task_plans.id", ondelete="RESTRICT"),
        nullable=True,
    )
    plan_digest = Column(String(64), nullable=True)
    session_id = Column(
        UUID(as_uuid=True),
        ForeignKey("conversation_sessions.id", ondelete="RESTRICT"),
        nullable=True,
    )
    session_epoch = Column(Integer, nullable=True)
    step_id = Column(String(64), nullable=False)
    artifact_id = Column(UUID(as_uuid=True), nullable=False)
    producer_run_id = Column(
        UUID(as_uuid=True), ForeignKey("runs.id", ondelete="SET NULL"), nullable=True
    )
    producer_run_required = Column(Boolean, nullable=True)
    purpose = Column(String(64), nullable=False)
    artifact_sha256 = Column(String(64), nullable=False)
    artifact_size_bytes = Column(Integer, nullable=True)
    artifact_media_type = Column(String(127), nullable=True)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    @property
    def artifact(self):
        """Complete persisted artifact identity; old rows remain explicitly incomplete."""
        if self.producer_run_id is None:
            return None
        cached = self.__dict__.get("_artifact_ref")
        if cached is not None and (
            cached.id == self.artifact_id
            and cached.sha256 == self.artifact_sha256
            and cached.size_bytes == self.artifact_size_bytes
            and cached.media_type == self.artifact_media_type
        ):
            return cached
        if self.artifact_size_bytes is None or self.artifact_media_type is None:
            return None
        from ...artifacts.contracts import ArtifactRef

        return ArtifactRef(
            id=self.artifact_id,
            sha256=self.artifact_sha256,
            size_bytes=self.artifact_size_bytes,
            media_type=self.artifact_media_type,
        )

    @artifact.setter
    def artifact(self, value) -> None:
        self.__dict__["_artifact_ref"] = value

    __table_args__ = (
        ForeignKeyConstraint(
            ["artifact_id", "artifact_sha256"],
            ["artifacts.id", "artifacts.sha256"],
            ondelete="RESTRICT",
            name="fk_task_input_bindings_exact_artifact",
        ),
        UniqueConstraint(
            "task_id",
            "plan_revision",
            "step_id",
            "artifact_id",
            "purpose",
            name="uq_task_input_bindings_identity",
        ),
        CheckConstraint("plan_revision >= 1", name="ck_task_input_bindings_revision"),
        CheckConstraint(
            "(plan_id IS NULL AND plan_digest IS NULL AND session_id IS NULL "
            "AND session_epoch IS NULL) OR "
            "(plan_id IS NOT NULL AND plan_digest IS NOT NULL AND session_id IS NOT NULL "
            "AND session_epoch IS NOT NULL AND session_epoch >= 1)",
            name="ck_task_input_bindings_authority_shape",
        ),
        Index("ix_task_input_bindings_task_id", "task_id"),
    )


class TaskRepairCycle(Base):
    """A bounded attempt cycle with its pinned total and optional grant."""

    __tablename__ = "task_repair_cycles"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    task_id = Column(
        UUID(as_uuid=True),
        ForeignKey("task_records.id", ondelete="CASCADE"),
        nullable=False,
    )
    ordinal = Column(Integer, nullable=False)
    total_attempts = Column(Integer, nullable=False)
    grant_id = Column(UUID(as_uuid=True), nullable=True)
    status = Column(String(24), nullable=False)
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "task_id", "ordinal", name="uq_task_repair_cycles_task_ordinal"
        ),
        CheckConstraint("ordinal >= 1", name="ck_task_repair_cycles_ordinal"),
        CheckConstraint(
            "total_attempts >= 1", name="ck_task_repair_cycles_total_attempts"
        ),
        CheckConstraint(
            "ordinal = 1 OR grant_id IS NOT NULL",
            name="ck_task_repair_cycles_grant",
        ),
    )
