"""Checkpoint C acceptance journeys for the Python failure evidence chain.

One baseline failed journey plus compiled refusal variants (the 8F pattern):
the maintained ``OpenSandboxClient`` and gateway run on a synthetic HTTP
transport — production machinery end to end, stubbed only at the sandbox
proxy boundary, with no live or paid calls anywhere.
"""

import hashlib
import json

import httpx
import pytest

from src.openship.artifacts.filesystem import ArtifactStorageError
from src.openship.artifacts.models import Artifact
from src.openship.execution.gateway import _PRE_DISPATCH_MESSAGES, ToolGateway
from src.openship.execution.models import ToolAttempt, ToolOperation
from src.openship.execution.publication import project_published_result
from src.openship.execution.python_publication import decode_failed_python_result
from src.openship.providers.control import InvocationControl
from src.openship.providers.errors import SAFE_MESSAGES
from src.openship.runs.models import Event, Outbox
from src.openship.runs.tasks.models import TaskStepAttempt
from src.openship.sandboxes import tool as sandbox_tool
from src.openship.sandboxes.client import OpenSandboxClient, SandboxUnavailable
from src.openship.sandboxes.source_versions import SourceVersion
from tests.sandboxes.test_tool import Provider
from tests.test_python_failed_publication import (
    _V6_FAILURE_SOURCE,
    _V6_FAILURE_STDERR,
    _v6_failure_stream,
)
from tests.test_python_source_versions import (
    _seed_analysis_v1,
    _v6_python_lane,
    _v6_route_arguments,
    _v6_task_step_context,
)


@pytest.mark.asyncio
async def test_checkpoint_c_python_exception_journey_publishes_typed_evidence(
    monkeypatch, tmp_path
):
    """Baseline failed journey: one KeyError step through the maintained
    gateway + client, from durable source capture to published evidence."""
    lane, provider, task, python_ref, input_ref = _v6_python_lane(monkeypatch, tmp_path)
    try:
        seeded = _seed_analysis_v1(lane, task, b"print('analysis v1')\n")
        provider.command_response = lambda _body: httpx.Response(
            200, content=_v6_failure_stream()
        )
        published = await ToolGateway(lane.session_factory).execute_tool(
            claim=lane.claim,
            context=lane.context(),
            logical_call_id="model:1:call:2",
            ref=python_ref,
            arguments=_v6_route_arguments(input_ref, _V6_FAILURE_SOURCE),
            inputs=(),
            task_step_context=_v6_task_step_context(task),
            control=InvocationControl(),
        )
        assert len(provider.commands) == 1, "the failing program dispatched once"
        assert published.status == "failed", published.error
        assert published.error.code == "python_exception", published.error
        envelope = published.result
        assert envelope["outcome"] == "python_exception"
        assert envelope["findings"] == [], (
            "traceback evidence lives in diagnostics, not findings"
        )
        assert envelope["completion_observed"] is True
        assert envelope["exit_code"] == 1
        assert envelope["exception_type"] == "KeyError"
        assert envelope["exception_message"] == "'temperature'"
        assert envelope["stderr_truncated"] is False
        assert envelope["diagnostic_excerpt"] == _V6_FAILURE_STDERR
        assert envelope["source_digest"] == hashlib.sha256(
            _V6_FAILURE_SOURCE
        ).hexdigest()
        assert envelope["report_digest"] == envelope["diagnostic_digest"]

        lane.db.expire_all()
        rows = (
            lane.db.query(SourceVersion)
            .filter_by(task_id=task.id, step_id="analysis")
            .order_by(SourceVersion.version)
            .all()
        )
        assert [row.version for row in rows] == [1, 2], "the step lineage advanced"
        (seeded_row, dispatched_row) = rows
        assert seeded_row.id == seeded.source_id
        assert dispatched_row.originating_operation_id == published.operation_id
        assert dispatched_row.parent_source_id == seeded.source_id
        assert dispatched_row.capture_state == "ready"
        assert dispatched_row.source_sha256 == envelope["source_digest"]
        assert envelope["source_version_id"] == str(dispatched_row.id)
        source_artifact = lane.db.get(Artifact, dispatched_row.artifact_id)
        assert str(source_artifact.id) == envelope["source_artifact_id"]
        assert source_artifact.display_name == "analysis_v2.py"
        assert source_artifact.status == "ready"
        assert source_artifact.sha256 == dispatched_row.source_sha256

        reports = (
            lane.db.query(Artifact)
            .filter(
                Artifact.originating_operation_id == published.operation_id,
                Artifact.display_name.like("python-report-%"),
            )
            .all()
        )
        assert len(reports) == 1, "the failed report stays retained evidence"
        (diagnostic,) = reports
        assert diagnostic.status == "ready"
        assert diagnostic.kind == "upload"
        assert diagnostic.media_type == "application/json"
        assert diagnostic.sha256 == envelope["report_digest"]
        assert envelope["evidence_refs"] == [
            f"artifact:{diagnostic.id}:{diagnostic.sha256}"
        ]
        with lane.store.open_verified(diagnostic) as body_file:
            retained = body_file.read()
        retained_body = json.loads(retained)
        assert retained_body["outcome"] == "python_exception"
        assert retained_body["findings"] == []
        assert retained_body["evidence_refs"] == [], (
            "the retained body never references its own artifact"
        )
        assert str(diagnostic.id).encode() not in retained

        operation = lane.db.get(ToolOperation, published.operation_id)
        assert operation.status == "failed"
        assert operation.error_code == "python_exception"
        assert operation.output_artifact_ids == "[]", "no accepted deliverables"
        ledger = decode_failed_python_result(operation.result_json)
        assert ledger == json.loads(json.dumps(envelope))
        assert operation.result_digest == hashlib.sha256(
            operation.result_json.encode("utf-8")
        ).hexdigest()

        attempts = (
            lane.db.query(TaskStepAttempt).filter_by(operation_id=published.operation_id).all()
        )
        assert len(attempts) == 1
        (attempt,) = attempts
        assert attempt.status == "failed"
        assert attempt.step_id == "analysis"
        assert attempt.ordinal == 2, "the committed call binding's attempt number"
        assert str(attempt.source_version_id) == envelope["source_version_id"]
        assert attempt.diagnostic_artifact_id == diagnostic.id
        assert attempt.diagnostic_digest == diagnostic.sha256
        assert attempt.input_digest == operation.arguments_digest
        assert attempt.result_digest == operation.result_digest
        assert json.loads(attempt.evidence_json) == envelope["evidence_refs"]

        assert published.artifacts == (), "a failed journey accepts no deliverables"

        message = published.error.message
        assert "KeyError" in message, "the typed failure names the exception"
        assert "'temperature'" in message, "and the failing lookup key"
        assert envelope["source_artifact_id"] in message, "with a source artifact ref"
        assert "unavailable" not in message, "never the generic provider copy"
        assert len(message) <= 512, "the tool message stays bounded"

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
        assert payload["diagnostic_digest"] == ledger["diagnostic_digest"]
        assert payload["report_digest"] == ledger["report_digest"]
        assert payload["diagnostic_excerpt"] == _V6_FAILURE_STDERR
        assert payload["evidence_refs"] == ledger["evidence_refs"]

        intents = (
            lane.db.query(Outbox)
            .filter_by(run_id=lane.run.id, destination="event", type="tool.failed")
            .all()
        )
        assert len(intents) == 1, "the failure carries one unpublished transport intent"
        (intent,) = intents
        assert intent.event_id == failure_events[0].id
        assert intent.schema_version == 1
        assert intent.processed_at is None

        replay = await ToolGateway(lane.session_factory).execute_tool(
            claim=lane.claim,
            context=lane.context(),
            logical_call_id="model:1:call:2",
            ref=python_ref,
            arguments=_v6_route_arguments(input_ref, _V6_FAILURE_SOURCE),
            inputs=(),
            task_step_context=_v6_task_step_context(task),
            control=InvocationControl(),
        )
        assert len(provider.commands) == 1, "the failed dispatch is never repeated"
        assert replay.status == "failed"
        assert replay.error == published.error
        assert decode_failed_python_result(json.dumps(replay.result)) == ledger

        lane.db.expire_all()
        reloaded = project_published_result(
            lane.db, lane.db.get(ToolOperation, published.operation_id)
        )
        assert reloaded.status == "failed"
        assert reloaded.artifacts == ()
        assert reloaded.error == published.error
        assert reloaded.error.message == message
        assert decode_failed_python_result(json.dumps(reloaded.result)) == ledger
        assert reloaded.result["diagnostic_excerpt"] == _V6_FAILURE_STDERR
    finally:
        lane.db.close()


def _unavailable_sandbox_route(_provider):
    """Synthetic proxy whose execution service refuses before any command."""

    def route(request):
        if request.url.path.endswith("/ping"):
            return httpx.Response(500)
        return _provider.route(request)

    return route


class RecordingSandboxClient(OpenSandboxClient):
    """The maintained client with observation-only bookkeeping.

    Records exactly what the maintained client bound onto the failure it
    raised (its client-bound report) and re-raises the identical exception,
    so the journey can inspect the completion certainty that survived.
    """

    def __init__(self, base_url, api_key, *, http, carried):
        super().__init__(base_url, api_key, http=http)
        self.carried = carried

    async def execute(self, handle, request, files, control, **kwargs):
        try:
            return await super().execute(handle, request, files, control, **kwargs)
        except SandboxUnavailable as failure:
            self.carried.append(failure.execution_report)
            raise


@pytest.mark.asyncio
async def test_checkpoint_c_pre_dispatch_infrastructure_keeps_availability(
    monkeypatch, tmp_path
):
    """Compiled refusal: infrastructure failure before any command keeps the
    availability contract, never fabricates a process exception."""
    lane, _lane_provider, task, python_ref, input_ref = _v6_python_lane(monkeypatch, tmp_path)
    provider = Provider()
    provider.command_response = lambda _body: httpx.Response(
        200, content=b'{"type":"execution_complete","exit_code":0}\n'
    )
    provider.listing = lambda _path: []
    carried = []
    monkeypatch.setattr(
        sandbox_tool,
        "sandbox_client_factory",
        lambda: RecordingSandboxClient(
            "http://sandbox.test",
            "lane-test-key",
            http=httpx.AsyncClient(transport=httpx.MockTransport(_unavailable_sandbox_route(provider))),
            carried=carried,
        ),
    )
    try:
        published = await ToolGateway(lane.session_factory).execute_tool(
            claim=lane.claim,
            context=lane.context(),
            logical_call_id="model:1:call:1",
            ref=python_ref,
            arguments=_v6_route_arguments(input_ref, b"print('never ran')\n"),
            inputs=(),
            task_step_context=_v6_task_step_context(task),
            control=InvocationControl(),
        )
        assert published.status == "failed", published.error
        assert published.error.code == "provider_unavailable"
        assert published.error.message == _PRE_DISPATCH_MESSAGES["provider_unavailable"], (
            "the refusal keeps the closed availability copy for tool-level refusals"
        )
        assert published.error.message != SAFE_MESSAGES["provider_unavailable"], (
            "a tool refusal is not reported as a model-provider outage"
        )
        assert "KeyError" not in published.error.message
        assert "Python exited" not in published.error.message
        assert provider.commands == [], "no command ever reached the sandbox"
        assert provider.created == 1, "the sandbox itself was provisioned once"

        assert len(carried) == 1, "the client bound exactly one report onto the failure"
        (report,) = carried
        assert report.outcome == "infrastructure_failed", (
            "pre-dispatch unavailability is an infrastructure disposition"
        )
        assert report.infrastructure_reason == "sandbox_unavailable"
        assert not report.completion_observed and report.exit_code is None, (
            "unknown completion stays unknown, never erased or fabricated"
        )
        assert report.diagnostics.exception_type is None
        assert report.findings == ()

        lane.db.expire_all()
        rows = (
            lane.db.query(SourceVersion)
            .filter_by(originating_operation_id=published.operation_id)
            .all()
        )
        assert len(rows) == 1, "source lineage still precedes the infra refusal"
        (row,) = rows
        assert row.capture_state == "ready"
        assert lane.db.get(Artifact, row.artifact_id).display_name == "analysis_v1.py"
        assert row.source_sha256 == hashlib.sha256(b"print('never ran')\n").hexdigest()
        assert report.source_artifact_id == row.artifact_id
        assert report.source_digest == row.source_sha256

        operation = lane.db.get(ToolOperation, published.operation_id)
        assert operation.status == "failed"
        assert operation.error_code == "provider_unavailable"
        assert (operation.result_json or "") == "", (
            "an availability refusal publishes no python failure envelope"
        )
        assert (
            lane.db.query(Artifact)
            .filter(
                Artifact.originating_operation_id == published.operation_id,
                Artifact.display_name.like("python-report-%"),
            )
            .count()
            == 0
        ), "no typed diagnostic evidence is fabricated for an infra failure"
        assert (
            lane.db.query(TaskStepAttempt).filter_by(operation_id=published.operation_id).count()
            == 0
        )

        replay = await ToolGateway(lane.session_factory).execute_tool(
            claim=lane.claim,
            context=lane.context(),
            logical_call_id="model:1:call:1",
            ref=python_ref,
            arguments=_v6_route_arguments(input_ref, b"print('never ran')\n"),
            inputs=(),
            task_step_context=_v6_task_step_context(task),
            control=InvocationControl(),
        )
        assert replay.status == "failed"
        assert replay.error == published.error
        assert provider.commands == [] and provider.created == 1, (
            "the failed operation never re-enters the sandbox on replay"
        )
        assert len(carried) == 1
    finally:
        lane.db.close()


@pytest.mark.asyncio
async def test_checkpoint_c_storage_blocked_capture_refuses_dispatch_and_reconciles(
    monkeypatch, tmp_path
):
    """Compiled refusal: a capture storage interruption blocks dispatch —
    bytes the sandbox never saw are never handed to it."""
    lane, provider, task, python_ref, input_ref = _v6_python_lane(monkeypatch, tmp_path)
    try:
        real_store = lane.store

        class InterruptedStore:
            def __getattr__(self, name):
                return getattr(real_store, name)

            def stage(self, *args, **kwargs):
                raise ArtifactStorageError("injected capture interruption")

        lane.store = InterruptedStore()
        source = b"print('never dispatched')\n"
        result = await ToolGateway(lane.session_factory).execute_tool(
            claim=lane.claim,
            context=lane.context(),
            logical_call_id="model:1:call:2",
            ref=python_ref,
            arguments=_v6_route_arguments(input_ref, source),
            inputs=(),
            task_step_context=_v6_task_step_context(task),
            control=InvocationControl(),
        )
        assert result.status == "failed", result.error
        assert result.error.code == "provider_unavailable"
        assert provider.commands == [], "missing bytes are never handed to the sandbox"
        assert provider.created == 0, "the sandbox is never provisioned"

        lane.db.expire_all()
        pending = (
            lane.db.query(SourceVersion)
            .filter_by(originating_operation_id=result.operation_id)
            .all()
        )
        assert len(pending) == 1, "the interrupted allocation stays reconcilable"
        (row,) = pending
        assert row.capture_state == "capturing"
        assert row.version == 1
        assert row.parent_source_id is None
        assert row.source_sha256 == hashlib.sha256(source).hexdigest()
        assert (
            row.artifact_id,
            row.artifact_sha256,
            row.artifact_size_bytes,
            row.artifact_media_type,
        ) == (None, None, None, None)
        assert (
            lane.db.query(Artifact)
            .filter_by(originating_operation_id=result.operation_id, status="ready")
            .count()
            == 0
        ), "no ready bytes after the interrupted capture"
        assert (
            lane.db.query(Artifact)
            .filter(
                Artifact.originating_operation_id == result.operation_id,
                Artifact.display_name.like("python-report-%"),
            )
            .count()
            == 0
        ), "no typed failure was published for a refused dispatch"
        assert (
            lane.db.query(TaskStepAttempt)
            .filter_by(operation_id=result.operation_id)
            .count()
            == 0
        )
        refusals = (
            lane.db.query(Event)
            .filter_by(run_id=lane.run.id, type="tool.failed")
            .all()
        )
        assert len(refusals) == 1, "the refusal is acknowledged exactly once"
        (refusal,) = refusals
        refusal_payload = json.loads(refusal.payload)
        assert set(refusal_payload) == {
            "schema_version",
            "operation_id",
            "attempt_id",
            "capability_id",
            "status",
            "error_code",
        }, "the refusal carries only the generic availability record"
        assert refusal_payload["error_code"] == "provider_unavailable"
        assert refusal_payload["status"] == "failed"
        (reserved,) = (
            lane.db.query(ToolAttempt).filter_by(operation_id=result.operation_id).all()
        )
        assert refusal_payload["attempt_id"] == str(reserved.id), (
            "the refusal names the one physical attempt it reserved"
        )
        assert reserved.outcome == "failed" and reserved.error_code == "provider_unavailable", (
            "the reserved attempt closes as a refusal, never as a started call"
        )
        assert not {
            "outcome",
            "diagnostic_excerpt",
            "result_digest",
            "source_digest",
            "evidence_refs",
        } & set(refusal_payload), (
            "no python failure evidence is invented for a refused dispatch"
        )
        assert refusal_payload["operation_id"] == str(result.operation_id)
        intents = (
            lane.db.query(Outbox)
            .filter_by(run_id=lane.run.id, destination="event", type="tool.failed")
            .all()
        )
        assert len(intents) == 1, "the refusal carries one transport intent"
        (intent,) = intents
        assert intent.event_id == refusal.id
        assert intent.processed_at is None
        assert not list(
            real_store.root.rglob(".staging/*/content")
        ), "interrupted staging is reconciled away"
    finally:
        lane.db.close()


@pytest.mark.asyncio
async def test_checkpoint_c_declared_output_never_written_publishes_output_invalid(
    monkeypatch, tmp_path
):
    """Compiled refusal: a zero-exit program that never wrote its declared
    output is typed ``output_invalid`` — failed outputs are never accepted."""
    lane, provider, task, python_ref, input_ref = _v6_python_lane(monkeypatch, tmp_path)
    try:
        source = b"print('forgot the chart')\n"
        arguments = _v6_route_arguments(input_ref, source)
        arguments["output_media"] = {"chart.png": "image/png"}
        provider.command_response = lambda _body: httpx.Response(
            200, content=b'{"type":"execution_complete","exit_code":0}\n'
        )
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
        assert published.status == "failed", published.error
        assert published.error.code == "python_output_invalid"
        envelope = published.result
        assert envelope["outcome"] == "output_invalid"
        assert envelope["completion_observed"] is True
        assert envelope["exit_code"] == 0, "the process succeeded; its outputs did not"
        assert envelope["exception_type"] is None, "no exception is fabricated"
        assert envelope["findings"] == ["missing:chart.png"], "the alias survives"
        assert envelope["diagnostic_excerpt"] == ""
        assert envelope["report_digest"] == envelope["diagnostic_digest"]

        lane.db.expire_all()
        (row,) = (
            lane.db.query(SourceVersion)
            .filter_by(originating_operation_id=published.operation_id)
            .all()
        )
        assert row.capture_state == "ready"
        assert row.version == 1
        assert str(lane.db.get(Artifact, row.artifact_id).id) == envelope["source_artifact_id"]
        assert envelope["source_version_id"] == str(row.id)

        (diagnostic,) = (
            lane.db.query(Artifact)
            .filter(
                Artifact.originating_operation_id == published.operation_id,
                Artifact.display_name.like("python-report-%"),
            )
            .all()
        )
        assert diagnostic.status == "ready"
        assert diagnostic.sha256 == envelope["report_digest"]
        assert envelope["evidence_refs"] == [f"artifact:{diagnostic.id}:{diagnostic.sha256}"]

        operation = lane.db.get(ToolOperation, published.operation_id)
        assert operation.status == "failed"
        assert operation.error_code == "python_output_invalid"
        assert (
            operation.output_artifact_ids == "[]"
        ), "a zero-exit failure never lands accepted outputs"
        ledger = decode_failed_python_result(operation.result_json)
        assert ledger == json.loads(json.dumps(envelope))

        (attempt,) = (
            lane.db.query(TaskStepAttempt)
            .filter_by(operation_id=published.operation_id)
            .all()
        )
        assert attempt.status == "failed"
        assert attempt.diagnostic_artifact_id == diagnostic.id
        assert attempt.diagnostic_digest == diagnostic.sha256
        assert str(attempt.source_version_id) == envelope["source_version_id"]

        assert published.artifacts == (), "failed outputs are never accepted deliverables"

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
        assert replay.artifacts == ()
        assert decode_failed_python_result(json.dumps(replay.result)) == ledger

        lane.db.expire_all()
        reloaded = project_published_result(
            lane.db, lane.db.get(ToolOperation, published.operation_id)
        )
        assert reloaded.status == "failed"
        assert reloaded.artifacts == ()
        assert decode_failed_python_result(json.dumps(reloaded.result)) == ledger
    finally:
        lane.db.close()
