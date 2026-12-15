"""Fenced, caller-transaction publication of immutable tool outputs."""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from datetime import UTC, datetime

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.orm import Session

from src.openship.artifacts.contracts import ArtifactRef, StagedArtifact
from src.openship.artifacts.models import Artifact
from src.openship.artifacts.service import (
    mark_artifact_ready,
    release_artifact_reservation,
    reserve_artifact,
)
from src.openship.capabilities.contracts import (
    PublishedToolResult,
    ToolFailure,
    canonical_json,
)
from src.openship.capabilities.definitions import (
    ToolDefinitionEntry,
    get_tool_definition_by_id,
)
from src.openship.chat.models import Conversation
from src.openship.config import settings
from src.openship.events.service import append_event
from src.openship.runs.models import Event
from src.openship.runs.queue import Claim
from src.openship.tools.search.contracts import (
    SearchArguments,
    SearchEnvelope,
    SearchObservation,
    SearchToolResult,
)
from src.openship.tools.search.naming import search_artifact_filename
from src.openship.workspace.factory import build_workspace_store
from src.openship.workspace.tools import manifest_result_limit

from .admission import release_execution_slot, require_live_claim
from .models import ExecutionSlot, ToolAttempt, ToolOperation

logger = logging.getLogger(__name__)

_ERROR_MESSAGES = {
    "missing_credentials": "The selected search tool is missing its operator credential.",
    "connector_required": "Choose a search Connector before using this service.",
    "connector_ambiguous": "Choose one eligible search Connector explicitly.",
    "connector_scope_denied": "The selected search Connector is not available in this project.",
    "connector_expired": "The selected search Connector credential has expired.",
    "connector_revoked": "The selected search Connector has been revoked.",
    "connector_unavailable": "The selected search Connector is currently unavailable.",
    "credential_store_unavailable": "Search credential storage is unavailable.",
    "disabled": "The requested tool is disabled for this installation.",
    "changed": "The requested tool definition changed after this request was admitted.",
    "authentication_error": "The search service rejected the configured credential.",
    "rate_limited": "The search service is rate limiting this request.",
    "quota_exhausted": "The search service account has exhausted its configured quota.",
    "provider_timeout": "The search service did not respond within the allowed time.",
    "provider_unavailable": "The service this step depends on is temporarily unavailable.",
    "python_exception": "The Python program ended with an unhandled exception.",
    "python_process_failed": "The Python program exited with a failure status.",
    "python_output_invalid": "The Python program completed but its declared outputs were invalid.",
    "python_source_identical_retry": "The Python source code is identical to a previous failed attempt; modify the code before retrying.",
    "python_source_lineage_invalid": "The Python source code does not match the authorized task step lineage.",
    "aws_unavailable": "The AWS service is temporarily unavailable.",
    "aws_account_mismatch": "The AWS role belongs to a different account than the Connector.",
    "aws_identity_mismatch": "The AWS role identity does not match the Connector.",
    "aws_region_mismatch": "The S3 bucket region could not be resolved safely.",
    "aws_resource_unavailable": "The selected AWS Connector is not available in this project.",
    "aws_invalid_metric_response": "AWS returned an invalid storage metrics response.",
    "aws_invalid_metadata_response": "AWS returned invalid S3 versioning metadata.",
    "aws_request_limit_exceeded": "The AWS request limit was exceeded.",
    "aws_output_limit_exceeded": "The AWS storage observation exceeded its size limit.",
    "aws_access_denied": "The AWS connector role does not have permission to perform this operation.",
    "aws_trust_denied": "AWS denied the configured role assumption. Check the source key and role trust policy.",
    "aws_credentials_expired": "The AWS source credentials have expired.",
    "aws_credentials_invalid": "The AWS source credentials were rejected.",
    "aws_timeout": "The AWS request exceeded its execution deadline.",
    "aws_cancelled": "The AWS request was cancelled.",
    "aws_destination_denied": "The AWS destination was rejected by network policy.",
    "aws_redirect": "The AWS service returned an unsupported redirect.",
    "aws_configuration_error": "The AWS Connector configuration is unavailable.",
    "aws_not_found": "The requested AWS resource was not found or is not available to this role.",
    "aws_throttled": "AWS is throttling this request. Try again shortly.",
    "aws_invalid_parameters": "The AWS service rejected the operation parameters.",
    "aws_operation_not_supported": "This AWS read operation is not supported by OpenShip.",
    "aws_unsupported_protocol": "This AWS operation uses a protocol OpenShip cannot safely handle.",
    "aws_unsupported_output": "The AWS operation returned data OpenShip cannot safely publish.",
    "aws_invalid_response": "AWS returned an invalid response.",
    "aws_invalid_cursor": "The AWS continuation cursor is invalid or has expired. Start a fresh read.",
    "aws_catalog_mismatch": "The AWS read catalog changed. Start a fresh operation.",
    "invalid_response": "The search service returned an invalid response.",
    "output_limit_exceeded": "The tool response exceeded the allowed size.",
    "cancelled": "The search was cancelled before it completed.",
    "capacity_timeout": "Tool capacity was not available before the execution deadline.",
    "artifact_storage_unavailable": "Conversation artifact storage is unavailable.",
    "artifact_publication_failed": "The search result could not be retained safely.",
    "artifact_quota_exceeded": "Conversation artifact storage quota is full.",
    "artifact_too_large": "The workspace file exceeds the maximum allowed artifact size.",
    "unsupported_artifact_type": "The workspace file type or content is not supported as an artifact.",
    "artifact_request_conflict": "The artifact registration request conflicts with an earlier request.",
    "invalid_tool_output": "The maintained tool returned an invalid result.",
    "workspace_unavailable": "The conversation workspace is unavailable.",
    "invalid_conversation_id": "The conversation workspace identifier is invalid.",
    "invalid_path": "The requested workspace path is invalid.",
    "symlink_not_allowed": "Symbolic links are not allowed in the conversation workspace.",
    "not_regular_file": "The requested workspace path is not a regular file.",
    "path_not_found": "The requested workspace path was not found.",
    "already_exists": "The target workspace path already exists.",
    "not_a_directory": "The requested workspace path is not a directory.",
    "is_a_directory": "The requested workspace path is a directory.",
    "directory_not_empty": "The target workspace directory is not empty.",
    "binary_file": "The requested workspace file is binary and cannot be read as text.",
    "quota_exceeded": "The conversation workspace quota has been exceeded.",
    "file_too_large": "The workspace file exceeds the allowed size limit.",
    "edit_conflict": "The workspace file changed since it was last read.",
    "edit_not_found": "The target text to edit was not found in the workspace file.",
    "edit_ambiguous": "The target text to edit matched multiple locations in the workspace file.",
    "invalid_pattern": "The requested search pattern is invalid.",
    "search_timeout": "The workspace search exceeded its time limit.",
    "workspace_io_error": "The conversation workspace encountered an I/O error.",
    "project_archived": "Restore this project before modifying its workspace.",
    "conversation_archived": "Restore this conversation before modifying its workspace.",
    "invalid_arguments": "The workspace tool arguments are invalid.",
    "artifact_not_found": "The requested file is not available in this conversation.",
    "invalid_cursor": "The workspace file cursor is invalid.",
    "invalid_offset": "The requested byte offset is invalid.",
    "invalid_utf8_boundary": "The requested byte offset is not on a UTF-8 boundary.",
    "artifact_unavailable": "The saved file could not be verified in storage.",
    "task_input_unavailable": "A bound task input is no longer available.",
    "task_input_bytes_unavailable": "The stored bytes for a bound task input are unavailable.",
    "task_input_digest_changed": "A bound task input no longer matches its approved digest.",
    "task_input_authority_unavailable": "Task inputs are not authorized for sandbox staging.",
    "task_input_binding_missing": "No current task binding authorizes this input.",
    "task_input_binding_ambiguous": "More than one task binding authorizes this input.",
    "task_input_binding_incomplete": "The task input binding is incomplete.",
    "task_input_binding_revoked": "The task input binding was revoked or deleted.",
    "task_input_authority_changed": "Task input authority changed before staging.",
    "task_input_plan_changed": "The validated task plan changed before staging.",
    "task_input_session_changed": "The task session changed before staging.",
    "planning_v2_disabled": "Planning v2 task inputs are disabled.",
    "lease_lost": "The active run was interrupted before the result could be published.",
    "execution_interrupted": "The tool execution was interrupted and will not be repeated automatically.",
}


class ToolPublicationError(Exception):
    """A closed, safe publication failure."""

    def __init__(self, code: str):
        if code not in _ERROR_MESSAGES:
            raise ValueError("unknown tool publication error code")
        self.code = code
        self.safe_message = _ERROR_MESSAGES[code]
        super().__init__(self.safe_message)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _event(
    db: Session,
    conversation: Conversation,
    run_id: uuid.UUID,
    event_type: str,
    payload: dict,
) -> Event:
    return append_event(
        db,
        conversation.id,
        run_id,
        event_type,
        payload,
    )


def _lock_conversation(db: Session, conversation_id: uuid.UUID) -> Conversation:
    conversation = (
        db.query(Conversation)
        .filter(Conversation.id == conversation_id)
        .with_for_update()
        .first()
    )
    if conversation is None:
        raise ToolPublicationError("lease_lost")
    return conversation


def _observation_bytes(observation: SearchObservation) -> bytes:
    try:
        return canonical_json(observation.model_dump(mode="json"))
    except (TypeError, ValueError) as exc:
        raise ToolPublicationError("invalid_tool_output") from exc


def _search_arguments(operation: ToolOperation) -> SearchArguments:
    try:
        return SearchArguments.model_validate_json(operation.arguments_json)
    except (ValidationError, TypeError, ValueError) as exc:
        raise ToolPublicationError("invalid_tool_output") from exc


def validate_search_observation(
    operation: ToolOperation, observation
) -> SearchObservation:
    """Enforce the exact pinned capability/query contract at the dispatch boundary."""
    try:
        normalized = SearchObservation.model_validate(observation)
    except (ValidationError, TypeError, ValueError) as exc:
        raise ToolPublicationError("invalid_tool_output") from exc
    arguments = _search_arguments(operation)
    if (
        normalized.tool.id != operation.capability_id
        or normalized.tool.version != operation.capability_version
        or normalized.tool.manifest_digest != operation.manifest_digest
        or normalized.query != arguments.query
        or normalized.requested_count != arguments.max_results
        or normalized.returned_count > arguments.max_results
        or normalized.observed_at.tzinfo is None
        or normalized.observed_at.utcoffset() is None
    ):
        raise ToolPublicationError("invalid_tool_output")
    return normalized


def build_model_result(
    operation: ToolOperation,
    observation: SearchObservation,
    artifact: ArtifactRef,
) -> SearchToolResult:
    """Drop the lowest-ranked tail until the model-facing result fits 16 KiB."""
    items = list(observation.items)
    truncated = observation.truncated
    while True:
        try:
            return SearchToolResult(
                operation_id=str(operation.id),
                tool=observation.tool,
                observed_at=observation.observed_at,
                query=observation.query,
                items=tuple(items),
                truncated=truncated,
                artifact=artifact,
            )
        except ValidationError as exc:
            too_large = any(
                "model-facing search result exceeds the byte limit" in error["msg"]
                for error in exc.errors()
            )
            if not too_large:
                raise ToolPublicationError("invalid_tool_output") from exc
            if not items:
                raise ToolPublicationError("output_limit_exceeded") from None
            items.pop()
            truncated = True


def _attempt_and_operation(
    db: Session,
    claim: Claim,
    attempt_id: uuid.UUID,
) -> tuple[Conversation, ToolOperation, ToolAttempt]:
    attempt_locator = db.query(ToolAttempt).filter(ToolAttempt.id == attempt_id).first()
    if attempt_locator is None:
        raise ToolPublicationError("execution_interrupted")
    operation_locator = (
        db.query(ToolOperation)
        .filter(ToolOperation.id == attempt_locator.operation_id)
        .first()
    )
    if operation_locator is None or operation_locator.run_id != claim.run_id:
        raise ToolPublicationError("execution_interrupted")
    conversation = _lock_conversation(db, operation_locator.conversation_id)
    require_live_claim(db, claim, lock=True)
    operation = (
        db.query(ToolOperation)
        .filter(ToolOperation.id == operation_locator.id)
        .with_for_update()
        .first()
    )
    attempt = (
        db.query(ToolAttempt)
        .filter(ToolAttempt.id == attempt_id)
        .with_for_update()
        .first()
    )
    if (
        operation is None
        or attempt is None
        or attempt.operation_id != operation.id
        or attempt.fence != claim.fence
        or operation.run_id != claim.run_id
    ):
        raise ToolPublicationError("lease_lost")
    return conversation, operation, attempt


def mark_tool_running(
    db: Session, claim: Claim, attempt_id: uuid.UUID
) -> ToolOperation:
    """Commit the running transition and its event before the external call."""
    _attempt_locator = (
        db.query(ToolAttempt).filter(ToolAttempt.id == attempt_id).first()
    )
    if _attempt_locator is None:
        raise ToolPublicationError("execution_interrupted")
    _operation_locator = (
        db.query(ToolOperation)
        .filter(ToolOperation.id == _attempt_locator.operation_id)
        .first()
    )
    if _operation_locator is None:
        raise ToolPublicationError("execution_interrupted")
    conversation = _lock_conversation(db, _operation_locator.conversation_id)
    require_live_claim(db, claim, lock=True)
    operation = (
        db.query(ToolOperation)
        .filter(ToolOperation.id == _operation_locator.id)
        .with_for_update()
        .first()
    )
    attempt = (
        db.query(ToolAttempt)
        .filter(ToolAttempt.id == attempt_id)
        .with_for_update()
        .first()
    )
    if (
        operation is None
        or attempt is None
        or operation.status != "dispatching"
        or attempt.outcome != "started"
        or attempt.fence != claim.fence
    ):
        raise ToolPublicationError("lease_lost")
    operation.status = "running"
    operation.updated_at = _utc_now()
    _event(
        db,
        conversation,
        operation.run_id,
        "tool.started",
        {
            "schema_version": 1,
            "operation_id": str(operation.id),
            "attempt_id": str(attempt.id),
            "capability_id": operation.capability_id,
            "status": "running",
        },
    )
    db.flush()
    return operation


def mark_tool_dispatching(
    db: Session,
    claim: Claim,
    operation_id: uuid.UUID,
    slot_id: uuid.UUID,
    max_output_bytes: int,
    *,
    reserve_output: bool = True,
    artifact_kind: str = "search_result",
    artifact_name: str | None = None,
) -> tuple[ToolOperation, ToolAttempt, Artifact | None]:
    """Reserve immutable output and commit one physical dispatch intent."""
    locator = db.query(ToolOperation).filter(ToolOperation.id == operation_id).first()
    if locator is None or locator.run_id != claim.run_id:
        raise ToolPublicationError("execution_interrupted")
    conversation = _lock_conversation(db, locator.conversation_id)
    require_live_claim(db, claim, lock=True)
    operation = (
        db.query(ToolOperation)
        .filter(ToolOperation.id == operation_id)
        .with_for_update()
        .first()
    )
    slot = (
        db.query(ExecutionSlot)
        .filter(
            ExecutionSlot.id == slot_id,
            ExecutionSlot.operation_id == operation_id,
            ExecutionSlot.run_id == claim.run_id,
            ExecutionSlot.fence == claim.fence,
            ExecutionSlot.owner_id == claim.worker_id,
        )
        .with_for_update()
        .first()
    )
    if operation is None or operation.status != "admitted" or slot is None:
        raise ToolPublicationError("lease_lost")

    provenance = json.dumps(
        {
            "capability_id": operation.capability_id,
            "capability_version": operation.capability_version,
            "manifest_digest": operation.manifest_digest,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    artifact = None
    if reserve_output:
        reserved: list[Artifact] = []
        if artifact_kind == "search_result":
            arguments = _search_arguments(operation)
            display_name = search_artifact_filename(arguments.query)
            maximum = settings.artifact_search_reservation_bytes
            reserved.append(
                reserve_artifact(
                    db,
                    conversation_id=operation.conversation_id,
                    project_id=operation.project_id,
                    max_bytes=min(max(1, max_output_bytes), maximum, 64 * 1024),
                    kind=artifact_kind,
                    request_key=str(operation.id),
                    display_name=display_name,
                    media_type="application/json",
                    source="tool",
                    originating_run_id=operation.run_id,
                    originating_operation_id=operation.id,
                    provenance=provenance,
                )
            )
        elif artifact_kind == "cloud_observation" and artifact_name:
            display_name = artifact_name
            maximum = settings.artifact_cloud_observation_reservation_bytes
            reserved.append(
                reserve_artifact(
                    db,
                    conversation_id=operation.conversation_id,
                    project_id=operation.project_id,
                    max_bytes=min(max(1, max_output_bytes), maximum, 64 * 1024),
                    kind=artifact_kind,
                    request_key=str(operation.id),
                    display_name=display_name,
                    media_type="application/json",
                    source="tool",
                    originating_run_id=operation.run_id,
                    originating_operation_id=operation.id,
                    provenance=provenance,
                )
            )
        elif artifact_kind == "upload" and operation.capability_id == "download_file":
            from src.openship.tools.download.tool import download_name
            from src.openship.tools.download.transport import DownloadError

            try:
                display_name = download_name(json.loads(operation.arguments_json)["url"])
            except (DownloadError, KeyError, ValueError):
                raise ToolPublicationError("invalid_tool_output") from None
            reserved.append(reserve_artifact(
                db, conversation_id=operation.conversation_id, project_id=operation.project_id,
                max_bytes=max_output_bytes, kind="upload", request_key=str(operation.id),
                display_name=display_name,
                media_type="application/json" if display_name.lower().endswith(".json") else "text/plain",
                source="tool", originating_run_id=operation.run_id,
                originating_operation_id=operation.id, provenance=provenance,
            ))
        elif artifact_kind == "analysis_output":
            declared = json.loads(operation.arguments_json).get("output_media") or {}
            allowed_media = ("text/plain", "application/json")
            if operation.capability_id == "python_execute":
                # General python execution may declare validated image outputs.
                allowed_media = ("image/jpeg", "image/png", "application/json", "text/plain", "text/csv")
            if (
                (not declared and operation.capability_id != "python_execute")
                or len(declared) > 8
                or any(
                    not alias or media not in allowed_media
                    for alias, media in declared.items()
                )
            ):
                raise ToolPublicationError("invalid_tool_output")
            for alias, media_type in sorted(declared.items()):
                reserved.append(
                    reserve_artifact(
                        db,
                        conversation_id=operation.conversation_id,
                        project_id=operation.project_id,
                        max_bytes=min(
                            max(1, max_output_bytes),
                            4 * 1024 * 1024,
                            settings.artifact_upload_max_bytes,
                        ),
                        kind=artifact_kind,
                        request_key=f"{operation.id}:{alias}",
                        display_name=alias,
                        media_type=media_type,
                        source="tool",
                        originating_run_id=operation.run_id,
                        originating_operation_id=operation.id,
                        provenance=provenance,
                    )
                )
            artifact = tuple(reserved)
        else:
            raise ToolPublicationError("invalid_tool_output")
        if artifact is None:
            artifact = reserved[0]
    attempt = ToolAttempt(
        operation_id=operation.id,
        ordinal=1,
        fence=claim.fence,
        dispatch_started_at=_utc_now(),
        request_digest=operation.arguments_digest,
        outcome="started",
    )
    operation.status = "dispatching"
    operation.updated_at = _utc_now()
    db.add(attempt)
    _event(
        db,
        conversation,
        operation.run_id,
        "tool.requested",
        {
            "schema_version": 1,
            "operation_id": str(operation.id),
            "capability_id": operation.capability_id,
            "status": "dispatching",
        },
    )
    db.flush()
    return operation, attempt, artifact


def mark_tool_failed(
    db: Session,
    claim: Claim,
    operation_id: uuid.UUID,
    code: str,
    *,
    attempt_id: uuid.UUID | None = None,
    status: str = "failed",
    result_data: dict | None = None,
) -> PublishedToolResult:
    """Record a fixed failure and release reserved output quota in this transaction."""
    if code not in _ERROR_MESSAGES or status not in ("failed", "cancelled"):
        raise ValueError("failure outcome is not in the closed execution vocabulary")
    locator = db.query(ToolOperation).filter(ToolOperation.id == operation_id).first()
    if locator is None or locator.run_id != claim.run_id:
        raise ToolPublicationError("execution_interrupted")
    conversation = _lock_conversation(db, locator.conversation_id)
    require_live_claim(db, claim, lock=True)
    operation = (
        db.query(ToolOperation)
        .filter(ToolOperation.id == operation_id)
        .with_for_update()
        .first()
    )
    if operation is None:
        raise ToolPublicationError("execution_interrupted")
    if operation.status in ("succeeded", "failed", "cancelled", "interrupted"):
        return project_published_result(db, operation)
    if operation.status not in ("admitted", "dispatching", "running"):
        raise ToolPublicationError("execution_interrupted")

    attempt = None
    if attempt_id is not None:
        attempt = (
            db.query(ToolAttempt)
            .filter(
                ToolAttempt.id == attempt_id,
                ToolAttempt.operation_id == operation.id,
            )
            .with_for_update()
            .first()
        )
        if attempt is None or attempt.fence != claim.fence:
            raise ToolPublicationError("lease_lost")
        if attempt.outcome == "started":
            attempt.outcome = "cancelled" if status == "cancelled" else "failed"
            attempt.error_code = code
            attempt.finished_at = _utc_now()

    for slot in (
        db.query(ExecutionSlot)
        .filter(
            ExecutionSlot.operation_id == operation.id,
            ExecutionSlot.run_id == claim.run_id,
            ExecutionSlot.fence == claim.fence,
            ExecutionSlot.owner_id == claim.worker_id,
        )
        .with_for_update()
        .all()
    ):
        if not release_execution_slot(db, claim, slot.id):
            raise ToolPublicationError("lease_lost")
    output_rows = (
        db.query(Artifact.id)
        .filter(
            Artifact.originating_operation_id == operation.id,
            Artifact.status == "staging",
        )
        .all()
    )
    for (artifact_id,) in output_rows:
        release_artifact_reservation(db, artifact_id)

    operation.status = status
    operation.error_code = code
    if result_data is not None:
        if operation.capability_id != "sandbox_analysis":
            raise ToolPublicationError("invalid_tool_output")
        result_data = get_tool_definition_by_id(operation.capability_id).validate_public_result(result_data)
        encoded_result = canonical_json(result_data)
        if len(encoded_result) > 16 * 1024 or result_data.get("outputs"):
            raise ToolPublicationError("invalid_tool_output")
        operation.result_json = encoded_result.decode()
        operation.result_digest = hashlib.sha256(encoded_result).hexdigest()
    else:
        operation.result_json = None
        operation.result_digest = None
    operation.output_artifact_ids = "[]"
    operation.finished_at = _utc_now()
    operation.updated_at = operation.finished_at
    event_type = "tool.cancelled" if status == "cancelled" else "tool.failed"
    _event(
        db,
        conversation,
        operation.run_id,
        event_type,
        {
            "schema_version": 1,
            "operation_id": str(operation.id),
            "attempt_id": str(attempt.id) if attempt else None,
            "capability_id": operation.capability_id,
            "status": status,
            "error_code": code,
        },
    )
    db.flush()
    return PublishedToolResult(
        operation_id=operation.id,
        status=status,
        result=result_data,
        error=ToolFailure(code=code, message=_ERROR_MESSAGES[code]),
    )


def project_published_result(
    db: Session, operation: ToolOperation
) -> PublishedToolResult:
    """Read a completed operation without ever re-dispatching its external effect."""
    if operation.status == "succeeded":
        try:
            result = get_tool_definition_by_id(
                operation.capability_id
            ).validate_public_result(json.loads(operation.result_json))
            artifact_ids = json.loads(operation.output_artifact_ids or "[]")
        except (LookupError, TypeError, ValueError, json.JSONDecodeError):
            return PublishedToolResult(
                operation_id=operation.id,
                status="interrupted",
                error=ToolFailure(
                    code="execution_interrupted",
                    message=_ERROR_MESSAGES["execution_interrupted"],
                ),
            )
        artifacts = []
        for artifact_id in artifact_ids:
            try:
                parsed_id = uuid.UUID(artifact_id)
            except (TypeError, ValueError):
                continue
            artifact = (
                db.query(Artifact)
                .filter(
                    Artifact.id == parsed_id,
                    Artifact.status == "ready",
                )
                .first()
            )
            if artifact is not None:
                artifacts.append(
                    ArtifactRef(
                        id=artifact.id,
                        sha256=artifact.sha256,
                        size_bytes=artifact.size_bytes,
                        media_type=artifact.media_type,
                    )
                )
        return PublishedToolResult(
            operation_id=operation.id,
            status="succeeded",
            result=result,
            artifacts=tuple(artifacts),
        )
    if operation.status in ("failed", "cancelled", "interrupted"):
        code = (
            operation.error_code
            if operation.error_code in _ERROR_MESSAGES
            else "execution_interrupted"
        )
        message = _ERROR_MESSAGES[code]
        result = None
        if operation.capability_id == "python_execute" and operation.result_json:
            from .python_publication import failed_python_publication

            decoded = failed_python_publication(operation.result_json)
            if decoded is not None:
                result, message = decoded
        elif (
            operation.capability_id == "sandbox_analysis" and operation.result_json
        ):
            result = get_tool_definition_by_id(
                operation.capability_id
            ).validate_public_result(json.loads(operation.result_json))
        return PublishedToolResult(
            operation_id=operation.id,
            status=operation.status,
            result=result,
            error=ToolFailure(code=code, message=message),
        )
    raise HTTPException(
        status_code=409,
        detail={
            "error": {
                "code": "tool_operation_in_progress",
                "message": "The logical tool call is already admitted and cannot be dispatched again.",
            }
        },
    )


def publish_tool_result(
    db: Session,
    claim: Claim,
    attempt_id: uuid.UUID,
    observation,
    staged_outputs: tuple[StagedArtifact, ...],
    definition: ToolDefinitionEntry | None = None,
) -> PublishedToolResult:
    """Atomically expose artifact readiness, operation output and completion events."""
    conversation, operation, attempt = _attempt_and_operation(db, claim, attempt_id)
    if operation.status != "running" or attempt.outcome != "started":
        raise ToolPublicationError("lease_lost")
    if definition is not None and operation.capability_id == "download_file":
        return publish_download_result(db, claim, conversation, operation, attempt,
                                       observation, staged_outputs, definition)
    if definition is not None and operation.capability_id == "python_execute":
        return publish_python_result(db, claim, conversation, operation, attempt,
                                     observation, staged_outputs, definition)
    if definition is not None and definition.artifact_kind == "analysis_output":
        return publish_analysis_result(
            db, claim, attempt_id, conversation, operation, attempt, observation, staged_outputs, definition
        )
    generic_publication = (
        definition is not None and definition.external_publication_hook is not None
    )
    if (
        definition is not None
        and definition.handler_result_model is SearchEnvelope
        and hasattr(observation, "status")
    ):
        try:
            envelope = SearchEnvelope.model_validate(observation)
        except ValidationError as exc:
            raise ToolPublicationError("invalid_tool_output") from exc
        if envelope.status == "failed":
            raise ToolPublicationError(envelope.failure.code)
        observation = envelope.observation
    normalized = (
        validate_search_observation(operation, observation)
        if definition is None
        else definition.validate_handler_result(operation, observation)
    )
    evidence = (
        normalized if definition is None else definition.project_evidence(normalized)
    )
    if hasattr(evidence, "model_dump"):
        evidence = evidence.model_dump(mode="json")
    snapshot = (
        _observation_bytes(normalized)
        if not generic_publication
        else canonical_json(evidence)
    )
    if len(snapshot) > 64 * 1024:
        raise ToolPublicationError("output_limit_exceeded")
    if len(staged_outputs) != 1:
        raise ToolPublicationError("invalid_tool_output")
    staged = staged_outputs[0]
    if staged.observed.sha256 != hashlib.sha256(
        snapshot
    ).hexdigest() or staged.observed.size_bytes != len(snapshot):
        raise ToolPublicationError("invalid_tool_output")
    slot_id = _slot_id_for_operation(db, operation.id, claim)

    artifact = (
        db.query(Artifact)
        .filter(Artifact.id == staged.artifact_id)
        .with_for_update()
        .first()
    )
    if (
        artifact is None
        or artifact.status != "staging"
        or artifact.originating_run_id != operation.run_id
        or artifact.originating_operation_id != operation.id
        or artifact.conversation_id != operation.conversation_id
        or artifact.project_id != operation.project_id
        or artifact.media_type != "application/json"
        or artifact.kind
        != ("search_result" if not generic_publication else definition.artifact_kind)
        or artifact.display_name
        != (
            search_artifact_filename(normalized.query)
            if not generic_publication
            else definition.artifact_name
        )
    ):
        raise ToolPublicationError("artifact_publication_failed")
    ready = mark_artifact_ready(db, artifact.id, staged.observed)
    artifact_ref = ArtifactRef(
        id=ready.id,
        sha256=ready.sha256,
        size_bytes=ready.size_bytes,
        media_type=ready.media_type,
    )
    if not generic_publication:
        result_model = build_model_result(operation, normalized, artifact_ref)
        result_data = result_model.model_dump(mode="json")
    else:
        if definition.external_publication_hook is None:
            raise ToolPublicationError("invalid_tool_output")
        published_value = definition.external_publication_hook(
            db, operation, normalized, artifact_ref
        )
        result_data = definition.project_result(published_value)
    result_bytes = canonical_json(result_data)
    if len(result_bytes) > int(
        (definition.manifest.limits if definition is not None else {}).get(
            "max_model_result_bytes", 16 * 1024
        )
    ):
        raise ToolPublicationError("output_limit_exceeded")
    now = _utc_now()
    operation.status = "succeeded"
    operation.error_code = None
    operation.result_json = result_bytes.decode("utf-8")
    operation.result_digest = hashlib.sha256(result_bytes).hexdigest()
    operation.output_artifact_ids = json.dumps([str(ready.id)], separators=(",", ":"))
    operation.finished_at = now
    operation.updated_at = now
    attempt.outcome = "succeeded"
    attempt.error_code = None
    attempt.response_digest = hashlib.sha256(snapshot).hexdigest()
    attempt.finished_at = now
    if not release_execution_slot(db, claim, slot_id):
        raise ToolPublicationError("lease_lost")
    _event(
        db,
        conversation,
        operation.run_id,
        "artifact.created",
        {
            "schema_version": 1,
            "operation_id": str(operation.id),
            "artifact_id": str(ready.id),
            "sha256": ready.sha256,
            "size_bytes": ready.size_bytes,
            "media_type": ready.media_type,
            "name": ready.display_name,
        },
    )
    if generic_publication:
        from src.openship.resources.models import ResourceObservation

        db.flush()
        resource_observation = (
            db.query(ResourceObservation)
            .filter(
                ResourceObservation.operation_id == operation.id,
                ResourceObservation.project_id == operation.project_id,
                ResourceObservation.conversation_id == operation.conversation_id,
            )
            .one_or_none()
        )
        if resource_observation is None:
            raise ToolPublicationError("invalid_tool_output")
        if resource_observation.schema_version == 1:
            event_type = "resource.observed"
            payload = {
                "schema_version": 1,
                "observation_id": str(resource_observation.id),
                "resource_id": str(resource_observation.resource_object_id),
                "binding_id": str(resource_observation.resource_binding_id),
                "operation_id": str(operation.id),
                "outcome": resource_observation.outcome,
                "retrieved_at": resource_observation.retrieved_at.isoformat(),
                "artifact_id": str(ready.id),
            }
        else:
            event_type = "cloud.observed"
            payload = {
                "schema_version": 1,
                "observation_id": str(resource_observation.id),
                "operation_id": str(operation.id),
                "connector_id": str(resource_observation.connector_id),
                "connector_revision": resource_observation.connector_revision,
                "account_id": resource_observation.account_id,
                "service": resource_observation.service,
                "operation": resource_observation.operation,
                "region": resource_observation.region,
                "target": json.loads(resource_observation.target_json),
                "outcome": resource_observation.outcome,
                "retrieved_at": resource_observation.retrieved_at.isoformat(),
                "artifact_id": str(ready.id),
            }
        _event(db, conversation, operation.run_id, event_type, payload)
    _event(
        db,
        conversation,
        operation.run_id,
        "tool.completed",
        {
            "schema_version": 1,
            "operation_id": str(operation.id),
            "attempt_id": str(attempt.id),
            "capability_id": operation.capability_id,
            "status": "succeeded",
            "artifact_ids": [str(ready.id)],
            "result_digest": operation.result_digest,
        },
    )
    db.flush()
    return PublishedToolResult(
        operation_id=operation.id,
        status="succeeded",
        result=result_data,
        artifacts=(artifact_ref,),
    )


def publish_python_result(db, claim, conversation, operation, attempt, observation,
                          staged_outputs, definition):
    """Atomically publish declared Python outputs and the captured source ref."""
    from src.openship.sandboxes.python_tool import PythonArguments, PythonResult

    normalized = definition.validate_handler_result(operation, observation)
    arguments = PythonArguments.model_validate_json(operation.arguments_json)
    source = db.query(Artifact).filter(Artifact.id == normalized.source.id).with_for_update().first()
    if (source is None or source.status != "ready" or source.project_id != operation.project_id
            or source.conversation_id != operation.conversation_id
            or source.sha256 != normalized.source.sha256
            or source.size_bytes != normalized.source.size_bytes
            or source.media_type != normalized.source.media_type):
        raise ToolPublicationError("artifact_publication_failed")
    if arguments.source is not None:
        if (source.originating_operation_id != operation.id or source.originating_run_id != operation.run_id
                or source.sha256 != hashlib.sha256(arguments.source.encode("utf-8")).hexdigest()):
            raise ToolPublicationError("invalid_tool_output")
    else:
        refs = json.loads(operation.input_artifact_refs or "[]")
        if (arguments.source_id != source.id
                or normalized.source.model_dump(mode="json") not in [
                    item.get("artifact") if isinstance(item, dict) and "artifact" in item else item
                    for item in refs
                ]):
            raise ToolPublicationError("invalid_tool_output")
    if len(staged_outputs) != len(normalized.outputs):
        raise ToolPublicationError("invalid_tool_output")
    slot_id = _slot_id_for_operation(db, operation.id, claim)
    output_refs = {}
    ready_rows = []
    for staged in staged_outputs:
        row = db.query(Artifact).filter(Artifact.id == staged.artifact_id).with_for_update().first()
        data = normalized.outputs.get(row.display_name) if row else None
        if (row is None or row.status != "staging" or row.kind != "analysis_output"
                or row.originating_run_id != operation.run_id or row.originating_operation_id != operation.id
                or row.project_id != operation.project_id or row.conversation_id != operation.conversation_id
                or arguments.output_media.get(row.display_name) != row.media_type
                or data is None or staged.observed.sha256 != hashlib.sha256(data).hexdigest()
                or staged.observed.size_bytes != len(data)):
            raise ToolPublicationError("artifact_publication_failed")
        ready = mark_artifact_ready(db, row.id, staged.observed)
        ready_rows.append(ready)
        output_refs[ready.display_name] = ArtifactRef(
            id=ready.id, sha256=ready.sha256, size_bytes=ready.size_bytes, media_type=ready.media_type,
        )
    if set(output_refs) != set(arguments.output_media):
        raise ToolPublicationError("invalid_tool_output")
    result_data = PythonResult(source=normalized.source, outputs=output_refs,
                               exit_code=normalized.exit_code, stdout=normalized.stdout,
                               stderr=normalized.stderr).model_dump(mode="json")
    result_bytes = canonical_json(result_data)
    if len(result_bytes) > int(definition.manifest.limits.get("max_model_result_bytes", 262144)):
        raise ToolPublicationError("output_limit_exceeded")
    now = _utc_now()
    operation.status = "succeeded"
    operation.error_code = None
    operation.result_json = result_bytes.decode("utf-8")
    operation.result_digest = hashlib.sha256(result_bytes).hexdigest()
    ids = [source.id, *(row.id for row in ready_rows)]
    operation.output_artifact_ids = json.dumps([str(item) for item in ids], separators=(",", ":"))
    operation.finished_at = operation.updated_at = now
    attempt.outcome = "succeeded"
    attempt.error_code = None
    attempt.response_digest = operation.result_digest
    attempt.finished_at = now
    if not release_execution_slot(db, claim, slot_id):
        raise ToolPublicationError("lease_lost")
    for row in ready_rows:
        _event(db, conversation, operation.run_id, "artifact.created", {
            "schema_version": 1, "operation_id": str(operation.id), "artifact_id": str(row.id),
            "sha256": row.sha256, "size_bytes": row.size_bytes, "media_type": row.media_type,
            "name": row.display_name,
        })
    _event(db, conversation, operation.run_id, "tool.completed", {
        "schema_version": 1, "operation_id": str(operation.id), "attempt_id": str(attempt.id),
        "capability_id": operation.capability_id, "status": "succeeded",
        "artifact_ids": [str(item) for item in ids], "result_digest": operation.result_digest,
    })
    from .projections import append_python_operation_outcome

    append_python_operation_outcome(db, operation=operation)
    db.flush()
    return PublishedToolResult(operation_id=operation.id, status="succeeded", result=result_data,
                               artifacts=(normalized.source, *(output_refs[key] for key in sorted(output_refs))))


def publish_download_result(db, claim, conversation, operation, attempt, observation,
                            staged_outputs, definition):
    """Publish the exact downloaded bytes and their bounded model-visible reference."""
    from src.openship.tools.download.contracts import DownloadResult, validate_download
    from src.openship.tools.download.tool import download_name

    normalized = definition.validate_handler_result(operation, observation)
    if len(staged_outputs) != 1:
        raise ToolPublicationError("invalid_tool_output")
    staged = staged_outputs[0]
    artifact = db.query(Artifact).filter(Artifact.id == staged.artifact_id).with_for_update().first()
    try:
        name = download_name(json.loads(operation.arguments_json)["url"])
        file_format = validate_download(name, normalized.content)
    except (ValueError, KeyError):
        raise ToolPublicationError("invalid_tool_output") from None
    if (
        artifact is None or artifact.status != "staging"
        or artifact.originating_run_id != operation.run_id
        or artifact.originating_operation_id != operation.id
        or artifact.conversation_id != operation.conversation_id
        or artifact.project_id != operation.project_id
        or artifact.kind != "upload" or artifact.display_name != name
        or normalized.name != name or normalized.format != file_format
        or staged.observed.sha256 != hashlib.sha256(normalized.content).hexdigest()
        or staged.observed.size_bytes != len(normalized.content)
    ):
        raise ToolPublicationError("artifact_publication_failed")
    slot_id = _slot_id_for_operation(db, operation.id, claim)
    ready = mark_artifact_ready(db, artifact.id, staged.observed)
    ref = ArtifactRef(id=ready.id, sha256=ready.sha256,
                      size_bytes=ready.size_bytes, media_type=ready.media_type)
    sample = normalized.content[:4096].decode("utf-8", errors="replace")
    data = DownloadResult(artifact=ref, name=name, format=file_format, sample=sample).model_dump(mode="json")
    encoded = canonical_json(data)
    if len(encoded) > int(definition.manifest.limits.get("max_model_result_bytes", 16384)):
        raise ToolPublicationError("output_limit_exceeded")
    now = _utc_now()
    operation.status = "succeeded"
    operation.error_code = None
    operation.result_json = encoded.decode("utf-8")
    operation.result_digest = hashlib.sha256(encoded).hexdigest()
    operation.output_artifact_ids = json.dumps([str(ready.id)], separators=(",", ":"))
    operation.finished_at = operation.updated_at = now
    attempt.outcome = "succeeded"
    attempt.error_code = None
    attempt.response_digest = ref.sha256
    attempt.finished_at = now
    if not release_execution_slot(db, claim, slot_id):
        raise ToolPublicationError("lease_lost")
    _event(db, conversation, operation.run_id, "artifact.created", {
        "schema_version": 1, "operation_id": str(operation.id), "artifact_id": str(ready.id),
        "sha256": ready.sha256, "size_bytes": ready.size_bytes,
        "media_type": ready.media_type, "name": ready.display_name,
    })
    _event(db, conversation, operation.run_id, "tool.completed", {
        "schema_version": 1, "operation_id": str(operation.id), "attempt_id": str(attempt.id),
        "capability_id": operation.capability_id, "status": "succeeded",
        "artifact_ids": [str(ready.id)], "result_digest": operation.result_digest,
    })
    db.flush()
    return PublishedToolResult(operation_id=operation.id, status="succeeded",
                               result=data, artifacts=(ref,))


def publish_analysis_result(
    db: Session,
    claim: Claim,
    attempt_id: uuid.UUID,
    conversation: Conversation,
    operation: ToolOperation,
    attempt: ToolAttempt,
    observation,
    staged_outputs: tuple[StagedArtifact, ...],
    definition: ToolDefinitionEntry,
) -> PublishedToolResult:
    """Atomically expose every reserved analysis output, result and event."""
    if operation.status != "running" or attempt.outcome != "started":
        raise ToolPublicationError("lease_lost")
    normalized = definition.validate_handler_result(operation, observation)
    evidence = definition.project_evidence(normalized)
    if not isinstance(evidence, dict) or not all(
        isinstance(item, dict) and {"sha256", "size_bytes"} <= set(item)
        for item in evidence.values()
    ):
        raise ToolPublicationError("invalid_tool_output")
    snapshot = canonical_json(evidence)
    if len(snapshot) > 64 * 1024:
        raise ToolPublicationError("output_limit_exceeded")
    if len(staged_outputs) != len(evidence):
        raise ToolPublicationError("invalid_tool_output")

    slot_id = _slot_id_for_operation(db, operation.id, claim)
    refs: dict[str, ArtifactRef] = {}
    ready_rows: list[Artifact] = []
    for staged in staged_outputs:
        artifact = (
            db.query(Artifact)
            .filter(Artifact.id == staged.artifact_id)
            .with_for_update()
            .first()
        )
        alias = artifact.display_name if artifact is not None else None
        expected = evidence.get(alias) if alias is not None else None
        if (
            artifact is None
            or artifact.status != "staging"
            or artifact.originating_run_id != operation.run_id
            or artifact.originating_operation_id != operation.id
            or artifact.conversation_id != operation.conversation_id
            or artifact.project_id != operation.project_id
            or artifact.kind != "analysis_output"
            or artifact.media_type not in ("text/plain", "application/json")
            or expected is None
            or staged.observed.sha256 != expected["sha256"]
            or staged.observed.size_bytes != expected["size_bytes"]
        ):
            raise ToolPublicationError("artifact_publication_failed")
        ready = mark_artifact_ready(db, artifact.id, staged.observed)
        ready_rows.append(ready)
        refs[str(alias)] = ArtifactRef(
            id=ready.id,
            sha256=ready.sha256,
            size_bytes=ready.size_bytes,
            media_type=ready.media_type,
        )

    try:
        validated = definition.result_model(outputs=refs, reviews=normalized.reviews)
        result_data = validated.model_dump(mode="json")
    except (ValidationError, TypeError):
        raise ToolPublicationError("invalid_tool_output") from None

    result_bytes = canonical_json(result_data)
    if len(result_bytes) > int(
        definition.manifest.limits.get("max_model_result_bytes", 16 * 1024)
    ):
        raise ToolPublicationError("output_limit_exceeded")

    now = _utc_now()
    operation.status = "succeeded"
    operation.error_code = None
    operation.result_json = result_bytes.decode("utf-8")
    operation.result_digest = hashlib.sha256(result_bytes).hexdigest()
    operation.output_artifact_ids = json.dumps(
        [str(ready.id) for ready in ready_rows], separators=(",", ":")
    )
    operation.finished_at = now
    operation.updated_at = now
    attempt.outcome = "succeeded"
    attempt.error_code = None
    attempt.response_digest = hashlib.sha256(snapshot).hexdigest()
    attempt.finished_at = now
    if not release_execution_slot(db, claim, slot_id):
        raise ToolPublicationError("lease_lost")
    for ready in ready_rows:
        _event(
            db,
            conversation,
            operation.run_id,
            "artifact.created",
            {
                "schema_version": 1,
                "operation_id": str(operation.id),
                "artifact_id": str(ready.id),
                "sha256": ready.sha256,
                "size_bytes": ready.size_bytes,
                "media_type": ready.media_type,
                "name": ready.display_name,
            },
        )
    _event(
        db,
        conversation,
        operation.run_id,
        "tool.completed",
        {
            "schema_version": 1,
            "operation_id": str(operation.id),
            "attempt_id": str(attempt.id),
            "capability_id": operation.capability_id,
            "status": "succeeded",
            "artifact_ids": [str(ready.id) for ready in ready_rows],
            "result_digest": operation.result_digest,
        },
    )
    db.flush()
    return PublishedToolResult(
        operation_id=operation.id,
        status="succeeded",
        result=result_data,
        artifacts=tuple(refs[alias] for alias in sorted(refs)),
    )


def publish_local_tool_result(
    db: Session,
    claim: Claim,
    attempt_id: uuid.UUID,
    result,
    definition: ToolDefinitionEntry,
) -> PublishedToolResult:
    """Persist one bounded local result through its registered projection hook."""
    conversation, operation, attempt = _attempt_and_operation(db, claim, attempt_id)
    if operation.status != "running" or attempt.outcome != "started":
        raise ToolPublicationError("lease_lost")
    try:
        validated = (
            definition.publication_hook(db, operation, result)
            if definition.publication_hook is not None
            else result
        )
        result_data = definition.project_result(validated)
        result_bytes = canonical_json(result_data)
        max_result_bytes = int(
            definition.manifest.limits.get("max_model_result_bytes", 16 * 1024)
        )
        if len(result_bytes) > max_result_bytes:
            raise ToolPublicationError("output_limit_exceeded")
    except ToolPublicationError:
        raise
    except (ValidationError, TypeError, ValueError) as exc:
        raise ToolPublicationError("invalid_tool_output") from exc

    artifact_ids = (
        [str(result_data["artifact_id"])]
        if operation.capability_id == "workspace_register_artifact"
        else []
    )
    published_artifacts = (
        (
            ArtifactRef(
                id=uuid.UUID(str(result_data["artifact_id"])),
                sha256=result_data["sha256"],
                size_bytes=result_data["size_bytes"],
                media_type=result_data["media_type"],
            ),
        )
        if artifact_ids
        else ()
    )

    slot_id = _slot_id_for_operation(db, operation.id, claim)
    now = _utc_now()
    operation.status = "succeeded"
    operation.error_code = None
    operation.result_json = result_bytes.decode("utf-8")
    operation.result_digest = hashlib.sha256(result_bytes).hexdigest()
    operation.output_artifact_ids = json.dumps(artifact_ids, separators=(",", ":"))
    operation.finished_at = now
    operation.updated_at = now
    attempt.outcome = "succeeded"
    attempt.error_code = None
    attempt.response_digest = operation.result_digest
    attempt.finished_at = now
    if not release_execution_slot(db, claim, slot_id):
        raise ToolPublicationError("lease_lost")
    _event(
        db,
        conversation,
        operation.run_id,
        "tool.completed",
        {
            "schema_version": 1,
            "operation_id": str(operation.id),
            "attempt_id": str(attempt.id),
            "capability_id": operation.capability_id,
            "status": "succeeded",
            "artifact_ids": artifact_ids,
            "result_digest": operation.result_digest,
        },
    )
    db.flush()
    return PublishedToolResult(
        operation_id=operation.id,
        status="succeeded",
        result=result_data,
        artifacts=published_artifacts,
    )


_WORKSPACE_TOOL_IDS = frozenset(
    {
        "workspace_read",
        "workspace_fs",
        "workspace_write_file",
        "workspace_edit_file",
        "workspace_register_artifact",
    }
)


def _log_workspace_quota_overrun(operation: ToolOperation) -> None:
    """Make workspace bytes that crossed the conversation quota visible.

    Sandbox writes land on the bind-mounted conversation directory without
    passing the store's quota door (review C4), so publication measures the
    real usage once per workspace tool result. Enforcement stays with the
    store: the next worker write raises ``quota_exceeded``. A failed
    measurement never changes the published result.
    """
    try:
        store = build_workspace_store()
        store.verify()  # a missing root is not a quota problem
        used_bytes, used_files = store.conversation_usage(operation.conversation_id)
    except Exception:
        logger.debug("workspace quota measurement failed", exc_info=True)
        return
    if (
        used_bytes > settings.workspace_max_bytes
        or used_files > settings.workspace_max_files
    ):
        logger.warning(
            "workspace quota exceeded after tool %s: conversation %s "
            "used %dB/%d of %dB/%d",
            operation.capability_id,
            operation.conversation_id,
            used_bytes,
            used_files,
            settings.workspace_max_bytes,
            settings.workspace_max_files,
        )


def validate_workspace_result(db: Session, operation: ToolOperation, result):
    """Validate workspace tool output schema, size limit, and active conversation."""
    if operation.capability_id not in _WORKSPACE_TOOL_IDS:
        raise ToolPublicationError("invalid_tool_output")
    try:
        payload = (
            result.model_dump(mode="json") if hasattr(result, "model_dump") else result
        )
        data = get_tool_definition_by_id(
            operation.capability_id
        ).validate_public_result(payload)
    except (LookupError, ValidationError, TypeError, ValueError) as exc:
        raise ToolPublicationError("invalid_tool_output") from exc
    # Review S2: the manifest is the single declared source of the limit. This
    # gate and the workspace trim are its two resolver call sites; the gateway
    # local-result door and the generic publish_* gates read the same declared
    # value from their in-scope definition manifest, deliberately not resolver
    # call sites. The literal default only covers a workspace id the catalog
    # does not declare - it keeps this gate exactly as strict as before.
    if len(canonical_json(data)) > manifest_result_limit(
        operation.capability_id, 16 * 1024
    ):
        raise ToolPublicationError("output_limit_exceeded")
    conversation = (
        db.query(Conversation.id)
        .filter(
            Conversation.id == operation.conversation_id,
            Conversation.project_id == operation.project_id,
        )
        .first()
    )
    if conversation is None:
        raise ToolPublicationError("invalid_tool_output")
    _log_workspace_quota_overrun(operation)
    return data


def _slot_id_for_operation(
    db: Session, operation_id: uuid.UUID, claim: Claim
) -> uuid.UUID:
    slot = (
        db.query(ExecutionSlot)
        .filter(
            ExecutionSlot.operation_id == operation_id,
            ExecutionSlot.run_id == claim.run_id,
            ExecutionSlot.fence == claim.fence,
            ExecutionSlot.owner_id == claim.worker_id,
        )
        .with_for_update()
        .first()
    )
    if slot is None:
        raise ToolPublicationError("lease_lost")
    return slot.id
