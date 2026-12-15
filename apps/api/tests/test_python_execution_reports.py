import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest

import src.openship.sandboxes.diagnostics as sandbox_diagnostics
from src.openship.artifacts.contracts import ArtifactRef
from src.openship.providers.control import InvocationControl
from src.openship.providers.errors import ProviderError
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
    ping_status=None, listing_stream=None,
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
            if listing_stream is not None:
                return httpx.Response(200, stream=listing_stream)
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
    assert value.completion_observed and not value.diagnostics.diagnostics_available
    assert len(model_failure_envelope(value)) <= 16 * 1024


@pytest.mark.asyncio
async def test_unavailable_rayloc_discards_diagnostics_but_keeps_completion(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(sandbox_diagnostics.shutil, "which", lambda _name: None)
    monkeypatch.setenv("PATH", str(tmp_path))
    event = {
        "type": "stderr",
        "text": "Traceback (most recent call last):\nKeyError: hidden\n",
    }
    result, report = await _execute_report(
        (json.dumps(event) + '\n{"type":"execution_complete","exit_code":1}\n').encode()
    )

    assert result.completion_observed and report.exit_code == 1
    assert report.outcome == "process_failed"
    assert not report.diagnostics.diagnostics_available
    assert report.diagnostics.stderr == ""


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
async def test_trailing_partial_frame_marks_client_command_uncertain():
    request, source = _request()
    handle = SandboxHandle(
        provider_id="local", sandbox_id="sbx-1",
        requirements_key=request.requirements.key,
        expires_at=datetime.now(UTC) + timedelta(minutes=30),
    )
    events = (
        b'{"type":"execution_complete","exit_code":0}\n'
        b'{"type":"stdout","text":"trailing'
    )

    def handler(req):
        if req.url.path.endswith("/command"):
            return httpx.Response(200, content=events)
        return httpx.Response(200, json=[])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = OpenSandboxClient("http://sandbox.test", "synthetic-key", http=http)
        with pytest.raises(SandboxUnavailable):
            await client.execute(
                handle, request, PreparedFiles(source=source, inputs={}),
                InvocationControl(), diagnostics_mode="typed",
            )
    assert client.command_uncertain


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
async def test_invalid_output_listing_type_preserves_completion_as_finding():
    _, report = await _execute_report(
        b'{"type":"execution_complete","exit_code":0}\n',
        (OutputSpec(alias="chart.png", media_type="image/png", kind="data"),),
        listing_content=b'{"not":"a list"}',
    )
    assert report.completion_observed and report.exit_code == 0
    assert report.outcome == "output_invalid"


@pytest.mark.asyncio
async def test_control_stop_after_completion_does_not_fabricate_or_erase_completion():
    request, source = _request()
    handle = SandboxHandle(
        provider_id="local", sandbox_id="sbx-1",
        requirements_key=request.requirements.key,
        expires_at=datetime.now(UTC) + timedelta(minutes=30),
    )
    stopped = False

    async def handler(req):
        nonlocal stopped
        if req.url.path.endswith("/command"):
            stopped = True
            return httpx.Response(200, content=b'{"type":"execution_complete","exit_code":0}\n')
        await asyncio.sleep(0)
        return httpx.Response(200, json=[])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = OpenSandboxClient("http://sandbox.test", "synthetic-key", http=http)
        with pytest.raises(ProviderError) as stopped_error:
            await client.execute(
                handle, request, PreparedFiles(source=source, inputs={}),
                InvocationControl(stop=lambda: stopped), diagnostics_mode="typed",
            )
    assert client.command_uncertain is False
    stopped_report = stopped_error.value.execution_report
    # Typed-carrier invariant: the raised failure carries a model on every
    # stop-after-completion timing path, never a dumped dict.
    assert isinstance(stopped_report, PythonExecutionReportV1)
    assert stopped_report.completion_observed and stopped_report.exit_code == 0
    assert stopped_report.outcome == "infrastructure_failed"


@pytest.mark.asyncio
async def test_long_synthetic_exception_type_does_not_erase_completion():
    exception_name = "E" * 200
    event = {
        "type": "stderr",
        "text": f"Traceback (most recent call last):\n{exception_name}: safe\n",
    }
    _, report = await _execute_report(
        (json.dumps(event) + '\n{"type":"execution_complete","exit_code":1}\n').encode()
    )
    assert report.completion_observed and report.exit_code == 1
    assert report.outcome == "python_exception"
    assert len(report.diagnostics.exception_type) <= 128
    assert report.diagnostics.stderr_truncated


@pytest.mark.asyncio
async def test_zero_traceback_line_does_not_erase_observed_completion():
    event = {
        "type": "stderr",
        "text": 'Traceback (most recent call last):\n  File "main.py", line 0, in <module>\nValueError: synthetic\n',
    }
    _, report = await _execute_report(
        (json.dumps(event) + '\n{"type":"execution_complete","exit_code":1}\n').encode()
    )
    assert report.completion_observed and report.exit_code == 1
    assert report.outcome == "python_exception"
    assert report.diagnostics.source_line is None


@pytest.mark.asyncio
async def test_many_unexpected_outputs_are_capped_with_overflow_finding():
    request, source = _request()
    handle = SandboxHandle(
        provider_id="local", sandbox_id="sbx-1",
        requirements_key=request.requirements.key,
        expires_at=datetime.now(UTC) + timedelta(minutes=30),
    )
    def handler(req):
        if req.url.path.endswith("/command"):
            return httpx.Response(200, content=b'{"type":"execution_complete","exit_code":0}\n')
        if req.url.path.endswith("/directories/list"):
            paths = [{"path": f"/outputs/untrusted-{i}", "type": "file", "size": 1}
                     for i in range(100)]
            return httpx.Response(200, json=paths)
        return httpx.Response(200, json=[])
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        result = await OpenSandboxClient(
            "http://sandbox.test", "synthetic-key", http=http,
        ).execute(
            handle, request, PreparedFiles(source=source, inputs={}),
            InvocationControl(), diagnostics_mode="typed",
        )
    report = PythonExecutionReportV1.model_validate_json(json.dumps(result.execution_report))
    assert report.completion_observed and report.exit_code == 0
    assert report.outcome == "output_invalid"
    assert len(report.findings) <= 8
    assert any("omitted" in finding for finding in report.findings)


@pytest.mark.asyncio
async def test_aggregate_network_chunk_can_contain_multiple_bounded_frames():
    event_a = json.dumps({"type": "stdout", "text": "a" * 1_100_000}).encode() + b"\n"
    event_b = json.dumps({"type": "stderr", "text": "b" * 1_100_000}).encode() + b"\n"
    _, report = await _execute_report(
        event_a + event_b + b'{"type":"execution_complete","exit_code":1}\n'
    )
    assert report.completion_observed and report.exit_code == 1
    assert not report.diagnostics.diagnostics_available


@pytest.mark.asyncio
async def test_non_http_listing_stream_error_preserves_completion():
    class BrokenListing(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"["
            raise RuntimeError("synthetic stream interruption")

        async def aclose(self):
            return None

    _, report = await _execute_report(
        b'{"type":"execution_complete","exit_code":0}\n',
        (OutputSpec(alias="chart.png", media_type="image/png", kind="data"),),
        listing_stream=BrokenListing(),
    )
    assert report.completion_observed and report.exit_code == 0
    assert report.outcome == "infrastructure_failed"


@pytest.mark.asyncio
async def test_task_cancellation_during_output_fetch_propagates_and_keeps_command_certain():
    request, source = _request()
    handle = SandboxHandle(
        provider_id="local", sandbox_id="sbx-1",
        requirements_key=request.requirements.key,
        expires_at=datetime.now(UTC) + timedelta(minutes=30),
    )
    listing_started = asyncio.Event()

    async def handler(req):
        if req.url.path.endswith("/command"):
            return httpx.Response(200, content=b'{"type":"execution_complete","exit_code":0}\n')
        if req.url.path.endswith("/directories/list"):
            listing_started.set()
            await asyncio.Event().wait()
        return httpx.Response(200, json=[])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = OpenSandboxClient("http://sandbox.test", "synthetic-key", http=http)
        task = asyncio.create_task(client.execute(
            handle, request, PreparedFiles(source=source, inputs={}),
            InvocationControl(), diagnostics_mode="typed",
        ))
        await listing_started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError) as cancelled:
            await task
    assert client.command_uncertain is False
    report = cancelled.value.execution_report
    assert isinstance(report, PythonExecutionReportV1)
    assert report.completion_observed and report.exit_code == 0
    assert report.outcome == "infrastructure_failed"


@pytest.mark.asyncio
async def test_pre_dispatch_failure_is_infrastructure_not_uncertainty():
    _, report = await _execute_report(b"", ping_status=500)
    assert report.outcome == "infrastructure_failed"
    assert not report.completion_observed and report.exit_code is None


@pytest.mark.asyncio
async def test_post_dispatch_transport_failure_keeps_partial_sanitized_diagnostics():
    class InterruptedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"type":"stderr","text":"partial token=sk_test_abcdefghijklmnop"}\n'
            raise httpx.ReadError("synthetic transport failure")

        async def aclose(self):
            return None

    _, report = await _execute_report(InterruptedStream())
    assert report.outcome == "execution_uncertain"
    assert not report.completion_observed
    assert "partial" in report.diagnostics.stderr
    assert "sk_test_abcdefghijklmnop" not in report.diagnostics.stderr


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
    assert decoded["evidence_refs"] == []
    assert decoded["evidence_refs_omitted"] is True
    assert decoded["diagnostics"]["stderr_truncated"]
    assert decoded["findings"]
    assert decoded["envelope_truncated"]


def test_envelope_preserves_complete_bounded_evidence_references():
    refs = tuple(f"artifact:{index}:" + "a" * 64 for index in range(8))
    value = PythonExecutionReportV1(
        operation_id=uuid4(), run_id=uuid4(), source_artifact_id=uuid4(),
        source_digest="b" * 64, outcome="process_failed",
        completion_observed=True, exit_code=2, diagnostics=DiagnosticSummaryV1(),
        evidence_refs=refs,
    )
    decoded = json.loads(model_failure_envelope(value))
    assert tuple(decoded["evidence_refs"]) == refs
    assert decoded["evidence_refs_omitted"] is False


def test_maximum_escaped_failure_fields_stay_within_envelope_budget():
    refs = tuple(f"artifact:{index}:" + "a" * 110 for index in range(8))
    value = PythonExecutionReportV1(
        operation_id=uuid4(), run_id=uuid4(), source_artifact_id=uuid4(),
        source_digest="c" * 64, outcome="process_failed",
        completion_observed=True, exit_code=2,
        diagnostics=DiagnosticSummaryV1(stderr="\x00" * (128 * 1024)),
        findings=tuple("\x00" * 512 for _ in range(8)), evidence_refs=refs,
    )
    encoded = model_failure_envelope(value)
    assert len(encoded) <= 16 * 1024
    decoded = json.loads(encoded)
    assert decoded["evidence_refs"] == list(refs)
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


@pytest.mark.asyncio
async def test_v6_known_failure_binds_typed_report(monkeypatch):
    from src.openship.config import settings
    from src.openship.sandboxes.python_tool import consume_python_process_result
    from src.openship.sandboxes.reports import PythonToolFailure

    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    result, _ = await _execute_report(
        (
            json.dumps(
                {"type": "stderr",
                 "text": 'Traceback (most recent call last):\n  File "main.py", line 7, in <module>\nKeyError: temperature\n'}
            )
            + '\n{"type":"execution_complete","exit_code":1}\n'
        ).encode()
    )
    request, _source = _request()
    task_id, plan_revision_id, step_id, attempt = uuid4(), uuid4(), "fetch-temperature", 1
    with pytest.raises(PythonToolFailure) as refused:
        consume_python_process_result(
            request,
            result,
            task_id=task_id,
            plan_revision_id=plan_revision_id,
            step_id=step_id,
            attempt=attempt,
        )
    failure = refused.value
    assert failure.report.outcome == "python_exception"
    assert failure.report.completion_observed and failure.report.exit_code == 1
    assert failure.report.diagnostics.exception_type == "KeyError"
    assert (
        failure.report.task_id,
        failure.report.plan_revision_id,
        failure.report.step_id,
        failure.report.attempt,
    ) == (task_id, plan_revision_id, step_id, attempt)
    assert failure.observation.exit_code == 1 and failure.observation.completion_observed
    assert failure.source is None
    assert not isinstance(failure, ProviderError)
    envelope = model_failure_envelope(failure.report)
    assert b"KeyError" in envelope and "provider_unavailable" not in envelope.decode()
    assert len(envelope) <= 16 * 1024


@pytest.mark.asyncio
async def test_v6_infrastructure_failure_keeps_infrastructure_outcome(monkeypatch):
    from src.openship.capabilities import definitions
    from src.openship.config import settings
    from src.openship.sandboxes.python_tool import consume_python_process_result

    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    result, report = await _execute_report(b"", ping_status=500)
    assert result is None, "pre-dispatch unavailability never yields a process result"
    assert report.outcome == "infrastructure_failed"
    assert not report.completion_observed and report.exit_code is None
    assert report.diagnostics.exception_type is None
    assert definitions.get_tool_definition_by_id("python_execute").map_error(
        SandboxUnavailable("sandbox inspection unavailable")
    ) == "provider_unavailable"

    result, client_report = await _execute_report(
        b'{"type":"execution_complete","exit_code":0}\n',
        (OutputSpec(alias="chart.png", media_type="image/png", kind="data"),),
        listing="valid-chart",
        download_status=503,
    )
    request, _source = _request(
        (OutputSpec(alias="chart.png", media_type="image/png", kind="data"),)
    )
    with pytest.raises(ProviderError) as refused:
        consume_python_process_result(request, result)
    assert refused.value.code == "provider_unavailable"
    carried = refused.value.execution_report
    assert carried.outcome == "infrastructure_failed"
    assert carried.completion_observed and carried.exit_code == 0, (
        "post-dispatch evidence keeps its completion certainty on the carrier"
    )
    assert carried.model_dump(mode="json") == client_report.model_dump(mode="json")


@pytest.mark.asyncio
async def test_v6_replay_rebinds_identical_report(monkeypatch):
    from src.openship.config import settings
    from src.openship.sandboxes.python_tool import consume_python_process_result
    from src.openship.sandboxes.reports import PythonToolFailure

    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    result, _ = await _execute_report(
        (
            json.dumps(
                {"type": "stderr",
                 "text": 'Traceback (most recent call last):\n  File "main.py", line 7, in <module>\nKeyError: temperature\n'}
            )
            + '\n{"type":"execution_complete","exit_code":1}\n'
        ).encode()
    )
    request, _source = _request()
    reports = []
    for _ in range(2):
        with pytest.raises(PythonToolFailure) as refused:
            consume_python_process_result(request, result)
        reports.append(refused.value.report)
    replayed, replay = reports
    assert replay.model_dump(mode="json") == replayed.model_dump(mode="json")
    envelope, replayed_envelope = (
        model_failure_envelope(replayed),
        model_failure_envelope(replay),
    )
    assert envelope == replayed_envelope
    assert hashlib.sha256(envelope).hexdigest() == hashlib.sha256(replayed_envelope).hexdigest()


@pytest.mark.asyncio
async def test_v6_zero_exit_missing_chart_is_output_invalid(monkeypatch):
    from src.openship.config import settings
    from src.openship.sandboxes.python_tool import consume_python_process_result
    from src.openship.sandboxes.reports import PythonToolFailure

    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    result, _ = await _execute_report(
        b'{"type":"execution_complete","exit_code":0}\n',
        (OutputSpec(alias="chart.png", media_type="image/png", kind="data"),),
    )
    request, _source = _request(
        (OutputSpec(alias="chart.png", media_type="image/png", kind="data"),)
    )
    with pytest.raises(PythonToolFailure) as refused:
        consume_python_process_result(request, result)
    failure = refused.value
    assert failure.report.outcome == "output_invalid"
    assert failure.report.completion_observed and failure.report.exit_code == 0
    assert any("chart.png" in finding for finding in failure.report.findings)
    assert failure.report.evidence_refs == ()
    assert result.outputs == {}, "failed outputs are never accepted deliverables"


@pytest.mark.asyncio
async def test_bare_assertion_error_without_message_retains_exception_type():
    event = {
        "type": "stderr",
        "text": (
            "Traceback (most recent call last):\n"
            '  File "main.py", line 79, in <module>\n'
            "    assert len(w) == 261\n"
            "           ^^^^^^^^^^^^^\n"
            "AssertionError\n"
        ),
    }
    result, report = await _execute_report(
        (json.dumps(event) + '\n{"type":"execution_complete","exit_code":1}\n').encode()
    )
    assert result.completion_observed and report.exit_code == 1
    assert report.outcome == "python_exception"
    assert report.diagnostics.exception_type == "AssertionError"
    assert report.diagnostics.exception_message == ""
    assert report.diagnostics.source_line == 79


@pytest.mark.asyncio
async def test_traceback_without_exception_line_falls_back_to_process_failed():
    event = {
        "type": "stderr",
        "text": (
            "Traceback (most recent call last):\n"
            '  File "main.py", line 10, in <module>\n'
            "    main()\n"
        ),
    }
    result, report = await _execute_report(
        (json.dumps(event) + '\n{"type":"execution_complete","exit_code":1}\n').encode()
    )
    assert result.completion_observed and report.exit_code == 1
    assert report.outcome == "process_failed"
    assert report.diagnostics.exception_type is None
