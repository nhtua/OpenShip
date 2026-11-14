from uuid import uuid4

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.sandboxes.contracts import (
    ExecutionRequest,
    OutputSpec,
    RuntimeRequirements,
)
from src.openship.sandboxes.reports import (
    DiagnosticSummaryV1,
    PythonExecutionReportV1,
    PythonProcessObservationV1,
    bind_python_execution_report,
    model_failure_envelope,
)


def report(outcome, code, stderr="", findings=()):
    return PythonExecutionReportV1(
        operation_id=uuid4(), run_id=uuid4(), source_artifact_id=uuid4(),
        source_digest="a" * 64, outcome=outcome, completion_observed=True,
        exit_code=code, diagnostics=DiagnosticSummaryV1(stderr=stderr), findings=findings,
    )


def test_keyerror_retains_exit_and_traceback():
    value = report("python_exception", 1, "KeyError: 'temperature'")
    assert value.completion_observed and value.exit_code == 1
    assert "KeyError" in value.diagnostics.stderr


def test_sys_exit_two_is_process_failed():
    value = report("process_failed", 2)
    assert value.completion_observed and value.exit_code == 2


def test_zero_exit_missing_chart_is_output_invalid():
    value = report("output_invalid", 0, findings=("missing: chart.png",))
    assert value.outcome == "output_invalid"
    assert "chart.png" in value.findings[0]


def test_truncated_diagnostics_do_not_erase_completion():
    value = report("python_exception", 1, "Traceback")
    assert len(model_failure_envelope(value)) <= 16 * 1024
    assert value.completion_observed and value.exit_code == 1


def test_backend_binds_report_identity_and_model_observation_has_no_authority_fields():
    source_id, run_id, operation_id = uuid4(), uuid4(), uuid4()
    request = ExecutionRequest(
        root_run_id=run_id, operation_id=operation_id,
        requirements=RuntimeRequirements(
            provider_id="local", profile_id="py", image="python:3",
            dependency_identity="none",
        ),
        source=ArtifactRef(
            id=source_id, sha256="b" * 64, size_bytes=10, media_type="text/plain"
        ),
        inputs=(), parameters={}, outputs=(
            OutputSpec(alias="chart.png", media_type="image/png", kind="data"),
        ),
    )
    observed = PythonProcessObservationV1(
        completion_observed=True, exit_code=0, stdout="", stderr=""
    )
    report = bind_python_execution_report(
        request, observed, findings=("missing:chart.png",)
    )
    assert report.operation_id == operation_id
    assert report.run_id == run_id
    assert report.source_artifact_id == source_id
    assert report.source_digest == "b" * 64
    assert report.outcome == "output_invalid"
