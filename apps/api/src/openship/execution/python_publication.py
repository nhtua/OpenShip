"""Fail-closed codec and durable publication of versioned Python evidence.

The codec stays pure; the publication helpers below rebuild the backend-bound
report from maintained-client facts, retain it as immutable diagnostic
evidence, and atomically publish the failed ledger so replay and reload
decode the same versioned report.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid5

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from pydantic_core import PydanticSerializationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from src.openship.artifacts.filesystem import ArtifactStorageError
from src.openship.artifacts.models import Artifact
from src.openship.artifacts.service import (
    mark_artifact_ready,
    release_artifact_reservation,
    reserve_artifact,
)
from src.openship.capabilities.contracts import (
    ArtifactRef,
    PublishedToolResult,
    ToolFailure,
    canonical_json,
)
from src.openship.events.service import append_event
from src.openship.runs.queue import Claim
from src.openship.runs.tasks.allowances import settle_dispatch_reservations
from src.openship.runs.tasks.contracts import task_call_bindings_from_json
from src.openship.runs.tasks.models import TaskPlanRecord, TaskStepAttempt
from src.openship.runs.tasks.v6_state import task_for_run
from src.openship.sandboxes.contracts import ExecutionRequest, OutputSpec, _alias
from src.openship.sandboxes.python_tool import PythonArguments
from src.openship.sandboxes.reports import (
    PythonExecutionReportV1,
    PythonProcessObservationV1,
    bind_python_execution_report,
)
from src.openship.sandboxes.source_versions import SourceVersionRef

from .admission import release_execution_slot, require_live_claim
from .models import ExecutionSlot, ToolAttempt, ToolOperation
from .projections import append_python_operation_outcome
from .publication import (
    ToolPublicationError,
    _lock_conversation,
    project_published_result,
)

MAX_ENCODED_REPORT_BYTES = 512 * 1024
_SAFE_FINDINGS = frozenset({
    "invalid output listing",
    "output listing exceeded limit",
    "unexpected output file",
})
_INVALID_FINDING_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


def _is_safe_finding(value: str) -> bool:
    """Allow fixed finding literals and bounded client output-validation findings."""
    if value in _SAFE_FINDINGS:
        return True
    prefix, sep, rest = value.partition(":")
    if not sep:
        return False
    if prefix in ("missing", "oversized"):
        try:
            _alias(rest)
        except ValueError:
            return False
        return True
    if prefix == "invalid":
        alias, sep2, code = rest.rpartition(":")
        if not sep2 or not _INVALID_FINDING_CODE_RE.fullmatch(code):
            return False
        if alias != "*":
            try:
                _alias(alias)
            except ValueError:
                return False
        return True
    return False


_INVALID_REPORT_ERRORS = (
    ValidationError,
    PydanticSerializationError,
    TypeError,
    ValueError,
    UnicodeError,
    RecursionError,
    OverflowError,
)


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _validate_diagnostic_availability(report: PythonExecutionReportV1) -> None:
    diagnostics = report.diagnostics
    if not diagnostics.diagnostics_available:
        if any((
            diagnostics.stdout,
            diagnostics.stderr,
            diagnostics.exception_type,
            diagnostics.exception_message,
            diagnostics.source_line is not None,
        )):
            raise ValueError("unavailable diagnostics must not contain diagnostic evidence")
        if report.findings:
            raise ValueError("unavailable diagnostics must not contain findings")
    if any(not _is_safe_finding(value) for value in report.findings):
        raise ValueError("report findings must use known safe codes")


def encode_python_report(report: PythonExecutionReportV1) -> str:
    """Serialize a valid report; caller remains responsible for redaction provenance."""
    try:
        encoded = json.dumps(
            report.model_dump(mode="json", warnings="error"),
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        if len(encoded.encode("utf-8", errors="strict")) > MAX_ENCODED_REPORT_BYTES:
            raise ValueError("encoded Python report exceeds size limit")
        # model_copy(update=...) bypasses Pydantic validation; use the decoder
        # as the single validation boundary for serialized data.
        decode_python_report(encoded)
    except _INVALID_REPORT_ERRORS:
        invalid = True
    else:
        invalid = False
    if invalid:
        raise ValueError("invalid Python execution report") from None
    return encoded


def decode_python_report(encoded: str) -> PythonExecutionReportV1:
    """Decode bounded schema-1 JSON without leaking invalid input in exceptions."""
    try:
        encoded_bytes = encoded.encode("utf-8", errors="strict")
        if len(encoded_bytes) > MAX_ENCODED_REPORT_BYTES:
            raise ValueError("encoded Python report exceeds size limit")
        data = json.loads(encoded, object_pairs_hook=_reject_duplicate_keys)
        if not isinstance(data, dict) or type(data.get("schema_version")) is not int:
            raise ValueError("schema version must be an integer")
        if data["schema_version"] != 1:
            raise ValueError("unsupported schema version")
        report = PythonExecutionReportV1.model_validate_json(encoded)
        _validate_diagnostic_availability(report)
    except _INVALID_REPORT_ERRORS:
        invalid = True
        report = None
    else:
        invalid = False
    if invalid:
        raise ValueError("invalid Python execution report") from None
    return report


_TYPED_PYTHON_OUTCOMES = ("python_exception", "process_failed", "output_invalid")
_TYPED_PYTHON_CODES = {
    "python_exception": "python_exception",
    "process_failed": "python_process_failed",
    "output_invalid": "python_output_invalid",
}
_FAILED_ENVELOPE_BYTES = 16 * 1024
_FAILED_EXCERPT_CHARS = 2_048
_TOOL_MESSAGE_MAX_CHARS = 512  # ToolFailure.message max_length (capabilities/contracts.py)


class FailedPythonReportV1(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: int = Field(ge=1, le=1)
    operation_id: UUID
    run_id: UUID
    task_id: UUID | None = None
    step_id: str | None = Field(default=None, max_length=128)
    attempt: int | None = Field(default=None, ge=1)
    outcome: str = Field(max_length=32)
    error_code: str = Field(max_length=64)
    completion_observed: bool
    exit_code: int | None
    source_artifact_id: UUID
    source_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_version_id: UUID | None = None
    diagnostics_available: bool = True
    diagnostic_excerpt: str = Field(default="", max_length=_FAILED_EXCERPT_CHARS)
    stderr_truncated: bool = False
    exception_type: str | None = Field(default=None, max_length=128)
    exception_message: str | None = Field(default=None, max_length=4096)
    findings: tuple[str, ...] = Field(default=(), max_length=8)
    diagnostic_artifact_id: UUID | None = None
    diagnostic_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    report_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    evidence_refs: tuple[str, ...] = Field(default=(), max_length=8)

    @model_validator(mode="after")
    def typed_failure_contract(self):
        if self.outcome not in _TYPED_PYTHON_OUTCOMES:
            raise ValueError("outcome outside typed python failures")
        if self.error_code != _TYPED_PYTHON_CODES[self.outcome]:
            raise ValueError("error code disagrees with the typed outcome")
        if self.completion_observed != (self.exit_code is not None):
            raise ValueError("completion certainty and exit code disagree")
        if self.outcome == "python_exception" and (
            self.exit_code in (None, 0) or self.exception_type is None
        ):
            raise ValueError("python exception requires nonzero exit and type")
        if self.outcome == "process_failed" and self.exit_code in (None, 0):
            raise ValueError("process failure requires nonzero exit")
        if self.outcome == "output_invalid" and (
            self.exit_code != 0 or not self.findings
        ):
            raise ValueError("invalid output requires zero exit and findings")
        if self.diagnostic_artifact_id is not None and (
            self.diagnostic_digest is None or self.report_digest is None
        ):
            raise ValueError("retained report requires its digest")
        return self


def _python_task_identity(db, claim, operation) -> dict:
    """Committed call-binding identity for this operation in one read."""
    task = task_for_run(db, claim.run_id)
    if task is None or task.graph_version != 6:
        return {}
    try:
        bindings = list(task_call_bindings_from_json(task.call_bindings_json))
    except (TypeError, ValueError):
        return {}
    matches = [
        item
        for item in bindings
        if item.logical_call_id == operation.logical_call_id
        and item.plan_revision == task.current_revision
    ]
    if len(matches) != 1:
        return {}
    plan_row = (
        db.query(TaskPlanRecord)
        .filter(
            TaskPlanRecord.task_id == task.id,
            TaskPlanRecord.revision == matches[0].plan_revision,
        )
        .first()
    )
    if plan_row is None:
        return {}
    return {
        "task_id": task.id,
        "plan_revision_id": plan_row.id,
        "step_id": matches[0].step_id,
        "attempt": matches[0].attempt,
        "plan_revision": matches[0].plan_revision,
    }


def _python_failure_report(db, claim, operation_id, observation, source):
    """Rebuild the backend-bound typed report from maintained-client facts."""
    from src.openship.sandboxes.tool import runtime_requirements

    operation = (
        db.query(ToolOperation)
        .filter(
            ToolOperation.id == operation_id,
            ToolOperation.run_id == claim.run_id,
            ToolOperation.capability_id == "python_execute",
        )
        .first()
    )
    if operation is None:
        raise ToolPublicationError("execution_interrupted")
    try:
        arguments = PythonArguments.model_validate_json(operation.arguments_json)
    except ValidationError:
        raise ToolPublicationError("invalid_tool_output") from None
    identity = _python_task_identity(db, claim, operation)
    request = ExecutionRequest(
        root_run_id=claim.run_id,
        operation_id=operation_id,
        requirements=runtime_requirements(),
        source=source.artifact,
        inputs=(),
        task_input_pins=(),
        parameters=dict(arguments.parameters),
        outputs=tuple(
            OutputSpec(
                alias=alias, media_type=media, kind="data"
            )
            for alias, media in sorted(arguments.output_media.items())
        ),
    )
    report = bind_python_execution_report(
        request,
        observation,
        task_id=identity.get("task_id"),
        plan_revision_id=identity.get("plan_revision_id"),
        step_id=identity.get("step_id"),
        attempt=identity.get("attempt"),
    )
    if report.outcome not in _TYPED_PYTHON_OUTCOMES:
        raise ToolPublicationError("provider_unavailable")
    return report, identity


def _diagnostic_body(report: PythonExecutionReportV1) -> bytes:
    """Retained report bytes; excludes any reference to its own artifact."""
    data = report.model_dump(mode="json", warnings="error")
    data["evidence_refs"] = []
    return canonical_json(data)


def _clip_tail(value: str, budget: int) -> tuple[str, bool]:
    if len(value) <= budget:
        return value, False
    return value[-budget:], True


def _build_failed_python_envelope(
    report: PythonExecutionReportV1,
    diagnostic: ArtifactRef | None,
    source: SourceVersionRef,
) -> dict:
    excerpt, excerpt_truncated = _clip_tail(report.diagnostics.stderr, _FAILED_EXCERPT_CHARS)
    exception_message = report.diagnostics.exception_message
    for excerpt_budget, message_budget in ((_FAILED_EXCERPT_CHARS, 4096), (1024, 512), (256, 128), (0, 0)):
        data = {
            "schema_version": 1,
            "operation_id": str(report.operation_id),
            "run_id": str(report.run_id),
            "task_id": str(report.task_id) if report.task_id is not None else None,
            "step_id": report.step_id,
            "attempt": report.attempt,
            "outcome": report.outcome,
            "error_code": _TYPED_PYTHON_CODES[report.outcome],
            "completion_observed": report.completion_observed,
            "exit_code": report.exit_code,
            "source_artifact_id": str(report.source_artifact_id),
            "source_digest": report.source_digest,
            "source_version_id": str(source.source_id) if source.source_id is not None else None,
            "diagnostics_available": report.diagnostics.diagnostics_available,
            "diagnostic_excerpt": excerpt if excerpt_budget >= _FAILED_EXCERPT_CHARS else excerpt[-excerpt_budget:] if excerpt_budget else "",
            "stderr_truncated": report.diagnostics.stderr_truncated or excerpt_truncated or (excerpt_budget < _FAILED_EXCERPT_CHARS and bool(excerpt)),
            "exception_type": report.diagnostics.exception_type,
            "exception_message": (exception_message[:message_budget] if exception_message is not None else None) if message_budget else None,
            "findings": list(report.findings),
            "diagnostic_artifact_id": str(diagnostic.id) if diagnostic is not None else None,
            "diagnostic_digest": diagnostic.sha256 if diagnostic is not None else None,
            "report_digest": diagnostic.sha256 if diagnostic is not None else None,
            "evidence_refs": [f"artifact:{diagnostic.id}:{diagnostic.sha256}"] if diagnostic is not None else [],
        }
        encoded = canonical_json(data)
        if len(encoded) <= _FAILED_ENVELOPE_BYTES:
            FailedPythonReportV1.model_validate_json(encoded)
            return data
    raise ToolPublicationError("output_limit_exceeded")


def _failure_message(envelope: FailedPythonReportV1) -> str:
    if envelope.outcome == "python_exception":
        detail = (
            f"{envelope.exception_type}: {envelope.exception_message}"
            if envelope.exception_message
            else envelope.exception_type
        )
        body = f"Python exited with code {envelope.exit_code}: {detail}"
    elif envelope.outcome == "process_failed":
        body = f"Python process exited with code {envelope.exit_code}"
    else:
        findings = ", ".join(envelope.findings)
        body = "Python exited successfully, but its declared outputs were invalid"
        if findings:
            body = f"{body}: {findings}"
    suffix = f" (source: artifact {envelope.source_artifact_id})"
    if len(body) + len(suffix) > _TOOL_MESSAGE_MAX_CHARS:
        body = body[: _TOOL_MESSAGE_MAX_CHARS - len(suffix) - 3] + "..."
    return f"{body}{suffix}"


_DIAGNOSTIC_REQUEST_NAMESPACE = UUID("7c9e5f05-4e0b-4f57-a2db-93f0d70e4d21")


def _diagnostic_request_key(operation_id: UUID) -> str:
    """Deterministic reservation key for one operation's diagnostic report."""
    return str(
        uuid5(_DIAGNOSTIC_REQUEST_NAMESPACE, f"python-diagnostic-report:{operation_id}")
    )


def stage_python_diagnostic(context, claim, operation_id, observation, source):
    """Stage the retained diagnostic report as immutable evidence.

    Store I/O happens outside ledger row locks; quota or storage blockers
    degrade to inline evidence so the typed failure still publishes.
    """
    if source is None:
        return None
    store = context.artifact_store
    if store is None:
        return None
    request_key = _diagnostic_request_key(operation_id)
    try:
        with context.session_factory() as db:
            run = require_live_claim(db, claim, lock=True)
            operation = (
                db.query(ToolOperation)
                .filter(
                    ToolOperation.id == operation_id,
                    ToolOperation.run_id == run.id,
                    ToolOperation.status == "running",
                    ToolOperation.capability_id == "python_execute",
                )
                .first()
            )
            if operation is None:
                return None
            report, _identity = _python_failure_report(
                db, claim, operation_id, observation, source
            )
            body = _diagnostic_body(report)
            digest = hashlib.sha256(body).hexdigest()
            existing = (
                db.query(Artifact)
                .filter(
                    Artifact.conversation_id == run.conversation_id,
                    Artifact.request_key == request_key,
                )
                .first()
            )
            if existing is not None:
                if (
                    existing.status == "ready"
                    and existing.sha256 == digest
                    and existing.size_bytes == len(body)
                    and existing.originating_operation_id == operation_id
                    and existing.originating_run_id == run.id
                ):
                    return ArtifactRef(
                        id=existing.id,
                        sha256=existing.sha256,
                        size_bytes=existing.size_bytes,
                        media_type=existing.media_type,
                    )
                return None
            row = reserve_artifact(
                db,
                conversation_id=run.conversation_id,
                project_id=run.project_id,
                max_bytes=len(body),
                kind="upload",
                request_key=request_key,
                display_name=f"python-report-{operation_id}.json",
                media_type="application/json",
                source="generated",
                originating_run_id=run.id,
                originating_operation_id=operation_id,
            )
            db.commit()
            artifact_id, storage_key = row.id, row.relative_storage_key
            project_id, conversation_id = run.project_id, run.conversation_id
    except (ToolPublicationError, HTTPException, SQLAlchemyError, OSError, ArtifactStorageError):
        return None
    ref = ArtifactRef(
        id=artifact_id,
        sha256=digest,
        size_bytes=len(body),
        media_type="application/json",
    )
    try:
        staged = store.stage(
            artifact_id,
            (body,),
            ref,
            project_id=project_id,
            conversation_id=conversation_id,
        )
        store.publish_file(staged, storage_key)
        return ref
    except (ArtifactStorageError, OSError):
        try:
            store.remove_staging(artifact_id, project_id, conversation_id)
            store.remove_unpublished(
                storage_key,
                expected_size=ref.size_bytes,
                expected_sha256=ref.sha256,
            )
        except ArtifactStorageError:
            pass
        with context.session_factory() as db:
            try:
                release_artifact_reservation(db, artifact_id)
                db.commit()
            except (HTTPException, ArtifactStorageError, SQLAlchemyError, OSError):
                db.rollback()
        return None


def failed_python_publication(encoded: str) -> tuple[dict, str] | None:
    """Replay a published failure envelope: bounded decode + actionable message."""
    try:
        envelope = decode_failed_python_result(encoded)
        model = FailedPythonReportV1.model_validate_json(encoded)
    except ValueError:
        return None
    return envelope, _failure_message(model)


def decode_failed_python_result(encoded: str) -> dict:
    """Decode the published failed-report envelope; fail closed on anything else."""
    try:
        encoded_bytes = encoded.encode("utf-8", errors="strict")
        if len(encoded_bytes) > _FAILED_ENVELOPE_BYTES:
            raise ValueError("python failure envelope exceeds its limit")
        data = json.loads(encoded, object_pairs_hook=_reject_duplicate_keys)
        if (
            not isinstance(data, dict)
            or type(data.get("schema_version")) is not int
            or data["schema_version"] != 1
        ):
            raise ValueError("unsupported python failure envelope")
        model = FailedPythonReportV1.model_validate_json(encoded)
    except _INVALID_REPORT_ERRORS:
        raise ValueError("invalid python failure report") from None
    return model.model_dump(mode="json")


def publish_python_report(
    db: Session,
    *,
    claim: Claim,
    operation_id: UUID,
    observation: PythonProcessObservationV1,
    source: SourceVersionRef,
) -> PublishedToolResult:
    """Atomically publish the typed failed Python result and its evidence."""
    if source is None:
        raise ToolPublicationError("provider_unavailable")
    locator = db.query(ToolOperation).filter(ToolOperation.id == operation_id).first()
    if locator is None or locator.run_id != claim.run_id:
        raise ToolPublicationError("execution_interrupted")
    if locator.status in ("succeeded", "failed", "cancelled", "interrupted"):
        return project_published_result(db, locator)
    if locator.status not in ("admitted", "dispatching", "running"):
        raise ToolPublicationError("execution_interrupted")
    conversation = _lock_conversation(db, locator.conversation_id)
    require_live_claim(db, claim, lock=True)
    operation = (
        db.query(ToolOperation)
        .filter(ToolOperation.id == locator.id)
        .with_for_update()
        .first()
    )
    if operation is None or operation.status not in ("admitted", "dispatching", "running"):
        raise ToolPublicationError("lease_lost")
    attempt = (
        db.query(ToolAttempt)
        .filter(
            ToolAttempt.operation_id == operation.id,
            ToolAttempt.fence == claim.fence,
        )
        .with_for_update()
        .first()
    )
    if attempt is None:
        raise ToolPublicationError("lease_lost")
    report, identity = _python_failure_report(
        db, claim, operation_id, observation, source
    )
    body = _diagnostic_body(report)
    report_digest = hashlib.sha256(body).hexdigest()
    staged_diagnostic = (
        db.query(Artifact)
        .filter(
            Artifact.conversation_id == operation.conversation_id,
            Artifact.project_id == operation.project_id,
            Artifact.originating_operation_id == operation.id,
            Artifact.originating_run_id == operation.run_id,
            Artifact.status == "staging",
            Artifact.request_key == _diagnostic_request_key(operation_id),
        )
        .first()
    )
    diagnostic_ref = None
    diagnostic_id = diagnostic_sha = None
    if staged_diagnostic is not None:
        ready = mark_artifact_ready(
            db,
            staged_diagnostic.id,
            ArtifactRef(
                id=staged_diagnostic.id,
                sha256=report_digest,
                size_bytes=len(body),
                media_type="application/json",
            ),
        )
        diagnostic_id, diagnostic_sha = ready.id, ready.sha256
        diagnostic_ref = ArtifactRef(
            id=ready.id,
            sha256=ready.sha256,
            size_bytes=ready.size_bytes,
            media_type=ready.media_type,
        )
    envelope = _build_failed_python_envelope(report, diagnostic_ref, source)
    result_bytes = canonical_json(envelope)
    result_digest = hashlib.sha256(result_bytes).hexdigest()
    now = datetime.now(UTC)
    operation.status = "failed"
    operation.error_code = envelope["error_code"]
    operation.result_json = result_bytes.decode("utf-8")
    operation.result_digest = result_digest
    operation.output_artifact_ids = "[]"
    operation.finished_at = now
    operation.updated_at = now
    if attempt.outcome == "started":
        attempt.outcome = "failed"
        attempt.error_code = envelope["error_code"]
        attempt.response_digest = result_digest
        attempt.finished_at = now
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
    for (staged_output_id,) in (
        db.query(Artifact.id)
        .filter(
            Artifact.originating_operation_id == operation.id,
            Artifact.status == "staging",
        )
        .all()
    ):
        release_artifact_reservation(db, staged_output_id)
    if identity:
        # The published failure is a committed outcome, so this transaction
        # settles the attempt's dispatch charges beside the slot and staging
        # reservations it already releases. The row release is the authority:
        # if the dispatch node settles the same step attempt later, it finds
        # no reservation row and stays a no-op, so each charge settles once.
        settle_dispatch_reservations(
            db,
            claim=claim,
            task_id=identity["task_id"],
            step_id=identity["step_id"],
            attempt_ordinal=identity["attempt"],
        )
        step_attempt = (
            db.query(TaskStepAttempt)
            .filter(
                TaskStepAttempt.task_id == identity["task_id"],
                TaskStepAttempt.operation_id == operation.id,
            )
            .one_or_none()
        )
        evidence_json = json.dumps(envelope["evidence_refs"])
        if step_attempt is None:
            db.add(
                TaskStepAttempt(
                    task_id=identity["task_id"],
                    run_id=claim.run_id,
                    plan_revision=identity["plan_revision"],
                    step_id=identity["step_id"],
                    ordinal=identity["attempt"],
                    graph_version=6,
                    status="failed",
                    operation_id=operation.id,
                    input_digest=operation.arguments_digest,
                    result_digest=result_digest,
                    source_version_id=source.source_id,
                    diagnostic_artifact_id=diagnostic_id,
                    diagnostic_digest=diagnostic_sha,
                    evidence_json=evidence_json,
                    finished_at=now,
                )
            )
        else:
            step_attempt.status = "failed"
            if step_attempt.input_digest is None:
                step_attempt.input_digest = operation.arguments_digest
            if step_attempt.source_version_id is None and source.source_id is not None:
                step_attempt.source_version_id = source.source_id
            step_attempt.result_digest = result_digest
            step_attempt.diagnostic_artifact_id = diagnostic_id
            step_attempt.diagnostic_digest = diagnostic_sha
            step_attempt.evidence_json = evidence_json
            step_attempt.finished_at = now
    append_event(
        db,
        conversation.id,
        operation.run_id,
        "tool.failed",
        {
            "schema_version": 1,
            "operation_id": str(operation.id),
            "attempt_id": str(attempt.id),
            "capability_id": operation.capability_id,
            "status": "failed",
            "error_code": operation.error_code,
            "outcome": report.outcome,
            "exit_code": report.exit_code,
            "source_artifact_id": str(report.source_artifact_id),
            "source_digest": report.source_digest,
            "diagnostic_artifact_id": str(diagnostic_id) if diagnostic_id is not None else None,
            "diagnostic_digest": diagnostic_sha,
            "report_digest": report_digest if diagnostic_id is not None else None,
            "result_digest": result_digest,
            "diagnostic_excerpt": envelope["diagnostic_excerpt"],
            "evidence_refs": envelope["evidence_refs"],
        },
    )
    db.flush()
    published_model = FailedPythonReportV1.model_validate_json(
        operation.result_json
    )
    append_python_operation_outcome(db, operation=operation)
    return PublishedToolResult(
        operation_id=operation.id,
        status="failed",
        result=envelope,
        artifacts=(),
        error=ToolFailure(
            code=envelope["error_code"],
            message=_failure_message(published_model),
        ),
    )
