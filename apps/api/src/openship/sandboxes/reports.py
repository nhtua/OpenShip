"""Typed, versioned reports for Python sandbox execution."""

import json
import re
from typing import Literal
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from .contracts import Contract, ExecutionRequest, ExecutionResult
from .source_versions import SourceVersionRef

_TRACE_FILE = re.compile(r'File "[^"\n]+", line (\d+)')
_EXCEPTION = re.compile(r"^([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\s*:\s*(.*)$")
_BARE_EXCEPTION = re.compile(r"^([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)$")


class PythonProcessObservationV1(Contract):
    """Client-observed facts; contains no authority or identity assignments."""

    completion_observed: bool
    dispatch_possible: bool = False
    exit_code: int | None
    stdout: str = Field(default="", max_length=256 * 1024)
    stderr: str = Field(default="", max_length=256 * 1024)
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    stdout_redacted: bool = False
    stderr_redacted: bool = False
    diagnostics_available: bool = True
    infrastructure_error: str | None = Field(default=None, max_length=128)
    output_findings: tuple[str, ...] = Field(default=(), max_length=8)

    @field_validator("output_findings")
    @classmethod
    def findings_are_bounded(cls, values):
        if any(len(value.encode("utf-8")) > 512 for value in values):
            raise ValueError("output finding exceeds its byte bound")
        return values

    @model_validator(mode="after")
    def completion_is_consistent(self):
        if self.completion_observed != (self.exit_code is not None):
            raise ValueError("completion certainty and exit code disagree")
        if self.completion_observed and not self.dispatch_possible:
            raise ValueError("completion cannot be observed before dispatch")
        if self.output_findings and (not self.completion_observed or self.exit_code != 0):
            raise ValueError("output findings require an observed zero exit")
        if len(self.stdout.encode("utf-8")) + len(self.stderr.encode("utf-8")) > 256 * 1024:
            raise ValueError("diagnostics exceed the combined byte bound")
        return self


class DiagnosticSummaryV1(Contract):
    stdout: str = Field(default="", max_length=256 * 1024)
    stderr: str = Field(default="", max_length=256 * 1024)
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    stdout_redacted: bool = False
    stderr_redacted: bool = False
    diagnostics_available: bool = True
    exception_type: str | None = Field(default=None, max_length=128)
    exception_message: str | None = Field(default=None, max_length=4096)
    source_line: int | None = Field(default=None, ge=1, le=2_147_483_647)

    @model_validator(mode="after")
    def combined_byte_bound(self):
        if len(self.stdout.encode("utf-8")) + len(self.stderr.encode("utf-8")) > 256 * 1024:
            raise ValueError("diagnostics exceed the combined byte bound")
        return self


class PythonExecutionReportV1(Contract):
    schema_version: Literal[1] = 1
    operation_id: UUID
    run_id: UUID
    task_id: UUID | None = None
    plan_revision_id: UUID | None = None
    step_id: str | None = Field(default=None, max_length=128)
    attempt: int | None = Field(default=None, ge=1, le=2_147_483_647)
    source_artifact_id: UUID
    source_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    outcome: Literal[
        "succeeded", "python_exception", "process_failed", "output_invalid",
        "infrastructure_failed", "execution_uncertain",
    ]
    infrastructure_reason: Literal[
        "sandbox_unavailable", "output_evidence_unavailable",
        "output_encoding_unsupported", "output_transfer_incomplete",
        "output_transfer_limit",
    ] | None = None
    completion_observed: bool
    exit_code: int | None
    diagnostics: DiagnosticSummaryV1
    findings: tuple[str, ...] = Field(default=(), max_length=8)
    evidence_refs: tuple[str, ...] = Field(default=(), max_length=8)
    envelope_truncated: bool = False
    evidence_refs_omitted: bool = False

    @field_validator("findings")
    @classmethod
    def references_are_bounded(cls, values):
        if any(len(value.encode("utf-8")) > 512 for value in values):
            raise ValueError("report reference exceeds its byte bound")
        return values

    @field_validator("evidence_refs")
    @classmethod
    def evidence_references_are_validated(cls, values):
        if any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", value) for value in values):
            raise ValueError("invalid evidence reference")
        return values

    @model_validator(mode="after")
    def completion_is_consistent(self):
        if self.completion_observed != (self.exit_code is not None):
            raise ValueError("completion certainty and exit code disagree")
        if self.outcome == "execution_uncertain" and self.completion_observed:
            raise ValueError("uncertain execution cannot have observed completion")
        if self.task_id is not None and (
            self.plan_revision_id is None or not self.step_id or self.attempt is None
        ):
            raise ValueError("task reports require complete step and attempt identity")
        if self.task_id is None and any(
            value is not None for value in (self.plan_revision_id, self.step_id, self.attempt)
        ):
            raise ValueError("non-task reports cannot carry partial task identity")
        if (
            self.outcome in ("succeeded", "python_exception", "process_failed", "output_invalid")
            and not self.completion_observed
        ):
            raise ValueError("process outcome requires observed completion")
        if self.outcome == "succeeded" and (self.exit_code != 0 or self.findings):
            raise ValueError("successful report requires zero exit and no findings")
        if self.outcome == "python_exception" and self.exit_code in (None, 0):
            raise ValueError("Python exception requires nonzero exit")
        if self.outcome == "process_failed" and self.exit_code in (None, 0):
            raise ValueError("process failure requires nonzero exit")
        if self.outcome == "output_invalid" and (self.exit_code != 0 or not self.findings):
            raise ValueError("invalid output requires zero exit and findings")
        if self.outcome not in ("infrastructure_failed", "execution_uncertain") and self.infrastructure_reason:
            raise ValueError("only infrastructure outcomes may carry an infrastructure reason")
        if self.outcome == "infrastructure_failed" and self.infrastructure_reason is None:
            raise ValueError("infrastructure failure requires a bounded reason code")
        if self.outcome == "execution_uncertain" and self.infrastructure_reason is not None:
            raise ValueError("uncertain execution cannot claim an infrastructure disposition")
        return self


def model_failure_envelope(report: PythonExecutionReportV1) -> bytes:
    """Return a bounded model-visible report envelope."""
    data = report.model_dump(mode="json")
    diagnostics = data["diagnostics"]
    changed = False

    def clip_json(value: str, encoded_budget: int, *, tail: bool = False) -> str:
        low, high = 0, len(value)
        while low < high:
            middle = (low + high + 1) // 2
            candidate = value[-middle:] if tail else value[:middle]
            size = len(json.dumps(candidate, ensure_ascii=False).encode("utf-8"))
            if size <= encoded_budget:
                low = middle
            else:
                high = middle - 1
        return value[-low:] if tail and low else value[:low]

    for field, encoded_budget, keep_tail in (
        ("stdout", 1024, False), ("stderr", 6000, True),
        ("exception_message", 512, False), ("exception_type", 512, False),
    ):
        value = diagnostics.get(field)
        if value is None:
            continue
        clipped = clip_json(value, encoded_budget, tail=keep_tail)
        if clipped != value:
            diagnostics[field] = clipped
            diagnostics["stderr_truncated" if field != "stdout" else "stdout_truncated"] = True
            changed = True

    def bounded_values(values: list[str]) -> list[str]:
        nonlocal changed
        result = []
        for value in values[:8]:
            clipped = clip_json(value, 240)
            changed |= clipped != value
            result.append(clipped)
        changed |= len(values) > 8
        return result

    data["findings"] = [
        *bounded_values(data["findings"])
    ]
    # Evidence references are identifiers: never clip an identifier into a
    # different, unusable value. The contract validates their syntax/length;
    # omit whole references only if a future schema expansion exhausts budget.
    data["evidence_refs"] = list(data["evidence_refs"])
    step_id = data.get("step_id")
    if step_id is not None:
        clipped = clip_json(step_id, 512)
        changed |= clipped != step_id
        data["step_id"] = clipped
    data["envelope_truncated"] = data["envelope_truncated"] or changed
    encoded = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(encoded) > 16 * 1024:
        data["evidence_refs"] = []
        data["evidence_refs_omitted"] = bool(report.evidence_refs)
        data["envelope_truncated"] = True
        encoded = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(encoded) > 16 * 1024:
        raise ValueError("bounded report metadata exceeds model envelope limit")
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
    findings = (*observation.output_findings, *findings)
    if not observation.completion_observed:
        outcome = "execution_uncertain" if observation.dispatch_possible else "infrastructure_failed"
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
    infrastructure_reason = None
    if outcome == "infrastructure_failed":
        infrastructure_reason = {
            "unsupported sandbox response encoding": "output_encoding_unsupported",
            "incomplete sandbox output": "output_transfer_incomplete",
            "sandbox output exceeded limit": "output_transfer_limit",
            "output evidence unavailable": "output_evidence_unavailable",
        }.get(
            observation.infrastructure_error,
            "sandbox_unavailable" if not observation.dispatch_possible
            else "output_evidence_unavailable",
        )
    exception_type = exception_message = None
    exception_message_truncated = False
    exception_type_truncated = False
    source_line = None
    if outcome == "python_exception":
        lines = observation.stderr.splitlines()
        for line in reversed(lines):
            match = _EXCEPTION.match(line.strip())
            if match:
                exception_type, exception_message = match.groups()
            elif line and not line[0].isspace() and line.rstrip() != "Traceback":
                bare = _BARE_EXCEPTION.match(line.rstrip())
                if bare:
                    exception_type, exception_message = bare.group(1), ""
            if exception_type is not None:
                exception_type_truncated = len(exception_type) > 128
                exception_type = exception_type[:128]
                exception_message_truncated = len(exception_message) > 4096
                exception_message = exception_message[:4096]
                break
        if exception_type is None:
            # FailedPythonReportV1 requires an exception_type for python_exception;
            # fall back to process_failed when stderr mentions Traceback without one.
            outcome = "process_failed"
        for line in reversed(lines):
            match = _TRACE_FILE.search(line)
            if match and len(match.group(1)) <= 10:
                parsed_line = int(match.group(1))
                if 1 <= parsed_line <= 2_147_483_647:
                    source_line = parsed_line
                break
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
        infrastructure_reason=infrastructure_reason,
        completion_observed=observation.completion_observed,
        exit_code=observation.exit_code,
        diagnostics=DiagnosticSummaryV1(
            stdout=observation.stdout,
            stderr=observation.stderr,
            stdout_truncated=observation.stdout_truncated,
            stdout_redacted=observation.stdout_redacted,
            stderr_redacted=observation.stderr_redacted,
            diagnostics_available=observation.diagnostics_available,
            exception_type=exception_type,
            exception_message=exception_message,
            source_line=source_line,
            stderr_truncated=(
                observation.stderr_truncated or exception_message_truncated
                or exception_type_truncated
            ),
        ),
        findings=tuple(findings),
    )


def observe_python_process(result: ExecutionResult) -> PythonProcessObservationV1:
    """Convert transport output to client-owned facts, excluding identity."""
    return PythonProcessObservationV1(
        completion_observed=result.completion_observed,
        dispatch_possible=True,
        exit_code=result.exit_code,
        stdout=result.stdout,
        stderr=result.stderr,
        stdout_truncated=result.stdout_truncated,
        stderr_truncated=result.stderr_truncated,
        stdout_redacted=result.stdout_redacted,
        stderr_redacted=result.stderr_redacted,
        diagnostics_available=result.diagnostics_available,
        infrastructure_error=result.infrastructure_error,
        output_findings=result.output_findings,
    )


class PythonToolFailure(Exception):
    """Typed failed Python payload raised at the v6 tool boundary.

    A known process/output failure is evidence, not an availability failure:
    the gateway publishes this carrier as a failed tool result with ``report``
    (backend-bound identity and outcome) instead of collapsing it to
    ``provider_unavailable``. ``observation`` keeps the client-owned facts that
    carry no authority fields, and ``source`` is the captured source version
    reference once production capture precedes dispatch.
    """

    def __init__(self, report, observation, source=None):
        super().__init__("the python execution produced a typed failure report")
        self.report = report
        self.observation = observation
        self.source: SourceVersionRef | None = source
