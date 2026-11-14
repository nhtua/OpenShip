"""Typed, versioned reports for Python sandbox execution."""

import json
from typing import Literal
from uuid import UUID

from pydantic import Field

from .contracts import Contract, ExecutionRequest, ExecutionResult


class PythonProcessObservationV1(Contract):
    """Client-observed facts; contains no authority or identity assignments."""

    completion_observed: bool
    exit_code: int | None
    stdout: str = ""
    stderr: str = ""
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    infrastructure_error: str | None = None


class DiagnosticSummaryV1(Contract):
    stdout: str = ""
    stderr: str = ""
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    exception_type: str | None = None
    exception_message: str | None = None
    source_line: int | None = None


class PythonExecutionReportV1(Contract):
    schema_version: Literal[1] = 1
    operation_id: UUID
    run_id: UUID
    task_id: UUID | None = None
    plan_revision_id: UUID | None = None
    step_id: str | None = None
    attempt: int | None = Field(default=None, ge=1)
    source_artifact_id: UUID
    source_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    outcome: Literal[
        "succeeded", "python_exception", "process_failed", "output_invalid",
        "infrastructure_failed", "execution_uncertain",
    ]
    completion_observed: bool
    exit_code: int | None
    diagnostics: DiagnosticSummaryV1
    findings: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()


def model_failure_envelope(report: PythonExecutionReportV1) -> bytes:
    """Return a bounded model-visible report envelope."""
    data = report.model_dump(mode="json")
    # Keep the bounded diagnostics useful by preferentially clipping their heads.
    encoded = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode()
    if len(encoded) <= 16 * 1024:
        return encoded
    diagnostics = data["diagnostics"]
    diagnostics["stdout"] = ""
    diagnostics["stderr"] = diagnostics["stderr"][-4096:]
    diagnostics["stdout_truncated"] = True
    diagnostics["stderr_truncated"] = True
    encoded = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode()
    if len(encoded) > 16 * 1024:
        data["findings"] = []
        data["evidence_refs"] = []
        encoded = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode()
    return encoded


def bind_python_execution_report(
    request: ExecutionRequest,
    observation: PythonProcessObservationV1,
    *,
    findings: tuple[str, ...] = (),
    task_id: UUID | None = None,
    plan_revision_id: UUID | None = None,
    step_id: str | None = None,
    attempt: int | None = None,
) -> PythonExecutionReportV1:
    """Backend binds authority-bearing identity after execution dispatch."""
    if not observation.completion_observed:
        outcome = "execution_uncertain"
    elif observation.infrastructure_error:
        outcome = "infrastructure_failed"
    elif findings:
        outcome = "output_invalid"
    elif observation.exit_code == 0:
        outcome = "succeeded"
    elif "Traceback" in observation.stderr:
        outcome = "python_exception"
    else:
        outcome = "process_failed"
    return PythonExecutionReportV1(
        operation_id=request.operation_id,
        run_id=request.root_run_id,
        task_id=task_id,
        plan_revision_id=plan_revision_id,
        step_id=step_id,
        attempt=attempt,
        source_artifact_id=request.source.id,
        source_digest=request.source.sha256,
        outcome=outcome,
        completion_observed=observation.completion_observed,
        exit_code=observation.exit_code,
        diagnostics=DiagnosticSummaryV1(
            stdout=observation.stdout,
            stderr=observation.stderr,
            stdout_truncated=observation.stdout_truncated,
            stderr_truncated=observation.stderr_truncated,
        ),
        findings=findings,
    )


def observe_python_process(result: ExecutionResult) -> PythonProcessObservationV1:
    """Convert transport output to client-owned facts, excluding identity."""
    return PythonProcessObservationV1(
        completion_observed=result.completion_observed,
        exit_code=result.exit_code,
        stdout=result.stdout,
        stderr=result.stderr,
        stdout_truncated=result.stdout_truncated,
        stderr_truncated=result.stderr_truncated,
        infrastructure_error=result.infrastructure_error,
    )
