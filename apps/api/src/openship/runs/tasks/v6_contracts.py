"""Strict contracts for conversation-continuous task execution."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, model_validator

from ...artifacts.contracts import ArtifactRef
from ...capabilities.contracts import (
    SHA256_PATTERN,
    CapabilityRef,
    ConnectorRef,
    ExecutionLimits,
    FrozenModel,
    LoopLimits,
)
from ...sandboxes.profile_schema import ProfileCatalog
from .contracts import STEP_ID_PATTERN, ConversationArtifact, TaskContext


class ConversationEpisodeLimits(FrozenModel):
    max_plan_steps: int = Field(ge=1)
    max_tool_calls: int = Field(ge=1)
    max_model_turns: int = Field(ge=1)
    max_generation_attempts: int = Field(ge=1)
    max_output_tokens: int = Field(ge=1)
    active_deadline_at: datetime | None = None


class ExecutionConfigV6(FrozenModel):
    schema_version: Literal[6] = 6
    graph_version: Literal[6] = 6
    graph_kind: Literal["chat"] = "chat"
    session_id: UUID
    session_epoch: int = Field(ge=1)
    input_frontier: int = Field(ge=0)
    allowed_capabilities: tuple[CapabilityRef, ...] = ()
    selected_artifacts: tuple[ArtifactRef, ...] = ()
    connector_refs: tuple[ConnectorRef, ...] = ()
    credential_binding_refs: tuple[str, ...] = ()
    admitted_context_message_ids: tuple[UUID, ...] = ()
    conversation_artifacts: tuple[ConversationArtifact, ...] = ()
    preferred_search_kind: Literal["brave", "tavily"] | None = None
    aws_read_catalog_digest: str = Field(pattern=SHA256_PATTERN)
    limits: ExecutionLimits = Field(default_factory=ExecutionLimits)
    loop_limits: LoopLimits = Field(default_factory=LoopLimits)
    task_context: TaskContext
    profile_catalog: ProfileCatalog
    profile_catalog_digest: str = Field(pattern=SHA256_PATTERN)
    episode_limits: ConversationEpisodeLimits


class EvidenceBinding(FrozenModel):
    kind: Literal["artifact", "operation", "message"]
    ref: UUID
    expected_sha256: str | None = Field(default=None, pattern=SHA256_PATTERN)


class _CriterionBase(FrozenModel):
    criterion_id: str = Field(min_length=1, max_length=64, pattern=STEP_ID_PATTERN)
    required: bool
    evidence_bindings: tuple[EvidenceBinding, ...] = Field(min_length=1, max_length=16)


class JsonShapeCriterion(_CriterionBase):
    kind: Literal["json_shape"]
    required_keys: tuple[str, ...] = Field(min_length=1, max_length=64)


class RequiredKeysCriterion(_CriterionBase):
    kind: Literal["required_keys"]
    keys: tuple[str, ...] = Field(min_length=1, max_length=64)


class NumericValueCriterion(_CriterionBase):
    kind: Literal["numeric_value"]
    minimum: float | None = Field(default=None, ge=0, le=1e15)
    maximum: float | None = Field(default=None, ge=0, le=1e15)
    json_path: tuple[str, ...] | None = Field(default=None, min_length=1, max_length=8)
    target: float | None = Field(default=None, ge=-1e15, le=1e15)
    csv_operation: Literal["count", "sum", "mean", "min", "max"] | None = None
    csv_column: str | None = Field(default=None, min_length=1, max_length=128)
    csv_artifact_ref: UUID | None = None
    equality_filters: tuple[tuple[str, str], ...] = Field(default=(), max_length=8)
    absolute_tolerance: float = Field(default=0.0, ge=0, le=1e15)

    @model_validator(mode="after")
    def _ordered_bounds(self) -> NumericValueCriterion:
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ValueError("minimum must not exceed maximum")
        if self.csv_operation is None and (
            self.csv_artifact_ref is not None or self.csv_column is not None
        ):
            raise ValueError("csv input requires an explicit count|sum|mean|min|max operation")
        if self.csv_operation is not None and self.csv_column is None:
            raise ValueError("csv computation requires an explicit column")
        if self.csv_artifact_ref not in (
            None,
            *(binding.ref for binding in self.evidence_bindings),
        ):
            raise ValueError("csv artifact reference must name one of the evidence bindings")
        if self.target is not None and self.csv_operation is not None:
            raise ValueError("a criterion selects exactly one reviewed numeric source")
        if len({column for column, _ in self.equality_filters}) != len(self.equality_filters):
            raise ValueError("equality filters must name distinct columns")
        return self


class RowCountCriterion(_CriterionBase):
    kind: Literal["row_count"]
    minimum: int = Field(ge=0, le=1_000_000)
    maximum: int = Field(ge=0, le=1_000_000)

    @model_validator(mode="after")
    def _ordered_bounds(self) -> RowCountCriterion:
        if self.minimum > self.maximum:
            raise ValueError("minimum must not exceed maximum")
        return self


class DateCoverageCriterion(_CriterionBase):
    kind: Literal["date_coverage"]
    start: str = Field(min_length=10, max_length=10, pattern=r"^\d{4}-\d{2}-\d{2}$")
    end: str = Field(min_length=10, max_length=10, pattern=r"^\d{4}-\d{2}-\d{2}$")


class ImageStructureCriterion(_CriterionBase):
    kind: Literal["image_structure"]
    minimum_width: int = Field(ge=1, le=100_000)
    minimum_height: int = Field(ge=1, le=100_000)


class SemanticCriterion(_CriterionBase):
    kind: Literal["semantic"]
    question: str = Field(min_length=1, max_length=512)


CompletionCriterion = Annotated[
    JsonShapeCriterion
    | RequiredKeysCriterion
    | NumericValueCriterion
    | RowCountCriterion
    | DateCoverageCriterion
    | ImageStructureCriterion
    | SemanticCriterion,
    Field(discriminator="kind"),
]


class TaskStepV2(FrozenModel):
    id: str = Field(pattern=STEP_ID_PATTERN)
    title: str = Field(min_length=1, max_length=512)
    dependencies: tuple[str, ...] = Field(default=(), max_length=64)
    completion_criteria: tuple[CompletionCriterion, ...] = Field(default=(), max_length=16)


class TaskPlanV2(FrozenModel):
    schema_version: Literal[2] = 2
    revision: int = Field(ge=1)
    goal: str = Field(min_length=1, max_length=10_000)
    summary: str = Field(min_length=1, max_length=2_000)
    steps: tuple[TaskStepV2, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _valid_step_graph(self) -> TaskPlanV2:
        seen: set[str] = set()
        for step in self.steps:
            if step.id in seen:
                raise ValueError("step identifiers must be unique")
            if len(set(step.dependencies)) != len(step.dependencies):
                raise ValueError("dependencies must be unique")
            if any(dependency not in seen for dependency in step.dependencies):
                raise ValueError("dependencies must refer to earlier steps")
            seen.add(step.id)
        return self


class TaskAttemptV2(FrozenModel):
    schema_version: Literal[2] = 2
    attempt_id: UUID
    task_id: UUID
    run_id: UUID
    plan_revision: int = Field(ge=1)
    step_id: str = Field(pattern=STEP_ID_PATTERN)
    ordinal: int = Field(ge=1)
    cycle_id: UUID
    cycle_ordinal: int = Field(ge=1)
    operation_id: UUID
    status: Literal["running", "succeeded", "failed", "interrupted", "uncertain"]
    input_digest: str | None = Field(default=None, pattern=SHA256_PATTERN)
    result_digest: str | None = Field(default=None, pattern=SHA256_PATTERN)
    evidence_refs: tuple[EvidenceBinding, ...] = Field(default=(), max_length=32)
    started_at: datetime
    completed_at: datetime | None = None


class TaskProgressV2(FrozenModel):
    schema_version: Literal[2] = 2
    task_id: UUID
    origin_run_id: UUID
    current_run_id: UUID
    plan_revision: int = Field(ge=1)
    disposition: Literal["pending", "verified", "partial", "blocked", "stopped"]
    reason: Literal[
        "none", "repair_exhausted", "allowance_exhausted", "uncertain", "policy", "needs_input"
    ] | None = None
    attempts: tuple[TaskAttemptV2, ...] = ()
    verified_step_ids: tuple[str, ...] = ()
    skipped_step_ids: tuple[str, ...] = ()
    pending_decision_id: UUID | None = None


class CriterionOutcomeV2(FrozenModel):
    criterion_id: str = Field(min_length=1, max_length=64, pattern=STEP_ID_PATTERN)
    status: Literal["passed", "failed", "needs_input"]
    explanation: str = Field(default="", max_length=1024)
    evidence_refs: tuple[UUID, ...] = Field(default=(), max_length=16)


class VerificationReportV2(FrozenModel):
    schema_version: Literal[2] = 2
    task_id: UUID
    step_id: str = Field(pattern=STEP_ID_PATTERN)
    plan_revision: int = Field(ge=1)
    status: Literal["passed", "failed", "needs_input"]
    outcomes: tuple[CriterionOutcomeV2, ...] = Field(max_length=16)
    evidence_refs: tuple[UUID, ...] = Field(default=(), max_length=32)
    explanation: str = Field(default="", max_length=2048)

    @model_validator(mode="after")
    def _passed_only_with_all_outcomes(self) -> VerificationReportV2:
        if self.status == "passed" and (
            not self.outcomes
            or any(outcome.status != "passed" for outcome in self.outcomes)
        ):
            raise ValueError("a passing report requires every recorded criterion outcome to pass")
        return self
