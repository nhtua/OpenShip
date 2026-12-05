"""Secret-safe public summaries for durable tool execution records."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from src.openship.artifacts.contracts import ArtifactSummary
from src.openship.artifacts.models import Artifact
from src.openship.capabilities.contracts import ToolFailure
from src.openship.capabilities.definitions import get_tool_definition_by_id

from .models import ToolAttempt


class OperationSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: UUID
    run_id: UUID
    conversation_id: UUID
    logical_call_id: str = Field(max_length=128)
    capability_id: str = Field(max_length=64)
    capability_version: str = Field(max_length=32)
    manifest_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    status: str = Field(max_length=24)
    error_code: str | None = Field(default=None, max_length=64)
    error: ToolFailure | None = None
    query: str | None = Field(default=None, max_length=512)
    profile_id: str | None = Field(default=None, max_length=64)
    result: dict[str, Any] | None = None
    artifacts: tuple[ArtifactSummary, ...] = ()
    attempts: tuple[ToolAttemptSummary, ...] = ()
    created_at: datetime | None = None
    updated_at: datetime | None = None
    finished_at: datetime | None = None
    # Planning v2 adds the evidence a reader asked for to the operation
    # read (parent spec): the durable python report lane through the
    # shared projection, NULL for every other lane. A new nullable key
    # only - every key above it keeps its legacy bytes (P5).
    python_report: PythonReportSummaryV2 | None = None


class ToolAttemptSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: UUID
    operation_id: UUID
    ordinal: int = Field(ge=1)
    fence: int = Field(ge=1)
    dispatch_started_at: datetime | None = None
    finished_at: datetime | None = None
    outcome: str = Field(max_length=24)
    error_code: str | None = Field(default=None, max_length=64)


def operation_summary(operation) -> OperationSummary:
    """Project only safe operation metadata; args, credentials and raw bodies stay private."""
    query = None
    profile_id = None
    try:
        definition = get_tool_definition_by_id(operation.capability_id)
        arguments = definition.validate_arguments(json.loads(operation.arguments_json))
        if definition.query_projector is not None:
            query = definition.query_projector(arguments)
        if operation.capability_id == "python_execute":
            from src.openship.sandboxes.profiles import MANAGED_PROFILE_IDS

            selected = getattr(arguments, "profile_id", None)
            if selected in MANAGED_PROFILE_IDS:
                profile_id = selected
    except (LookupError, TypeError, ValueError, json.JSONDecodeError):
        # Malformed or historical private arguments are not copied into the
        # public read model.
        pass
    return OperationSummary(
        id=operation.id,
        run_id=operation.run_id,
        conversation_id=operation.conversation_id,
        logical_call_id=operation.logical_call_id,
        capability_id=operation.capability_id,
        capability_version=operation.capability_version,
        manifest_digest=operation.manifest_digest,
        status=operation.status,
        error_code=operation.error_code,
        query=query,
        profile_id=profile_id,
        created_at=operation.created_at,
        updated_at=operation.updated_at,
        finished_at=operation.finished_at,
    )


def project_operation(db: Session, operation) -> OperationSummary:
    """Project a durable operation and its published, bounded result."""
    try:
        artifact_ids = tuple(UUID(value) for value in json.loads(operation.output_artifact_ids or "[]"))
    except (TypeError, ValueError, json.JSONDecodeError):
        artifact_ids = ()
    artifacts = ()
    if artifact_ids:
        artifacts = tuple(
            ArtifactSummary(
                id=item.id,
                sha256=item.sha256,
                size_bytes=item.size_bytes,
                media_type=item.media_type,
                conversation_id=item.conversation_id,
                project_id=item.project_id,
                name=item.display_name,
                source=item.source,
                status=item.status,
                created_at=item.created_at,
                mutability=item.mutability,
            )
            for item in db.query(Artifact)
            .filter(Artifact.id.in_(artifact_ids), Artifact.conversation_id == operation.conversation_id)
            .order_by(Artifact.created_at.asc(), Artifact.id.asc())
            .all()
        )

    error = None
    result = None
    status = operation.status
    error_code = operation.error_code
    if operation.status == "succeeded":
        try:
            historical_model = _historical_aws_result_model(operation)
            if historical_model is not None:
                result = historical_model.model_validate_json(
                    operation.result_json
                ).model_dump(mode="json")
            else:
                definition = get_tool_definition_by_id(operation.capability_id)
                result = definition.validate_public_result(
                    json.loads(operation.result_json)
                )
        except (LookupError, TypeError, ValueError):
            from src.openship.execution.publication import _ERROR_MESSAGES

            status = "interrupted"
            error_code = "execution_interrupted"
            error = ToolFailure(
                code="execution_interrupted",
                message=_ERROR_MESSAGES["execution_interrupted"],
            )
    elif operation.status in ("failed", "cancelled", "interrupted"):
        from src.openship.execution.publication import _ERROR_MESSAGES

        code = operation.error_code
        if code not in _ERROR_MESSAGES:
            code = "execution_interrupted"
        message = _ERROR_MESSAGES[code]
        if operation.capability_id == "python_execute" and operation.result_json:
            from src.openship.execution.python_publication import (
                failed_python_publication,
            )

            decoded = failed_python_publication(operation.result_json)
            if decoded is not None:
                result, message = decoded
        error = ToolFailure(code=code, message=message)

    attempts = tuple(
        tool_attempt_summary(attempt)
        for attempt in db.query(ToolAttempt)
        .filter(ToolAttempt.operation_id == operation.id)
        .order_by(ToolAttempt.ordinal.asc())
        .all()
    )
    return OperationSummary(
        **operation_summary(operation).model_dump(
            exclude={
                "error",
                "result",
                "artifacts",
                "attempts",
                "status",
                "error_code",
                "python_report",
            }
        ),
        error=error,
        result=result,
        artifacts=artifacts,
        attempts=attempts,
        status=status,
        error_code=error_code,
        python_report=project_python_report(db, operation),
    )


def _historical_aws_result_model(operation):
    """Keep completed pre-discovery AWS results readable after helper v2."""
    if operation.capability_version != "1.0.0":
        return None
    from src.openship.tools.aws.contracts import (
        AwsBoundInventoryResultV1,
        AwsCheckResultV1,
        AwsS3MetadataResult,
        AwsStorageResult,
    )

    return {
        "aws_check_connection": AwsCheckResultV1,
        "aws_s3_list_bound_buckets": AwsBoundInventoryResultV1,
        "aws_s3_bucket_storage": AwsStorageResult,
        "aws_s3_bucket_metadata": AwsS3MetadataResult,
    }.get(operation.capability_id)


def tool_attempt_summary(attempt) -> ToolAttemptSummary:
    return ToolAttemptSummary(
        id=attempt.id,
        operation_id=attempt.operation_id,
        ordinal=attempt.ordinal,
        fence=attempt.fence,
        dispatch_started_at=attempt.dispatch_started_at,
        finished_at=attempt.finished_at,
        outcome=attempt.outcome,
        error_code=attempt.error_code,
    )


class PythonReportSummaryV2(BaseModel):
    """One durable Python report lane, projected - never stored (spec D5).

    V2 adds the exit word and its completion certainty to the shared lane:
    both name ONLY evidence the durable publication envelopes carry, and the
    validator below makes the certainty word agree with the exit word, so a
    lane without decodable envelope bytes keeps the exit UNKNOWN instead of
    inventing one. ``strict=True`` rejects coercions (string booleans, numeric
    strings) BEFORE that validator can be satisfied through coercion.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal[2] = 2
    report_id: UUID | None = None
    operation_id: UUID
    status: str = Field(max_length=24)
    error_code: str | None = Field(default=None, max_length=64)
    source_links: tuple[str, ...] = ()
    report_links: tuple[str, ...] = ()
    verified: bool = False
    completion_observed: bool = False
    exit_code: int | None = None

    @model_validator(mode="after")
    def certainty_names_evidence(self):
        if self.completion_observed != (self.exit_code is not None):
            raise ValueError("completion certainty and exit word disagree")
        return self


#: ``OperationSummary`` names this contract forward (legacy operation reads
#: keep their field order), so its model is rebuilt once the reference
#: resolves - import-time only, no other model touches it unrebuilt.
OperationSummary.model_rebuild()


def project_python_report(db: Session, operation) -> PythonReportSummaryV2 | None:
    """Project the durable python report lane; anything else is NULL.

    A lane is a succeeded ``python_execute`` operation or a failed one whose
    published result still decodes as the versioned failure envelope the
    maintained publication door writes (``FailedPythonReportV1``). Links are
    the already-public artifact references the durable lane publishes -
    the envelope's source/diagnostic artifacts, the operation's input refs
    and the committed attempt's evidence refs - never argument bodies.
    ``verified`` reads only maintained validated evidence, and the choice for
    an absent record is explicit: a succeeded lane whose ``result_json`` is
    NULL (truly absent - NOT the empty string, which is present bytes) keeps
    the durable verification record's claim (absence never contradicts it),
    but result bytes that ARE present and do not decode as the maintained
    ``PythonResult`` contract contradict it - EMPTY and malformed bytes alike
    project honest unknown (``completion_observed=False``/``exit_code=None``)
    AND ``verified=False``, never a verified public report from corrupt typed
    results. A failed operation NEVER projects ``verified=true``: failed
    reports are evidence, not successful deliverables.

    The V2 exit words name only envelope evidence: a failed lane re-reads
    ``completion_observed`` and ``exit_code`` from the decoded failure
    envelope, a succeeded lane re-reads them from the maintained
    ``PythonResult`` published by the success door, and a lane whose bytes
    do not decode keeps the exit UNKNOWN - never an invented ``exit 0``.
    Corrupt SUCCEED bytes additionally demote ``verified``: present-but-
    contract-invalid result bytes on a succeeded operation project honest
    unknown AND ``verified=False`` (see the rule above), while a lane with
    a NULL ``result_json`` keeps the ledger's claim, because honest absence
    contradicts nothing.
    """
    from src.openship.sandboxes.python_tool import PythonResult

    from ..runs.tasks.models import TaskStepAttempt
    from ..runs.tasks.v6_state import task_for_run
    from .python_publication import FailedPythonReportV1

    if operation.capability_id != "python_execute":
        return None
    envelope = None
    if operation.status == "failed":
        try:
            envelope = FailedPythonReportV1.model_validate_json(
                operation.result_json or ""
            )
        except ValueError:
            return None
        if envelope.error_code != operation.error_code:
            return None
    elif operation.status != "succeeded":
        return None

    completion_observed = False
    exit_code: int | None = None
    success_bytes_valid = False
    if envelope is not None:
        completion_observed = envelope.completion_observed
        exit_code = envelope.exit_code
    else:
        try:
            validated = PythonResult.model_validate_json(operation.result_json or "")
        except ValueError:
            validated = None
        if validated is not None:
            success_bytes_valid = True
            exit_code = validated.exit_code
            completion_observed = exit_code is not None

    attempt = (
        db.query(TaskStepAttempt)
        .filter(TaskStepAttempt.operation_id == operation.id)
        .first()
    )
    if envelope is not None:
        report_id = envelope.diagnostic_artifact_id
    else:
        report_id = attempt.diagnostic_artifact_id if attempt is not None else None

    source_links: list[str] = []
    if envelope is not None:
        source_links.append(str(envelope.source_artifact_id))
    for tokens in (
        _artifact_link_tokens(operation.input_artifact_refs),
        _artifact_link_tokens(attempt.evidence_json) if attempt is not None else (),
    ):
        for token in tokens:
            if token not in source_links:
                source_links.append(token)

    report_links: list[str] = []
    if report_id is not None:
        report_links.append(str(report_id))
    for value in _decoded_list(operation.output_artifact_ids):
        token = _uuid_token(value)
        if token is not None and token not in report_links:
            report_links.append(token)

    verified = False
    if operation.status == "succeeded":
        task = task_for_run(db, operation.run_id)
        if task is not None and attempt is not None:
            verified = attempt.step_id in _decoded_list(task.verified_steps_json)
        # Presence is tested with ``is not None``, NEVER truthiness: an EMPTY
        # STRING is present, contract-invalid JSON (it fails the ``PythonResult``
        # decode above like the malformed bytes do) and must take the same
        # fail-closed path, not fall through as absent.
        if operation.result_json is not None and not success_bytes_valid:
            # Present result bytes that fail the maintained success contract
            # contradict the ledger's claim about this very operation: corrupt
            # evidence never yields a verified public report.
            verified = False

    return PythonReportSummaryV2(
        schema_version=2,
        report_id=report_id,
        operation_id=operation.id,
        status=operation.status,
        error_code=operation.error_code,
        source_links=tuple(source_links),
        report_links=tuple(report_links),
        verified=verified,
        completion_observed=completion_observed,
        exit_code=exit_code,
    )


def append_python_operation_outcome(db: Session, *, operation) -> None:
    """Mint the schema-2 outcome event inside the caller's transaction (P15).

    Emission re-runs the shared ``project_python_report``, so the stored
    payload is the same contract JSON a reload read produces - no parallel
    vocabulary at the event door. The event lands (with its outbox notice)
    only when the caller transaction commits: replay legs return before any
    publication write, refusals raise before it, and rollback unwinds it.

    Only the v6 Planning graph mints (Important 1): this single door reads
    the current-revision ``Run`` row for ``operation.run_id`` and returns
    ZERO events when its maintained ``graph_version`` (``runs/models.py``,
    ``server_default="1"``; the v6 Planning graph carries 6 - the authority
    every maintained v6 gate already checks, e.g. ``runs/worker.py``) is not
    that value. Legacy graph runs publish the same durable Python state with
    their schema-1 events and NO schema-2 outcome. The production
    ``planning_v2_enabled`` flag never decides here - the durable per-run
    version is the gate. The event service and schema classes are imported
    here, not at the module top: ``events.service`` reads operation
    projections, so a top level import would close an import cycle.
    """
    from ..events.schemas import PythonOperationOutcomeEvent
    from ..events.service import append_schema2_event
    from ..runs.models import Run

    run = db.query(Run).filter(Run.id == operation.run_id).first()
    if run is None or run.graph_version != 6:
        return
    projected = project_python_report(db, operation)
    if projected is None:
        return
    append_schema2_event(
        db,
        operation.conversation_id,
        operation.run_id,
        "python.operation_outcome",
        PythonOperationOutcomeEvent(
            schema_version=2,
            operation=projected,
        ),
    )


def _decoded_list(value: str | None) -> list:
    try:
        decoded = json.loads(value or "[]")
    except (TypeError, ValueError):
        return []
    return decoded if isinstance(decoded, list) else []


def _uuid_token(value) -> str | None:
    if isinstance(value, UUID):
        return str(value)
    if not isinstance(value, str):
        return None
    try:
        return str(UUID(value))
    except ValueError:
        return None


def _artifact_link_tokens(value: str | None) -> list[str]:
    """Artifact ids from published refs: ``artifact:<id>:<sha>`` words or refs."""
    tokens: list[str] = []
    for item in _decoded_list(value):
        candidate = None
        if isinstance(item, str):
            parts = item.split(":")
            if len(parts) >= 2 and parts[0] == "artifact":
                candidate = parts[1]
        elif isinstance(item, dict):
            inner = item.get("artifact", item)
            if isinstance(inner, dict):
                candidate = inner.get("id")
        token = _uuid_token(candidate)
        if token is not None and token not in tokens:
            tokens.append(token)
    return tokens
