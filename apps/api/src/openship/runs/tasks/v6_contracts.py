"""Strict contracts for conversation-continuous task execution."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, field_validator, model_validator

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
from .v6_projections import TaskSummaryV2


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
    #: The runtime generation this pinned snapshot belongs to, exactly the
    # marker ``runs/sessions/eligibility.py`` assigns. Required with no default:
    # an older graph-6 snapshot predates this runtime, carries no generation,
    # and therefore fails to validate here instead of being admitted and
    # guessed at.
    runtime_generation: Literal["v6-native-1"]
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


class StepOutputRef(FrozenModel):
    """A tagged selector for one producer step's published output alias.

    The plan names a dependency's output by the (step id, alias) pair the
    backend resolves after committed publication - never by a UUID the model
    would have to invent for an output that does not exist yet. Resolution to
    a real artifact identity happens only once the producer's latest attempt
    really succeeded and published that alias.
    """

    step_id: str = Field(pattern=STEP_ID_PATTERN)
    alias: str = Field(min_length=1, max_length=128)


class EvidenceBinding(FrozenModel):
    kind: Literal["artifact", "operation", "message", "step_output"]
    ref: UUID | None = None
    selector: StepOutputRef | None = None
    expected_sha256: str | None = Field(default=None, pattern=SHA256_PATTERN)

    @model_validator(mode="after")
    def _tagged_evidence(self) -> EvidenceBinding:
        if self.kind == "step_output":
            if self.selector is None or self.ref is not None:
                raise ValueError(
                    "a step_output binding names a selector and no artifact identity"
                )
        elif self.selector is not None:
            raise ValueError("only a step_output binding carries a selector")
        elif self.ref is None:
            raise ValueError("an artifact, operation or message binding names its identity")
        return self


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
    predicate: Literal[
        "equal_normalized",
        "contains",
        "set_inclusion",
        "field_match",
        "numeric_agree",
    ] | None = None
    left_path: tuple[str, ...] = Field(default=(), max_length=8)
    right_path: tuple[str, ...] = Field(default=(), max_length=8)
    right_column: str | None = Field(default=None, min_length=1, max_length=128)
    column: str | None = Field(default=None, min_length=1, max_length=128)
    expected_values: tuple[str, ...] = Field(default=(), max_length=64)
    absolute_tolerance: float = Field(default=0.0, ge=0, le=1e15)

    @model_validator(mode="after")
    def _bounded_reviewed_predicate(self) -> SemanticCriterion:
        seen_bindings = {
            (
                binding.kind,
                binding.ref,
                (binding.selector.step_id, binding.selector.alias)
                if binding.selector is not None
                else None,
            )
            for binding in self.evidence_bindings
        }
        if len(seen_bindings) != len(self.evidence_bindings):
            raise ValueError("evidence bindings must be distinct")
        for path in (self.left_path, self.right_path):
            if any(not key or len(key) > 128 for key in path):
                raise ValueError("reviewed JSON paths must name bounded non-empty keys")
        if len(set(self.expected_values)) != len(self.expected_values):
            raise ValueError("expected values must be distinct")
        if self.predicate is None:
            return self
        if self.predicate == "contains":
            if not self.expected_values or not self.left_path:
                raise ValueError("contains needs cited paths and listed values")
        elif self.predicate == "set_inclusion":
            if not self.expected_values or self.column is None:
                raise ValueError("set_inclusion needs a cited CSV column and listed names")
        elif self.predicate == "equal_normalized":
            if not self.left_path or not self.right_path:
                raise ValueError("equal_normalized needs one reviewed path per side")
        elif self.predicate == "field_match":
            if not self.left_path or (not self.right_path and self.right_column is None):
                raise ValueError(
                    "field_match needs a reviewed path or column on each cited artifact"
                )
        elif not self.left_path or not self.right_path:
            raise ValueError("numeric_agree needs one reviewed path per side")
        return self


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


class TaskDecisionCommandV2(FrozenModel):
    """One v6 task-level decision command; identifiers stay strict UUIDs.

    The seven legacy actions keep their v5 meaning at the task level, and the
    five v6 actions name the grant-bearing and stopping shapes. UUIDs parse
    explicitly only at the HTTP boundary (Task 15D); here they are UUID-typed
    fields. ``answer`` carries text only for ``answer`` and ``provide_guidance``,
    the two actions the design admits bounded text on.
    """

    schema_version: Literal[2] = 2
    client_request_id: UUID
    request_id: UUID
    session_id: UUID
    epoch: int = Field(ge=1)
    task_id: UUID
    originating_run_id: UUID
    plan_revision: int = Field(ge=1)
    expected_digest: str = Field(pattern=SHA256_PATTERN)
    allowance_revision: int = Field(ge=1)
    action: Literal[
        "confirm",
        "reject",
        "answer",
        "resume_configuration",
        "abort",
        "repeat_step",
        "continue_next",
        "continue_execution",
        "authorize_repair_cycle",
        "continue_and_repair",
        "stop_task",
        "provide_guidance",
    ]
    answer: str | None = Field(default=None, max_length=10_000)

    @field_validator("answer")
    @classmethod
    def _answer(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("an answer must not be blank")
        return value

    @model_validator(mode="after")
    def _text_only_where_admitted(self) -> TaskDecisionCommandV2:
        if self.action in ("answer", "provide_guidance"):
            if self.answer is None:
                raise ValueError(
                    "answer and provide_guidance commands carry their text"
                )
        elif self.answer is not None:
            raise ValueError("only answer and provide_guidance actions carry text")
        return self


class TaskDecisionRequestV2(FrozenModel):
    """The durable bound request as one frozen projection.

    ``request_id`` is the stable request identity; ``origin_run_id`` names
    the run the request is bound to, so an apply must re-state the same
    origin. ``expected_digest`` covers the task ledger the request was
    allocated against, and ``expires_at`` is the P7 expiry the request
    carries from the moment it opens. D10 (Task 6): the SAME contract names
    all seven waits the surfaces show - the four pre-continuation waits
    (``plan_confirmation``, ``clarification``, ``configuration``,
    ``recovery``) and the three continuation waits - so no second decision
    ledger or schema-1 adapter is introduced, and a wait may carry the
    bounded, safe summary text the person reads.
    """

    schema_version: Literal[2] = 2
    request_id: UUID
    task_id: UUID
    origin_run_id: UUID
    kind: Literal[
        "plan_confirmation",
        "clarification",
        "configuration",
        "recovery",
        "execution_continuation",
        "repair_cycle",
        "combined_continuation",
    ]
    state: Literal["open", "expired", "consumed"]
    plan_revision: int = Field(ge=1)
    expected_digest: str = Field(pattern=SHA256_PATTERN)
    expires_at: datetime
    #: Bounded prompt text the wait shows the person, never a raw transcript
    #: dump or an unredacted provider error.
    prompt: str | None = Field(default=None, max_length=2_000)
    #: Bounded summary of what the ledger says went wrong, for a recovery or
    #: repair wait.
    diagnosis: str | None = Field(default=None, max_length=2_000)


class TaskDecisionBindingV2(FrozenModel):
    """One authenticated snapshot's decision binding for one v6 task (19D).

    ``request`` is the persisted OPEN request row's PUBLIC read - exactly the
    fields the maintained decision command re-states, and its ``expected_digest``
    is that command's binding, never a checkpoint or receipt digest.
    ``session_id``, ``epoch`` and ``allowance_revision`` travel ONLY from the
    row's validated allowlist inside ``request_json`` (``session_id``/
    ``session_epoch``/``allowance_revision``, written by
    ``prepare_continuation_request``): this shape is a read - it mints no
    request, recomputes no authority and copies no other payload field.
    """

    schema_version: Literal[2] = 2
    request: TaskDecisionRequestV2
    session_id: UUID
    epoch: int = Field(ge=1)
    allowance_revision: int = Field(ge=1)


class TaskDecisionResultV2(FrozenModel):
    """The result of applying one v6 command, read back from the ledger.

    ``resuming_run_id`` names the authorized successor run when the action
    grants one (Task 15D records it; allocation never does), and ``grant_id``
    names the continuation grant for ``continue_and_repair`` per the P2
    note - the repair grant is read from the grant ledger via the task.
    ``allowance_revision`` is the ledger revision after grant minting, never
    a client-supplied number.
    """

    schema_version: Literal[2] = 2
    request_id: UUID
    task_id: UUID
    originating_run_id: UUID
    resuming_run_id: UUID | None = None
    grant_id: UUID | None = None
    allowance_revision: int = Field(ge=1)
    task: TaskSummaryV2


class PlannedInput(FrozenModel):
    """One backend-derived input binding a step declares on the plan.

    ``binding_id`` is a stable identity the server derives (never model-
    supplied), so a replay re-derives the same binding. A ``step_output``
    binding names a producer's alias through a :class:`StepOutputRef` and
    carries no artifact ``ref`` until the backend resolves it; an ``artifact``
    binding names an admitted upload directly with its expected digest.
    """

    binding_id: UUID
    kind: Literal["step_output", "artifact", "message"]
    ref: UUID | None = None
    selector: StepOutputRef | None = None
    expected_sha256: str | None = Field(default=None, pattern=SHA256_PATTERN)

    @model_validator(mode="after")
    def _tagged_binding(self) -> PlannedInput:
        if self.kind == "step_output":
            if self.selector is None or self.ref is not None:
                raise ValueError(
                    "a step_output binding names a selector and no artifact identity"
                )
        elif self.selector is not None:
            raise ValueError("only a step_output binding carries a selector")
        if self.kind in ("artifact", "message") and self.ref is None:
            raise ValueError("an artifact or message binding names its identity")
        return self


class TaskStepV2(FrozenModel):
    id: str = Field(pattern=STEP_ID_PATTERN)
    title: str = Field(min_length=1, max_length=512)
    intent: str | None = Field(default=None, min_length=1, max_length=1024)
    dependencies: tuple[str, ...] = Field(default=(), max_length=64)
    capability: CapabilityRef | None = None
    profile_id: str | None = Field(default=None, min_length=1, max_length=128)
    input_bindings: tuple[PlannedInput, ...] = Field(default=(), max_length=64)
    output_aliases: tuple[str, ...] = Field(default=(), max_length=16)
    completion_criteria: tuple[CompletionCriterion, ...] = Field(default=(), max_length=16)

    @model_validator(mode="after")
    def _bounded_step(self) -> TaskStepV2:
        if len({binding.binding_id for binding in self.input_bindings}) != len(
            self.input_bindings
        ):
            raise ValueError("input bindings must be unique")
        if len(set(self.output_aliases)) != len(self.output_aliases):
            raise ValueError("output aliases must be unique")
        if self.capability is None and self.profile_id is not None:
            raise ValueError("a result-only step declares no profile")
        return self


class TaskPlanV2(FrozenModel):
    schema_version: Literal[2] = 2
    task_id: UUID | None = None
    revision: int = Field(ge=1)
    goal: str = Field(min_length=1, max_length=10_000)
    summary: str = Field(min_length=1, max_length=2_000)
    constraints: tuple[str, ...] = Field(default=(), max_length=32)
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
            for binding in step.input_bindings:
                if (
                    binding.selector is not None
                    and binding.selector.step_id not in seen
                ):
                    raise ValueError(
                        "a step_output selector must name an earlier producer step"
                    )
            seen.add(step.id)
        return self


def canonical_plan_bytes(plan: TaskPlanV2 | TaskStepV2) -> bytes:
    """The one canonical byte form the writer stores and the verifier hashes.

    A stable, key-sorted, non-ASCII-preserving JSON encoding of the validated
    plan, with no computed digest folded in: the stored row's ``digest`` is the
    SHA-256 of exactly these bytes, and re-validating them yields the same plan,
    so approval, execution and verification all agree on one identity.
    """

    import json

    dumped = plan.model_dump(mode="json")
    if isinstance(plan, TaskStepV2):
        if dumped.get("intent") is None:
            dumped.pop("intent", None)
    elif isinstance(dumped.get("steps"), list):
        for step in dumped["steps"]:
            if isinstance(step, dict) and step.get("intent") is None:
                step.pop("intent", None)
    return json.dumps(
        dumped,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def read_canonical_plan(row) -> TaskPlanV2 | None:
    """The integrity-checked read of one stored plan row's canonical bytes.

    A row only answers when its own ``digest`` is the SHA-256 of exactly the
    ``plan_json`` it carries - matching a row digest to a task digest does not
    establish that either names the stored bytes - and when those bytes
    re-validate as the canonical :class:`TaskPlanV2`. Anything else is not a
    canonical plan row and reads as nothing.
    """

    import hashlib

    if row is None or not isinstance(getattr(row, "plan_json", None), str):
        return None
    if row.digest != hashlib.sha256(row.plan_json.encode("utf-8")).hexdigest():
        return None
    try:
        return TaskPlanV2.model_validate_json(row.plan_json)
    except ValueError:
        return None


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


class TaskStopV6(FrozenModel):
    """One honest task stop, stated in the vocabulary ``TaskProgressV2`` already has.

    A stop carries no success and no uncertainty: the records either prove the
    step or they do not, and the gap that says so is named so the person can
    see what is missing rather than being handed a bare refusal.
    """

    disposition: Literal["blocked", "stopped"]
    reason: Literal[
        "needs_input", "policy", "repair_exhausted", "allowance_exhausted"
    ] | None = None
    step_id: str | None = Field(default=None, pattern=STEP_ID_PATTERN)
    criterion_id: str | None = Field(
        default=None, min_length=1, max_length=64, pattern=STEP_ID_PATTERN
    )
    evidence_refs: tuple[UUID, ...] = Field(default=(), max_length=8)
    message: str = Field(min_length=1, max_length=512)

    @model_validator(mode="after")
    def _names_the_gap(self) -> TaskStopV6:
        if self.criterion_id is not None and self.criterion_id not in self.message:
            raise ValueError("a stop must name the criterion it blocks")
        return self


class SettledFailure(FrozenModel):
    """One failure claim to prove against the durable attempt rows.

    The claim carries the attempt identity and the digest of the report the
    attempt published, but proves nothing by itself: ``select_repair`` reads
    the task's own ``TaskAttemptV2`` rows to decide whether the claim names a
    settled, failure-shaped attempt. A claim for a running or uncertain
    attempt - one that may still be dispatched or may have run - is not a
    settled failure, and nothing here repairs it.
    """

    schema_version: Literal[1] = 1
    attempt_id: UUID
    task_id: UUID
    step_id: str = Field(pattern=STEP_ID_PATTERN)
    ordinal: int = Field(ge=1)
    status: Literal["failed", "interrupted", "uncertain", "running"]
    report_digest: str | None = Field(default=None, pattern=SHA256_PATTERN)


class RepairDisposition(FrozenModel):
    """What the durable records decide about one settled failure.

    ``repair`` names the same logical step whose next attempt would run;
    ``refuse`` reuses a blocker kind and limiting dimension an ``evaluate_allowance``
    outcome already named, and says it in the open. Neither action dispatches,
    charges, or records anything.
    """

    schema_version: Literal[1] = 1
    action: Literal[
        "repair",
        "revise",
        "needs_input",
        "repair_exhausted",
        "repeated_failure_pair",
        "allowance_wait",
        "blocked",
        "uncertain",
        "refuse",
    ]
    step_id: str | None = Field(default=None, pattern=STEP_ID_PATTERN)
    next_ordinal: int | None = Field(default=None, ge=1)
    reason: Literal[
        "allowance_exhausted",
        "repair_exhausted",
        "repeated_failure_pair",
        "needs_input",
        "uncertain",
        "policy",
        "material_revision",
        "expanded_scope",
    ] | None = None
    blocker: Literal["task", "episode", "hard"] | None = None
    dimension: str | None = Field(default=None, min_length=1, max_length=64)
    message: str = Field(min_length=1, max_length=512)

    @model_validator(mode="after")
    def _refusal_names_the_blocker(self) -> RepairDisposition:
        if self.action == "refuse":
            if self.blocker is None or self.dimension is None:
                raise ValueError(
                    "an allowance refusal must reuse the blocker kind and limiting dimension "
                    "the allowance evaluation already named"
                )
            if self.dimension not in self.message:
                raise ValueError("a refusal must name the limiting dimension it hit")
        elif self.action == "repair":
            if self.step_id is None or self.next_ordinal is None:
                raise ValueError("a repair disposition names the step and the next attempt ordinal")
            if self.blocker is not None or self.reason is not None:
                raise ValueError("an admissible repair carries no blocker or refusal reason")
        elif (
            self.action == "allowance_wait"
            and self.dimension is not None
            and self.dimension not in self.message
        ):
            raise ValueError("an allowance wait must name the limiting dimension it hit")
        return self


def _first_required_criterion(step: TaskStepV2) -> str | None:
    """The criterion that makes that step's completion mean anything at all."""
    for criterion in step.completion_criteria:
        if criterion.required:
            return criterion.criterion_id
    return step.completion_criteria[0].criterion_id if step.completion_criteria else None


def completion_stop_v6(
    *,
    plan: TaskPlanV2,
    step_id: str,
    report: VerificationReportV2 | None = None,
    verified_step_ids: tuple[str, ...] = (),
) -> TaskStopV6 | None:
    """Map one v6 verdict onto the task's stop vocabulary, or allow completion.

    ``verified_step_ids`` names the plan steps whose own report passed; a
    settled attempt is not one of them, so a dependency that only ran its
    operation cannot stand in for a verified dependency path. ``None`` is
    returned only when the task may complete: this step's report passed, every
    plan step is verified - so every required criterion passed - and every
    dependency of every step is verified with it. Every refusal reuses an
    existing ``TaskProgressV2`` kind, never ``uncertain``, and names the one
    criterion that blocks. Nothing here dispatches or charges anything.
    """
    current = next((step for step in plan.steps if step.id == step_id), None)
    if current is None or (report is not None and report.step_id != step_id):
        raise ValueError("the plan and the report must name the step being gated")
    if report is None:
        return TaskStopV6(
            disposition="blocked",
            reason="needs_input",
            step_id=step_id,
            message=(
                f"Step {step_id} carries no verdict yet, so completion has "
                "nothing to gate on."
            ),
        )
    if report.status != "passed":
        blocking = next(
            (
                outcome
                for outcome in report.outcomes
                if outcome.status == "failed"
            ),
            None,
        )
        if blocking is None:
            blocking = next(
                (
                    outcome
                    for outcome in report.outcomes
                    if outcome.status == "needs_input"
                ),
                None,
            )
        if blocking is None:
            criterion = _first_required_criterion(current)
            return TaskStopV6(
                disposition="blocked",
                reason="needs_input",
                step_id=step_id,
                criterion_id=criterion,
                message=(
                    f"Step {step_id} cannot complete: criterion {criterion} "
                    "carries no verdict the records could resolve."
                    if criterion is not None
                    else f"Step {step_id} declares no criterion that could verify it."
                )[:512],
            )
        return TaskStopV6(
            disposition="blocked",
            reason=(
                "needs_input" if blocking.status == "needs_input" else None
            ),
            step_id=step_id,
            criterion_id=blocking.criterion_id,
            evidence_refs=blocking.evidence_refs[:8],
            message=(
                f"Step {step_id} cannot complete: criterion {blocking.criterion_id} "
                f"is {blocking.status} against the records"
                + (f" ({blocking.explanation[:180]})" if blocking.explanation else "")
            )[:512],
        )

    verified = set(verified_step_ids) | {step_id}
    for step in plan.steps:
        if step.id in verified:
            continue
        criterion = _first_required_criterion(step)
        return TaskStopV6(
            disposition="blocked",
            reason="needs_input",
            step_id=step.id,
            criterion_id=criterion,
            message=(
                f"Step {step.id} is not verified yet: criterion {criterion} "
                "has no passing verdict, so the task cannot complete."
                if criterion is not None
                else f"Step {step.id} declares no criterion that could verify it."
            )[:512],
        )
    for step in plan.steps:
        for dependency in step.dependencies:
            if dependency not in verified:
                criterion = _first_required_criterion(step)
                return TaskStopV6(
                    disposition="blocked",
                    reason="needs_input",
                    step_id=step.id,
                    criterion_id=criterion,
                    message=(
                        f"Step {step.id} waits on step {dependency}: criterion "
                        f"{criterion} needs that dependency path verified, and a "
                        "settled operation is not a verified dependency."
                    )[:512],
                )
    return None
