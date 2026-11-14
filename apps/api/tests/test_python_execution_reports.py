import hashlib
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.providers.control import InvocationControl
from src.openship.sandboxes.client import OpenSandboxClient, SandboxUnavailable
from src.openship.sandboxes.contracts import (
    ExecutionRequest,
    OutputSpec,
    PreparedFiles,
    RuntimeRequirements,
    SandboxHandle,
)
from src.openship.sandboxes.reports import (
    DiagnosticSummaryV1,
    PythonExecutionReportV1,
    PythonProcessObservationV1,
    bind_python_execution_report,
    model_failure_envelope,
)


def _request(outputs=()):
    source = b"print('script')"
    return ExecutionRequest(
        root_run_id=uuid4(), operation_id=uuid4(),
        requirements=RuntimeRequirements(
            provider_id="local", profile_id="py", image="python:3",
            dependency_identity="none",
        ),
        source=ArtifactRef(
            id=uuid4(), sha256=hashlib.sha256(source).hexdigest(),
            size_bytes=len(source), media_type="text/plain",
        ),
        inputs=(), parameters={}, outputs=outputs,
    ), source


async def _execute_report(
    events, outputs=(), *, listing=None, listing_content=None,
    download_status=200, download_content=b"", download_headers=None,
    ping_status=None,
):
    request, source = _request(outputs)
    handle = SandboxHandle(
        provider_id="local", sandbox_id="sbx-1",
        requirements_key=request.requirements.key,
        expires_at=datetime.now(UTC) + timedelta(minutes=30),
    )

    def handler(req):
        if req.url.path.endswith("/ping") and ping_status is not None:
            return httpx.Response(ping_status)
        if req.url.path.endswith("/command"):
            if isinstance(events, httpx.AsyncByteStream):
                return httpx.Response(200, stream=events)
            return httpx.Response(200, content=events)
        if req.url.path.endswith("/directories/list"):
            if listing_content is not None:
                return httpx.Response(200, content=listing_content)
            if listing == "valid-chart":
                return httpx.Response(200, json=[{
                    "path": req.url.params["path"] + "/chart.png",
                    "type": "file", "size": 9,
                }])
            if listing == "oversized-chart":
                return httpx.Response(200, json=[{
                    "path": req.url.params["path"] + "/chart.png",
                    "type": "file", "size": 4 * 1024 * 1024 + 1,
                }])
            return httpx.Response(200, json=listing or [])
        if req.url.path.endswith("/files/download"):
            return httpx.Response(
                download_status, content=download_content, headers=download_headers,
            )
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        try:
            result = await OpenSandboxClient(
                "http://sandbox.test", "synthetic-test-key", http=http,
            ).execute(
                handle, request, PreparedFiles(source=source, inputs={}),
                InvocationControl(), diagnostics_mode="typed",
            )
        except SandboxUnavailable as failure:
            return None, failure.execution_report
    return result, PythonExecutionReportV1.model_validate_json(json.dumps(result.execution_report))


@pytest.mark.asyncio
async def test_keyerror_retains_exit_and_traceback():
    event = {
        "type": "stderr",
        "text": 'Traceback (most recent call last):\n  File "main.py", line 7, in <module>\nKeyError: temperature\n',
    }
    result, value = await _execute_report(
        (json.dumps(event) + '\n{"type":"execution_complete","exit_code":1}\n').encode()
    )
    assert result.completion_observed and value.exit_code == 1
    assert value.outcome == "python_exception"
    assert value.diagnostics.exception_type == "KeyError"
    assert value.diagnostics.source_line == 7


@pytest.mark.asyncio
async def test_sys_exit_two_is_process_failed():
    _, value = await _execute_report(b'{"type":"execution_complete","exit_code":2}\n')
    assert value.completion_observed and value.exit_code == 2
    assert value.outcome == "process_failed"


@pytest.mark.asyncio
async def test_zero_exit_missing_chart_is_output_invalid():
    _, value = await _execute_report(
        b'{"type":"execution_complete","exit_code":0}\n',
        (OutputSpec(alias="chart.png", media_type="image/png", kind="data"),),
    )
    assert value.outcome == "output_invalid"
    assert "chart.png" in value.findings[0]


@pytest.mark.asyncio
async def test_truncated_diagnostics_do_not_erase_completion():
    event = {"type": "stderr", "text": "x" * (300 * 1024)}
    result, value = await _execute_report(
        (json.dumps(event) + '\n{"type":"execution_complete","exit_code":1}\n').encode()
    )
    assert result.completion_observed and value.exit_code == 1
    assert value.completion_observed and value.diagnostics.stderr_truncated
    assert len(model_failure_envelope(value)) <= 16 * 1024


@pytest.mark.asyncio
async def test_provider_error_event_does_not_override_later_terminal_failure():
    event = {"type": "error", "error": {"message": "synthetic"}}
    _, report = await _execute_report(
        (json.dumps(event) + '\n{"type":"execution_complete","exit_code":2}\n').encode()
    )
    assert report.outcome == "process_failed"
    assert report.completion_observed and report.exit_code == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stream",
    [
        b'{"type":"execution_complete","exit_code":"1"}\n',
        b'{"type":"execution_complete","exit_code":1}\n{not-json}\n',
        (
            b'{"type":"execution_complete","exit_code":1}\n'
            b'{"type":"execution_complete","exit_code":1}\n'
        ),
        (
            b'{"type":"execution_complete","exit_code":1}\n'
            b'{"type":"stdout","text":"late"}\n'
        ),
        b'{"type":"stderr","text":"partial traceback"}\n',
    ],
)
async def test_malformed_or_missing_completion_is_uncertain_with_partial_diagnostics(stream):
    _, report = await _execute_report(stream)
    assert report.outcome == "execution_uncertain"
    assert not report.completion_observed and report.exit_code is None
    if b"partial traceback" in stream:
        assert "partial traceback" in report.diagnostics.stderr


@pytest.mark.asyncio
async def test_malformed_output_listing_is_output_invalid_after_known_completion():
    _, report = await _execute_report(
        b'{"type":"execution_complete","exit_code":0}\n',
        (OutputSpec(alias="chart.png", media_type="image/png", kind="data"),),
        listing_content=b"{malformed",
    )
    assert report.outcome == "output_invalid"
    assert report.completion_observed and report.exit_code == 0
    assert "listing" in report.findings[0]


@pytest.mark.asyncio
async def test_invalid_declared_chart_is_output_invalid_after_download():
    _, report = await _execute_report(
        b'{"type":"execution_complete","exit_code":0}\n',
        (OutputSpec(alias="chart.png", media_type="image/png", kind="data"),),
        listing="valid-chart", download_content=b"bad-image",
    )
    assert report.outcome == "output_invalid"
    assert report.completion_observed and report.exit_code == 0
    assert any("chart.png" in finding for finding in report.findings)


@pytest.mark.asyncio
async def test_download_transport_failure_is_infrastructure_failure_after_known_completion():
    _, report = await _execute_report(
        b'{"type":"execution_complete","exit_code":0}\n',
        (OutputSpec(alias="chart.png", media_type="image/png", kind="data"),),
        listing="valid-chart", download_status=503,
    )
    assert report.outcome == "infrastructure_failed"
    assert report.completion_observed and report.exit_code == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("listing", "download_status", "download_content", "download_headers", "outcome"),
    [
        ("valid-chart", 200, b"", None, "infrastructure_failed"),
        ("valid-chart", 200, b"x", {"Content-Encoding": "gzip"}, "infrastructure_failed"),
        (
            "valid-chart", 200, b"x" * (4 * 1024 * 1024 + 1), None,
            "output_invalid",
        ),
        ("oversized-chart", 200, b"", None, "output_invalid"),
    ],
)
async def test_output_transfer_dispositions_keep_observed_process_completion(
    listing, download_status, download_content, download_headers, outcome,
):
    _, report = await _execute_report(
        b'{"type":"execution_complete","exit_code":0}\n',
        (OutputSpec(alias="chart.png", media_type="image/png", kind="data"),),
        listing=listing, download_status=download_status,
        download_content=download_content, download_headers=download_headers,
    )
    assert report.outcome == outcome
    assert report.completion_observed and report.exit_code == 0


@pytest.mark.asyncio
async def test_pre_dispatch_failure_is_infrastructure_not_uncertainty():
    _, report = await _execute_report(b"", ping_status=500)
    assert report.outcome == "infrastructure_failed"
    assert not report.completion_observed and report.exit_code is None


@pytest.mark.asyncio
async def test_post_dispatch_transport_failure_keeps_partial_sanitized_diagnostics():
    class InterruptedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"type":"stderr","text":"partial token=secret"}\n'
            raise httpx.ReadError("synthetic transport failure")

        async def aclose(self):
            return None

    _, report = await _execute_report(InterruptedStream())
    assert report.outcome == "execution_uncertain"
    assert not report.completion_observed
    assert "partial" in report.diagnostics.stderr
    assert "secret" not in report.diagnostics.stderr


@pytest.mark.asyncio
async def test_model_envelope_with_unicode_and_escaped_fields_stays_bounded_and_keeps_refs():
    _, value = await _execute_report(b'{"type":"execution_complete","exit_code":2}\n')
    value = value.model_copy(update={
        "diagnostics": DiagnosticSummaryV1(
            stdout="é\\\n" * 5_000, stderr="\x00" * 40_000,
        ),
    })
    value = value.model_copy(update={
        "evidence_refs": ("ref:" + "界" * 10_000,),
        "findings": ("bad:" + "é" * 10_000,),
    })
    encoded = model_failure_envelope(value)
    assert len(encoded) <= 16 * 1024
    decoded = __import__("json").loads(encoded)
    assert decoded["evidence_refs"]
    assert decoded["diagnostics"]["stderr_truncated"]
    assert decoded["findings"]
    assert decoded["envelope_truncated"]


def test_process_observation_preserves_findings_and_redaction_flags():
    import pytest
    from pydantic import ValidationError

    from src.openship.sandboxes.contracts import ExecutionResult
    from src.openship.sandboxes.reports import observe_python_process

    observation = observe_python_process(ExecutionResult(
        exit_code=0, stdout="", stderr="", outputs={},
        output_findings=("missing:chart.png",), stderr_redacted=True,
    ))
    assert observation.output_findings == ("missing:chart.png",)
    assert observation.stderr_redacted
    with pytest.raises(ValidationError):
        PythonProcessObservationV1(
            completion_observed=True, dispatch_possible=True, exit_code=0,
            task_id=uuid4(),
        )


def test_report_rejects_completion_with_unknown_exit_code():
    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        PythonExecutionReportV1(
            operation_id=uuid4(), run_id=uuid4(), source_artifact_id=uuid4(),
            source_digest="a" * 64, outcome="process_failed",
            completion_observed=True, exit_code=None,
            diagnostics=DiagnosticSummaryV1(),
        )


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
        completion_observed=True, dispatch_possible=True, exit_code=0, stdout="", stderr=""
    )
    report = bind_python_execution_report(
        request, observed, findings=("missing:chart.png",)
    )
    assert report.operation_id == operation_id
    assert report.run_id == run_id
    assert report.source_artifact_id == source_id
    assert report.source_digest == "b" * 64
    assert report.outcome == "output_invalid"
