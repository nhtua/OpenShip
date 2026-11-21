import json
import uuid
from datetime import datetime
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    field_serializer,
    field_validator,
    model_validator,
)

from ..execution.projections import OperationSummary
from ..providers.configuration import destination_label
from ..providers.errors import SAFE_MESSAGES
from ..runs.tasks.projections import TaskSummary
from ..runs.tasks.v6_projections import TaskSummaryV2
from .models import ProviderAttempt, Run


class TurnSubmitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str = Field(..., min_length=1, max_length=10000)
    client_request_id: str = Field(
        ..., description="UUID generated once per browser send, for idempotency"
    )
    # A browser names a profile and nothing else: no endpoint, no model, no SDK
    # argument. Omitting the profile means the installation's default.
    provider_profile_id: str | None = Field(default=None, max_length=128)
    # Omitted means "the installation's default"; an explicit empty list means
    # fallback disabled. The two are not the same request.
    fallback_profile_ids: list[str] | None = None
    enable_tools: StrictBool = False
    # Server-captured mode and its revision travel together. Omitting both
    # asks admission to capture the account's current preference exactly once.
    agent_mode: Literal["auto", "copilot"] | None = None
    agent_mode_revision: int | None = Field(default=None, ge=1)
    artifact_ids: list[uuid.UUID] = Field(default_factory=list, max_length=20)
    resource_binding_selections: list[uuid.UUID] = Field(
        default_factory=list, max_length=10
    )
    connector_selections: dict[Literal["brave", "tavily", "aws"], uuid.UUID] = Field(
        default_factory=dict, max_length=3
    )

    @field_validator("artifact_ids")
    @classmethod
    def _unique_artifact_ids(cls, value: list[uuid.UUID]) -> list[uuid.UUID]:
        if len(value) != len(set(value)):
            raise ValueError("artifact_ids must be distinct")
        return value

    @field_validator("resource_binding_selections")
    @classmethod
    def _unique_resource_binding_selections(
        cls, value: list[uuid.UUID]
    ) -> list[uuid.UUID]:
        if len(value) != len(set(value)):
            raise ValueError("resource_binding_selections must be distinct")
        return value

    @model_validator(mode="after")
    def _agent_mode_is_paired(self):
        if (self.agent_mode is None) != (self.agent_mode_revision is None):
            raise ValueError(
                "agent_mode and agent_mode_revision must be supplied together"
            )
        return self


class ModelSummary(BaseModel):
    """What a run was pinned to — never a credential or an SDK setting."""

    profile_id: str
    label: str
    adapter: str
    requested_model: str
    serving_context_tokens: int | None = None
    actual_model: str | None = None
    destination_label: str | None = None
    serving_profile_id: str | None = None
    serving_label: str | None = None
    serving_adapter: str | None = None
    serving_destination_label: str | None = None
    fallback_profile_ids: tuple[str, ...] = ()
    recorded: bool = True


class UsageSummary(BaseModel):
    """Provider-reported counts. Missing stays missing; nothing is estimated."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cached_input_tokens: int | None = None
    reasoning_tokens: int | None = None
    source: str | None = None


class ErrorSummary(BaseModel):
    """A normalized failure: a code and fixed copy, never a provider body."""

    code: str
    message: str
    retry_after_seconds: float | None = None


class AttemptSummary(BaseModel):
    """One bounded request a worker made for a run."""

    ordinal: int
    profile_id: str
    adapter: str
    requested_model: str
    actual_model: str | None = None
    destination_label: str | None = None
    outcome: str
    error_code: str | None = None
    usage: UsageSummary | None = None
    started_at: str | None = None
    ended_at: str | None = None


class ConnectorBlockerSummary(BaseModel):
    id: uuid.UUID
    request_id: uuid.UUID
    reason: str
    configuration_digest: str
    expires_at: datetime
    connector_kind: str
    connector_visibility: str
    connector_revision: int
    connector_id: uuid.UUID


class AnalysisResumeSummary(BaseModel):
    output_ids: list[uuid.UUID] = Field(default_factory=list)
    prior_run_id: uuid.UUID | None = None
    retained_error_code: str | None = None


class RunResponse(BaseModel):
    analysis: AnalysisResumeSummary | None = None
    id: uuid.UUID
    conversation_id: uuid.UUID
    status: str
    created_at: datetime
    attempt: int = 0
    kind: str = "chat"
    graph_version: int = 1
    model: ModelSummary | None = None
    usage: UsageSummary | None = None
    error: ErrorSummary | None = None
    provider_attempts: list[AttemptSummary] = Field(default_factory=list)
    operations: list[OperationSummary] = Field(default_factory=list)
    operations_next_cursor: str | None = None
    connector_blocker: ConnectorBlockerSummary | None = None
    # A run read shows the same plan and progress the task events showed.
    # Planning v2 member reads carry the shared schema-2 summary through
    # the one projection; legacy reads keep their schema-1 view unchanged.
    # The schema_version literal discriminates the union, and the v6
    # projection contributes NULL to non-v6 lanes (spec D3, P5).
    task: TaskSummary | TaskSummaryV2 | None = None

    @field_serializer("id")
    def serialize_id(self, value: uuid.UUID) -> str:
        return str(value)

    @field_serializer("conversation_id")
    def serialize_conversation_id(self, value: uuid.UUID) -> str:
        return str(value)

    @field_serializer("created_at")
    def serialize_created_at(self, value: datetime) -> str:
        return value.isoformat()


class RunCancelRequest(BaseModel):
    pass


class ResumeAnalysisRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["last_step", "from_beginning"]
    client_request_id: uuid.UUID


class ResumeChatPythonRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["last_step", "from_beginning"]
    client_request_id: uuid.UUID


class ConnectorResumeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    blocker_id: uuid.UUID
    request_id: uuid.UUID
    expected_configuration_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class ConnectorDismissRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    blocker_id: uuid.UUID


def _served_model(attempts) -> str | None:
    """What the last successful attempt says it actually answered with.

    Missing stays missing: an attempt that did not record one is not evidence
    of a model, and nothing here falls back to the requested name - that is
    the conflation the plan says must not be made.
    """
    for attempt in reversed(tuple(attempts)):
        if attempt.outcome == "succeeded" and attempt.actual_model:
            return attempt.actual_model
    return None


def _serving_attempt(attempts):
    """The successful request that actually served the run, if recorded."""
    return next(
        (
            attempt
            for attempt in reversed(tuple(attempts))
            if attempt.outcome == "succeeded"
        ),
        None,
    )


def _model_projection(snapshot: str | None, attempts=()) -> ModelSummary | None:
    """A run's own pinned configuration, or nothing for a run that predates it."""
    if not snapshot:
        return None
    try:
        config = json.loads(snapshot)
        primary = config["primary"]
        profile_id = primary["id"]
        label = primary["label"]
        adapter = primary["adapter"]
        model = primary["model"]
        endpoint = primary["endpoint"]
        fallbacks = config.get("fallbacks", ())
        profiles = (primary, *fallbacks)
        fallback_ids = tuple(profile["id"] for profile in fallbacks)
        labels = {
            profile["id"]: profile["label"]
            for profile in (primary, *config.get("fallbacks", ()))
        }
    except (json.JSONDecodeError, TypeError, KeyError, ValueError):
        # A snapshot can outlive the schema that wrote it. Its normalized
        # failure remains readable even when its provider metadata does not.
        return None
    serving = _serving_attempt(attempts)
    serving_context_tokens = None
    if serving is not None:
        serving_profile = next(
            (
                profile
                for profile in profiles
                if profile.get("id") == serving.profile_id
            ),
            None,
        )
        capabilities = serving_profile.get("capabilities") if serving_profile else None
        context_tokens = (
            capabilities.get("context_tokens")
            if isinstance(capabilities, dict)
            else None
        )
        if (
            isinstance(context_tokens, int)
            and not isinstance(context_tokens, bool)
            and context_tokens > 0
        ):
            serving_context_tokens = context_tokens
    return ModelSummary(
        profile_id=profile_id,
        label=label,
        adapter=adapter,
        requested_model=model,
        serving_context_tokens=serving_context_tokens,
        # Requested and actual are separate fields on the contract, and they
        # stay separate here: a provider that answered from an alias it was
        # handed would otherwise be indistinguishable from one that answered
        # from the model the operator named.
        actual_model=serving.actual_model
        if serving and serving.actual_model
        else _served_model(attempts),
        destination_label=destination_label(endpoint),
        serving_profile_id=serving.profile_id if serving else None,
        serving_label=labels.get(serving.profile_id, serving.profile_id)
        if serving
        else None,
        serving_adapter=serving.adapter if serving else None,
        serving_destination_label=serving.destination_label if serving else None,
        fallback_profile_ids=fallback_ids,
    )


def _usage_projection(recorded: str | None) -> UsageSummary | None:
    if not recorded:
        return None
    return UsageSummary(**json.loads(recorded))


#: Copy for failures the run itself raised, kept apart from the provider's own
#: copy: a run-level code dressed as a provider failure sends the reader to a
#: component that answered fine, which is what made the QA run unreadable.
_RUN_SAFE_MESSAGES: dict[str, str] = {
    "internal_error": (
        "This run stopped for a reason the runtime could not classify. "
        "Retry the request; if it repeats, report the run's code to the operator."
    ),
    "unsupported_graph_version": (
        "This installation cannot execute the graph version this run recorded. "
        "Update the runtime and resume the run."
    ),
}


def _error_projection(code: str | None) -> ErrorSummary | None:
    if not code:
        return None
    return ErrorSummary(
        code=code,
        message=(
            SAFE_MESSAGES.get(code)
            or _RUN_SAFE_MESSAGES.get(code)
            or "This run stopped for a reason this installation has no copy for."
        ),
    )


def _attempt_projection(attempt: ProviderAttempt) -> AttemptSummary:
    return AttemptSummary(
        ordinal=attempt.ordinal,
        profile_id=attempt.profile_id,
        adapter=attempt.adapter,
        requested_model=attempt.requested_model,
        actual_model=attempt.actual_model,
        destination_label=attempt.destination_label,
        outcome=attempt.outcome,
        error_code=attempt.error_code,
        usage=_usage_projection(attempt.usage),
        started_at=attempt.started_at.isoformat() if attempt.started_at else None,
        ended_at=attempt.ended_at.isoformat() if attempt.ended_at else None,
    )


def project_run_response(
    run: Run, attempts=(), operation_page=None, blocker=None, task=None
) -> RunResponse:
    """The public shape of a run: only what a browser is allowed to see."""
    return RunResponse(
        analysis=analysis_projection(run),
        id=run.id,
        conversation_id=run.conversation_id,
        status=run.status,
        created_at=run.created_at,
        attempt=run.attempt,
        kind=run.kind or "chat",
        graph_version=run.graph_version or 1,
        model=_model_projection(run.model_configuration, attempts),
        usage=_usage_projection(run.usage),
        error=_error_projection(run.error_code),
        provider_attempts=[_attempt_projection(attempt) for attempt in attempts],
        operations=list(operation_page.items) if operation_page else [],
        operations_next_cursor=operation_page.next_cursor if operation_page else None,
        task=task,
        connector_blocker=(
            ConnectorBlockerSummary(
                id=blocker.id,
                request_id=blocker.request_id,
                reason=blocker.reason,
                configuration_digest=blocker.configuration_digest,
                expires_at=blocker.expires_at,
                connector_kind=blocker.connector_kind,
                connector_visibility=blocker.connector_visibility,
                connector_revision=blocker.connector_revision,
                connector_id=blocker.connector_id,
            )
            if blocker is not None
            else None
        ),
    )


def analysis_projection(run: Run) -> AnalysisResumeSummary | None:
    """Only retained result identities, not internal checkpoint or source data."""
    try:
        command = json.loads(run.tool_command_json or "{}")
        if run.kind != "tool" or command["capability"]["id"] != "sandbox_analysis":
            return None
        saved = json.loads(run.analysis_state_json or "{}")
        journey = json.loads(saved.get("journey_json") or "{}")
        return AnalysisResumeSummary(
            output_ids=list(dict.fromkeys(
                [uuid.UUID(item["id"]) for item in journey.get("outputs", [])]
                + [uuid.UUID(item) for item in saved.get("retained_output_ids", [])]
            )),
            prior_run_id=saved.get("prior_run_id"),
            retained_error_code=saved.get("retained_error_code"),
        )
    except (KeyError, TypeError, ValueError):
        return None
