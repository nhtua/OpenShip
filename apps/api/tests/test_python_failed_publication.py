import json
import sys
import traceback
from uuid import uuid4

import pytest

from src.openship.execution.python_publication import (
    decode_python_report,
    encode_python_report,
)
from src.openship.sandboxes.reports import (
    DiagnosticSummaryV1,
    PythonExecutionReportV1,
)


def _failed_report(*, available=True):
    return PythonExecutionReportV1(
        operation_id=uuid4(),
        run_id=uuid4(),
        source_artifact_id=uuid4(),
        source_digest="a" * 64,
        outcome="python_exception",
        completion_observed=True,
        exit_code=1,
        diagnostics=DiagnosticSummaryV1(
            stderr="KeyError: temperature" if available else "",
            exception_type="KeyError" if available else None,
            exception_message="temperature" if available else None,
            diagnostics_available=available,
        ),
    )


def test_failed_report_codec_replays_versioned_evidence():
    report = _failed_report().model_copy(update={
        "evidence_refs": ("artifact:chart-7",),
    })
    encoded = encode_python_report(report)
    restored = decode_python_report(encoded)

    assert restored == report
    assert restored.outcome == "python_exception"
    assert restored.diagnostics.exception_type == "KeyError"
    assert restored.source_digest == report.source_digest
    assert restored.evidence_refs == ("artifact:chart-7",)


def test_incomplete_diagnostics_cannot_be_encoded_or_decoded():
    report = _failed_report(available=False).model_copy(update={
        "diagnostics": DiagnosticSummaryV1(
            stderr="raw incomplete output",
            diagnostics_available=False,
        )
    })

    with pytest.raises(ValueError, match="invalid Python execution report"):
        encode_python_report(report)

    encoded = json.dumps(report.model_dump(mode="json"))
    with pytest.raises(ValueError, match="invalid Python execution report"):
        decode_python_report(encoded)


def test_encode_revalidates_mutated_report_invariants():
    invalid = _failed_report().model_copy(update={"exit_code": 0})

    with pytest.raises(ValueError, match="invalid Python execution report"):
        encode_python_report(invalid)


def test_encode_invalid_copied_report_never_warns_or_retains_secret(recwarn):
    secret = "RAW_SECRET=synthetic-secret"
    invalid = _failed_report().model_copy(update={"exit_code": secret})

    with pytest.raises(ValueError, match="invalid Python execution report") as failure:
        encode_python_report(invalid)

    assert not recwarn
    _assert_secret_absent_from_exception_graph(failure.value, secret)


@pytest.mark.parametrize("codec", ["encode", "decode"])
def test_codec_error_suppresses_but_does_not_erase_ambient_context(codec, recwarn):
    secret = "RAW_SECRET=ambient-synthetic-value"
    ambient = RuntimeError(secret)
    invalid_report = _failed_report().model_copy(update={"exit_code": secret})
    invalid_payload = '{"schema_version":1,"sentinel":"' + secret + '"}'
    if codec == "encode":
        def operation():
            return encode_python_report(invalid_report)
    else:
        def operation():
            return decode_python_report(invalid_payload)

    try:
        raise ambient
    except RuntimeError:
        caller_exception = sys.exception()
        with pytest.raises(ValueError, match="invalid Python execution report") as failure:
            operation()
        assert failure.value.__context__ is caller_exception
        assert failure.value.__suppress_context__
        assert secret not in repr(failure.value.args)
        assert secret not in "".join(traceback.format_exception(failure.value))
        assert sys.exception() is caller_exception

    assert not recwarn


def _assert_secret_absent_from_exception_graph(error, secret):
    pending = [error]
    visited = set()
    while pending:
        current = pending.pop()
        if id(current) in visited:
            continue
        visited.add(id(current))
        assert secret not in repr(current.args)
        assert secret not in str(current)
        pending.extend(
            linked for linked in (current.__cause__, current.__context__)
            if linked is not None
        )


@pytest.mark.parametrize("available", [True, False])
def test_arbitrary_findings_are_rejected_without_trusting_redaction_provenance(available):
    report = _failed_report(available=available).model_copy(update={
        "findings": ("RAW_SECRET=synthetic-secret",),
    })

    with pytest.raises(ValueError, match="invalid Python execution report"):
        encode_python_report(report)


@pytest.mark.parametrize("version", [None, True, 1.0, "1"])
def test_decoder_requires_exact_integer_schema_version(version):
    data = _failed_report().model_dump(mode="json")
    if version is None:
        del data["schema_version"]
    else:
        data["schema_version"] = version

    with pytest.raises(ValueError, match="invalid Python execution report"):
        decode_python_report(json.dumps(data))


@pytest.mark.parametrize(
    "payload",
    [
        lambda data: data.replace('"schema_version":1', '"schema_version":1,"schema_version":1'),
        lambda data: data.replace('"diagnostics":{', '"diagnostics":{"stderr":"duplicate",'),
    ],
)
def test_decoder_rejects_duplicate_json_keys(payload):
    data = encode_python_report(_failed_report())
    with pytest.raises(ValueError, match="invalid Python execution report"):
        decode_python_report(payload(data))


def test_decoder_bounds_utf8_input_before_json_parsing():
    from src.openship.execution.python_publication import MAX_ENCODED_REPORT_BYTES

    data = encode_python_report(_failed_report())
    at_limit = data + (" " * (MAX_ENCODED_REPORT_BYTES - len(data.encode("utf-8"))))
    assert decode_python_report(at_limit).outcome == "python_exception"

    oversized = at_limit + " "
    with pytest.raises(ValueError, match="invalid Python execution report") as failure:
        decode_python_report(oversized)
    assert " " * 32 not in str(failure.value)


@pytest.mark.parametrize(
    "payload",
    [
        '{"schema_version":1,"sentinel":"RAW_SECRET=synthetic-secret"}',
        '{"schema_version":1,"deep":' + "[" * 2000 + "0" + "]" * 2000 + "}",
        '{"schema_version":1,"bad":"\\ud800"}',
    ],
)
def test_invalid_input_errors_do_not_expose_payload_or_chain(payload):
    with pytest.raises(ValueError, match="invalid Python execution report") as failure:
        decode_python_report(payload)
    _assert_secret_absent_from_exception_graph(failure.value, "RAW_SECRET")
    assert "RAW_SECRET" not in "".join(traceback.format_exception(failure.value))


@pytest.mark.parametrize("payload", ["{}", "[]", "not-json"])
def test_decoder_rejects_malformed_or_unknown_report(payload):
    with pytest.raises(ValueError):
        decode_python_report(payload)


_V6_FAILURE_SOURCE = b"values['temperature']\n"

_V6_FAILURE_STDERR = (
    "Traceback (most recent call last):\n"
    "  File \"main.py\", line 7, in <module>\n"
    "KeyError: 'temperature'\n"
)


def _v6_failure_stream(stderr=_V6_FAILURE_STDERR):
    return (
        json.dumps({"type": "stderr", "text": stderr})
        + "\n"
        + json.dumps({"type": "execution_complete", "exit_code": 1})
        + "\n"
    ).encode()


async def _v6_publish_failure(monkeypatch, tmp_path, stderr=_V6_FAILURE_STDERR):
    """Run the task-bound v6 lane once against a failing program."""
    import httpx

    from src.openship.execution.gateway import ToolGateway
    from src.openship.providers.control import InvocationControl
    from tests.test_python_source_versions import (
        _v6_python_lane,
        _v6_route_arguments,
        _v6_task_step_context,
    )

    lane, provider, task, python_ref, input_ref = _v6_python_lane(monkeypatch, tmp_path)
    provider.command_response = lambda _body: httpx.Response(
        200, content=_v6_failure_stream(stderr)
    )
    arguments = _v6_route_arguments(input_ref, _V6_FAILURE_SOURCE)
    published = await ToolGateway(lane.session_factory).execute_tool(
        claim=lane.claim,
        context=lane.context(),
        logical_call_id="model:1:call:1",
        ref=python_ref,
        arguments=arguments,
        inputs=(),
        task_step_context=_v6_task_step_context(task),
        control=InvocationControl(),
    )
    return lane, provider, published, task, python_ref, arguments


@pytest.mark.asyncio
async def test_failed_report_survives_publication_replay_and_reload(monkeypatch, tmp_path):
    import hashlib

    from src.openship.execution.gateway import ToolGateway
    from src.openship.execution.models import ToolOperation
    from src.openship.execution.publication import project_published_result
    from src.openship.execution.python_publication import decode_failed_python_result
    from src.openship.providers.control import InvocationControl
    from src.openship.runs.models import Event
    from tests.test_python_source_versions import _v6_task_step_context

    lane, provider, published, task, python_ref, arguments = await _v6_publish_failure(monkeypatch, tmp_path)
    try:
        assert published.status == "failed", published.error
        assert published.error.code == "python_exception"
        assert published.result["outcome"] == "python_exception"
        assert published.result["exit_code"] == 1
        assert published.result["completion_observed"] is True
        assert published.result["step_id"] == "analysis"
        assert published.result["attempt"] == 1
        assert published.result["diagnostic_excerpt"] == _V6_FAILURE_STDERR
        assert published.result["exception_type"] == "KeyError"
        assert published.result["report_digest"] == published.result["diagnostic_digest"]

        lane.db.expire_all()
        operation = lane.db.get(ToolOperation, published.operation_id)
        assert operation.status == "failed"
        assert operation.error_code == "python_exception"
        assert operation.result_digest == hashlib.sha256(
            operation.result_json.encode("utf-8")
        ).hexdigest()
        ledger = decode_failed_python_result(operation.result_json)
        assert ledger == json.loads(json.dumps(published.result))

        replay = await ToolGateway(lane.session_factory).execute_tool(
            claim=lane.claim,
            context=lane.context(),
            logical_call_id="model:1:call:1",
            ref=python_ref,
            arguments=arguments,
            inputs=(),
            task_step_context=_v6_task_step_context(task),
            control=InvocationControl(),
        )
        assert len(provider.commands) == 1, "the failed dispatch is never repeated"
        assert replay.status == "failed"
        assert replay.error == published.error
        assert decode_failed_python_result(
            json.dumps(replay.result)
        ) == ledger

        lane.db.expire_all()
        reloaded = project_published_result(
            lane.db, lane.db.get(ToolOperation, published.operation_id)
        )
        assert reloaded.status == "failed"
        assert reloaded.error == published.error
        assert decode_failed_python_result(json.dumps(reloaded.result)) == ledger

        failure_events = (
            lane.db.query(Event)
            .filter(Event.run_id == lane.run.id, Event.type == "tool.failed")
            .all()
        )
        assert len(failure_events) == 1
        payload = json.loads(failure_events[0].payload)
        assert payload["outcome"] == "python_exception"
        assert payload["error_code"] == "python_exception"
        assert payload["exit_code"] == 1
        assert payload["source_digest"] == ledger["source_digest"]
        assert payload["result_digest"] == operation.result_digest
        assert payload["diagnostic_excerpt"] == _V6_FAILURE_STDERR
        assert payload["report_digest"] == ledger["report_digest"]
        assert payload["evidence_refs"] == ledger["evidence_refs"]
    finally:
        lane.db.close()


@pytest.mark.asyncio
async def test_failed_outputs_are_not_accepted_deliverables(monkeypatch, tmp_path):
    from src.openship.artifacts.models import Artifact
    from src.openship.execution.gateway import ToolGateway
    from src.openship.execution.models import ToolOperation
    from src.openship.execution.publication import project_published_result
    from src.openship.providers.control import InvocationControl
    from src.openship.runs.tasks.models import TaskStepAttempt
    from tests.test_python_source_versions import _v6_task_step_context

    lane, _provider, published, task, python_ref, arguments = await _v6_publish_failure(monkeypatch, tmp_path)
    try:
        assert published.status == "failed", published.error
        assert published.artifacts == (), "a failed report is not an accepted output"

        reports = (
            lane.db.query(Artifact)
            .filter(
                Artifact.originating_operation_id == published.operation_id,
                Artifact.display_name.like("python-report-%"),
            )
            .all()
        )
        assert len(reports) == 1, "the failed report stays retained evidence"
        (report,) = reports
        assert report.status == "ready"
        assert report.kind == "upload"
        assert report.media_type == "application/json"
        assert report.display_name.startswith("python-report-")
        assert report.display_name.endswith(".json")
        assert report.sha256 == published.result["report_digest"]
        assert published.result["evidence_refs"] == [
            f"artifact:{report.id}:{report.sha256}",
        ]

        lane.db.expire_all()
        operation = lane.db.get(ToolOperation, published.operation_id)
        assert operation.status == "failed"
        assert json.loads(operation.output_artifact_ids) == [], "no accepted deliverables"

        attempts = (
            lane.db.query(TaskStepAttempt)
            .filter(TaskStepAttempt.operation_id == published.operation_id)
            .all()
        )
        assert len(attempts) == 1
        (step_attempt,) = attempts
        assert step_attempt.status == "failed"
        assert step_attempt.diagnostic_artifact_id == report.id
        assert step_attempt.diagnostic_digest == report.sha256
        assert step_attempt.input_digest == operation.arguments_digest
        assert str(step_attempt.source_version_id) == published.result[
            "source_version_id"
        ]

        replay = await ToolGateway(lane.session_factory).execute_tool(
            claim=lane.claim,
            context=lane.context(),
            logical_call_id="model:1:call:1",
            ref=python_ref,
            arguments=arguments,
            inputs=(),
            task_step_context=_v6_task_step_context(task),
            control=InvocationControl(),
        )
        assert replay.status == "failed"
        assert replay.artifacts == ()

        reloaded = project_published_result(
            lane.db, lane.db.get(ToolOperation, published.operation_id)
        )
        assert reloaded.status == "failed"
        assert reloaded.artifacts == ()
    finally:
        lane.db.close()


@pytest.mark.asyncio
async def test_failed_tool_message_contains_actionable_diagnostic(monkeypatch, tmp_path):
    from src.openship.execution.gateway import ToolGateway
    from src.openship.execution.models import ToolOperation
    from src.openship.execution.publication import project_published_result
    from src.openship.providers.control import InvocationControl
    from tests.test_python_source_versions import _v6_task_step_context

    lane, _provider, published, task, python_ref, arguments = await _v6_publish_failure(monkeypatch, tmp_path)
    try:
        assert published.error is not None
        assert published.error.code == "python_exception"
        message = published.error.message
        assert "KeyError" in message, "the typed failure names the exception"
        assert "'temperature'" in message, "and the failing lookup key"
        assert published.result["source_artifact_id"] in message, "with a source artifact ref"
        assert "unavailable" not in message, "never the generic provider copy"

        replay = await ToolGateway(lane.session_factory).execute_tool(
            claim=lane.claim,
            context=lane.context(),
            logical_call_id="model:1:call:1",
            ref=python_ref,
            arguments=arguments,
            inputs=(),
            task_step_context=_v6_task_step_context(task),
            control=InvocationControl(),
        )
        assert replay.status == "failed"
        assert replay.error == published.error
        assert replay.error.message == message

        reloaded = project_published_result(
            lane.db, lane.db.get(ToolOperation, published.operation_id)
        )
        assert reloaded.status == "failed"
        assert reloaded.error.message == message
    finally:
        lane.db.close()


@pytest.mark.asyncio
async def test_long_exception_messages_keep_tool_message_bounded(monkeypatch, tmp_path):
    from src.openship.execution.models import ToolOperation
    from src.openship.execution.publication import project_published_result
    from src.openship.execution.python_publication import decode_failed_python_result

    long_key = "temperature calibration offset for the north probe" * 120
    stderr = (
        "Traceback (most recent call last):\n"
        "  File \"main.py\", line 7, in <module>\n"
        f"KeyError: '{long_key}'\n"
    )
    lane, _provider, published, _task, _python_ref, _arguments = await _v6_publish_failure(
        monkeypatch, tmp_path, stderr=stderr
    )
    try:
        assert published.status == "failed", published.error
        assert published.error.code == "python_exception"
        message = published.error.message
        assert len(message) <= 512, "the composed ToolFailure message stays bounded"
        assert message.startswith("Python exited with code 1: KeyError")
        assert message.endswith(
            f" (source: artifact {published.result['source_artifact_id']})"
        )
        ledger = decode_failed_python_result(
            lane.db.get(ToolOperation, published.operation_id).result_json
        )
        assert ledger["exception_type"] == "KeyError"

        reloaded = project_published_result(
            lane.db, lane.db.get(ToolOperation, published.operation_id)
        )
        assert reloaded.status == "failed"
        assert reloaded.error.message == message
        assert len(reloaded.error.message) <= 512
    finally:
        lane.db.close()


@pytest.mark.asyncio
async def test_bare_assertion_error_publishes_typed_failure_and_completes_operation(
    monkeypatch, tmp_path
):
    from src.openship.execution.models import ToolOperation
    from src.openship.execution.python_publication import decode_failed_python_result

    stderr = (
        "Traceback (most recent call last):\n"
        '  File "main.py", line 79, in <module>\n'
        "    assert len(w) == 261\n"
        "           ^^^^^^^^^^^^^\n"
        "AssertionError\n"
    )
    lane, _provider, published, _task, _python_ref, _arguments = await _v6_publish_failure(
        monkeypatch, tmp_path, stderr=stderr
    )
    try:
        assert published.status == "failed", published.error
        assert published.error is not None
        assert published.error.code == "python_exception"
        assert "AssertionError" in published.error.message
        assert "None" not in published.error.message
        assert published.result["outcome"] == "python_exception"
        assert published.result["exception_type"] == "AssertionError"

        lane.db.expire_all()
        operation = lane.db.get(ToolOperation, published.operation_id)
        assert operation.status == "failed"
        assert operation.error_code == "python_exception"
        ledger = decode_failed_python_result(operation.result_json)
        assert ledger["exception_type"] == "AssertionError"
    finally:
        lane.db.close()


@pytest.mark.parametrize(
    "finding",
    [
        "missing:chart_png",
        "oversized:chart_png",
        "invalid:chart_png:image_invalid",
        "invalid:*:output_set_mismatch",
        "unexpected output file",
    ],
)
def test_output_invalid_structured_findings_roundtrip_encode_and_decode(finding):
    report = PythonExecutionReportV1(
        operation_id=uuid4(),
        run_id=uuid4(),
        source_artifact_id=uuid4(),
        source_digest="a" * 64,
        outcome="output_invalid",
        completion_observed=True,
        exit_code=0,
        findings=(finding,),
        diagnostics=DiagnosticSummaryV1(diagnostics_available=True),
    )
    encoded = encode_python_report(report)
    restored = decode_python_report(encoded)
    assert restored.findings == (finding,)


@pytest.mark.parametrize(
    "bad_finding",
    [
        "missing:../etc/passwd",
        "missing:",
        "oversized:a/b",
        "invalid:chart_png:RAW_SECRET",
        "invalid:chart_png",
        "RAW_SECRET=synthetic-secret",
    ],
)
def test_malformed_parameterized_findings_are_rejected(bad_finding):
    report = PythonExecutionReportV1(
        operation_id=uuid4(),
        run_id=uuid4(),
        source_artifact_id=uuid4(),
        source_digest="a" * 64,
        outcome="output_invalid",
        completion_observed=True,
        exit_code=0,
        findings=(bad_finding,),
        diagnostics=DiagnosticSummaryV1(diagnostics_available=True),
    )
    with pytest.raises(ValueError, match="invalid Python execution report"):
        encode_python_report(report)

