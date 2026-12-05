"""Gateway projection coverage for task-input staging refusals."""

pytest_plugins = ("tests.integration.test_task_input_authority_postgres",)

import hashlib
import json
import os
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email import policy
from email.parser import BytesParser
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.artifacts.models import Artifact
from src.openship.capabilities import definitions
from src.openship.capabilities.catalog import list_capability_manifests
from src.openship.capabilities.contracts import (
    CapabilityRef,
    ExecutionConfig,
    OperationInputPin,
)
from src.openship.config import settings
from src.openship.execution import gateway as gateway_module
from src.openship.execution.gateway import ToolGateway
from src.openship.execution.models import ToolOperation
from src.openship.providers.control import InvocationControl
from src.openship.runs.models import Run, RunJob
from src.openship.runs.queue import Claim
from src.openship.runs.sessions.admission import acquire_session_owner
from src.openship.runs.sessions.models import ConversationSession
from src.openship.runs.tasks.inputs import bind_workspace_reads_for_step
from src.openship.runs.tasks.models import (
    TaskInputBinding,
    TaskPlanRecord,
    TaskRecord,
    TaskRunBinding,
    TaskStepAttempt,
)
from src.openship.sandboxes import tool as sandbox_tool
from src.openship.sandboxes.client import OpenSandboxClient
from tests.sandboxes.test_python_tool import PythonLane
from tests.sandboxes.test_tool import Provider, enable_sandbox
from tests.test_task_input_bindings import _v6_task
from tests.test_task_profile_selection import (
    _all_profiles,
    _catalog,
    _execution,
    _profile,
    _provider,
    _task_lane,
)


def _ref(capability_id):
    manifest = next(
        item for item in list_capability_manifests() if item.id == capability_id
    )
    return CapabilityRef(
        id=manifest.id,
        version=manifest.version,
        manifest_digest=manifest.manifest_digest,
    )


def _claim_for(lane, run):
    job = RunJob(
        run_id=run.id,
        fence=run.fence,
        owner_id=f"chain-worker-{run.id.hex}",
        lease_until=datetime.now(UTC) + timedelta(minutes=5),
    )
    lane.db.add(job)
    lane.db.commit()
    return Claim(
        run_id=run.id,
        fence=run.fence,
        lease_until=job.lease_until,
        worker_id=job.owner_id,
        user_id=lane.user.id,
    )


def _snapshot_row(db, model, row_id):
    row = db.get(model, row_id)
    return tuple(
        (column.name, getattr(row, column.name)) for column in model.__table__.columns
    )


@pytest.mark.parametrize(
    "code",
    [
        "task_input_binding_revoked",
        "task_input_scope_mismatch",
        "task_input_plan_changed",
        "task_input_session_changed",
        "task_input_digest_changed",
    ],
)
def test_gateway_interruption_preserves_task_input_refusal_code(code):
    result = ToolGateway(lambda: None)._interrupted(uuid.uuid4(), code)

    assert result.error.code == code
    assert result.error.message
    assert "temporarily unavailable" not in result.error.message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        "success",
        "bad-pin",
        "revoke",
        "plan-change",
        "epoch-change",
        "step-missing-attempt",
        "step-ambiguous-origin",
        "step-changed-after-selection",
        pytest.param("pg-success", marks=pytest.mark.postgres),
        pytest.param("pg-plan-change", marks=pytest.mark.postgres),
    ],
)
async def test_gateway_dispatch_rehydrates_persisted_task_pin_and_stages_exact_bytes(
    scenario, monkeypatch, tmp_path, request
):
    postgres = scenario.startswith("pg-")
    scenario = scenario.removeprefix("pg-")
    session_factory = request.getfixturevalue("authority_pg")[0] if postgres else None
    enable_sandbox(monkeypatch, tmp_path)
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(
        settings, "tool_enabled_ids", "workspace_read_file,python_execute"
    )
    lane = PythonLane(tmp_path, session_factory=session_factory)
    captured_uploads = []
    preparation_errors = []
    preparation_calls = 0
    staging_codes = []
    handler_errors = []
    mutation_observed = []
    original_prepare = sandbox_tool.prepare_execution

    def observe_prepare(*args, **kwargs):
        nonlocal preparation_calls
        preparation_calls += 1
        if scenario in {"revoke", "plan-change", "epoch-change"}:
            with lane.session_factory.begin() as mutation:
                if scenario == "revoke":
                    mutation.delete(mutation.get(TaskInputBinding, binding.id))
                elif scenario == "plan-change":
                    task = mutation.get(TaskRecord, consumer_task.id)
                    task.current_revision = 2
                    task.digest = "f" * 64
                else:
                    session = mutation.get(ConversationSession, binding.session_id)
                    session.epoch += 1
            if postgres and scenario == "plan-change":
                with lane.session_factory() as observer:
                    task = observer.get(TaskRecord, consumer_task.id)
                    mutation_observed.append((task.current_revision, task.digest))
        try:
            return original_prepare(*args, **kwargs)
        except Exception as exc:
            preparation_errors.append(repr(exc))
            staging_codes.append(getattr(exc, "code", None))
            raise

    monkeypatch.setattr(sandbox_tool, "prepare_execution", observe_prepare)
    entry = definitions.get_tool_definition_by_id("python_execute")
    original_handler = entry.handler

    async def observe_handler(*args, **kwargs):
        if scenario == "bad-pin":
            invocation = args[1]
            with lane.session_factory() as mutation:
                operation = mutation.get(ToolOperation, invocation.operation_id)
                refs = json.loads(operation.input_artifact_refs)
                refs[0]["pin"]["task_id"] = "not-a-uuid"
                operation.input_artifact_refs = json.dumps(refs)
                mutation.commit()
        try:
            return await original_handler(*args, **kwargs)
        except Exception as exc:
            handler_errors.append(repr(exc))
            raise

    monkeypatch.setitem(
        definitions._REGISTERED,
        "python_execute",
        replace(entry, handler=observe_handler),
    )
    provider = Provider()

    def route(request):
        if request.url.path.endswith("/files/upload"):
            envelope = (
                b"Content-Type: "
                + request.headers["content-type"].encode()
                + b"\r\nMIME-Version: 1.0\r\n\r\n"
                + request.content
            )
            multipart = BytesParser(policy=policy.default).parsebytes(envelope)
            captured_uploads.extend(
                part.get_payload(decode=True) for part in multipart.iter_parts()
            )
        return provider.route(request)

    provider.command_response = lambda _body: httpx.Response(
        200, content=b'{"type":"execution_complete","exit_code":0}\n'
    )
    provider.listing = lambda _path: []
    monkeypatch.setattr(
        sandbox_tool,
        "sandbox_client_factory",
        lambda: OpenSandboxClient(
            "http://sandbox.test",
            "lane-test-key",
            http=httpx.AsyncClient(transport=httpx.MockTransport(route)),
        ),
    )

    try:
        consumer_task = _v6_task(lane, monkeypatch)
        read_ref = _ref("workspace_read_file")
        python_ref = _ref("python_execute")
        producer_execution = ExecutionConfig(
            graph_kind="chat",
            graph_version=6,
            allowed_capabilities=(read_ref,),
            credential_binding_refs=("producer-credential-distinct",),
            settings={
                "profile_id": "producer-profile-distinct",
                "connector_id": "producer-connector-distinct",
            },
        )
        lane.run.kind = "chat"
        lane.run.graph_version = 6
        lane.run.execution_configuration = producer_execution.model_dump_json()
        lane.db.commit()
        producer_run = lane.run
        producer_claim = lane.claim
        producer_context = lane.context()
        producer_context.execution = producer_execution

        payload = b"committed source bytes, exactly as staged\n"
        source = lane.store_artifact(payload)
        source.originating_run_id = producer_run.id
        lane.db.commit()
        gateway = ToolGateway(lane.session_factory)
        published = await gateway.execute_tool(
            claim=producer_claim,
            context=producer_context,
            logical_call_id="producer:workspace-read",
            ref=read_ref,
            arguments={
                "artifact_id": str(source.id),
                "offset": 0,
                "max_bytes": 4096,
            },
            control=InvocationControl(),
        )
        assert published.status == "succeeded", published.error
        unbound_source = lane.store_artifact(b"producer-published but not bound")
        unbound_publication = await gateway.execute_tool(
            claim=producer_claim,
            context=producer_context,
            logical_call_id="producer:unbound-workspace-read",
            ref=read_ref,
            arguments={
                "artifact_id": str(unbound_source.id),
                "offset": 0,
                "max_bytes": 4096,
            },
            control=InvocationControl(),
        )
        assert unbound_publication.status == "succeeded", unbound_publication.error
        if scenario != "step-missing-attempt":
            lane.db.add(
                TaskStepAttempt(
                    task_id=consumer_task.id,
                    run_id=producer_run.id,
                    plan_revision=1,
                    step_id="read",
                    ordinal=1,
                    graph_version=6,
                    status="succeeded",
                    operation_id=published.operation_id,
                )
            )
        if scenario == "step-ambiguous-origin":
            duplicate = await gateway.execute_tool(
                claim=producer_claim,
                context=producer_context,
                logical_call_id="producer:duplicate-workspace-read",
                ref=read_ref,
                arguments={
                    "artifact_id": str(source.id),
                    "offset": 0,
                    "max_bytes": 4096,
                },
                control=InvocationControl(),
            )
            assert duplicate.status == "succeeded", duplicate.error
            lane.db.add(
                TaskStepAttempt(
                    task_id=consumer_task.id,
                    run_id=producer_run.id,
                    plan_revision=1,
                    step_id="read-again",
                    ordinal=2,
                    graph_version=6,
                    status="succeeded",
                    operation_id=duplicate.operation_id,
                )
            )
        lane.db.commit()

        if scenario.startswith("step-"):
            from src.openship.providers.errors import SAFE_MESSAGES, ProviderError
            from src.openship.runs import task_graph
            from src.openship.runs.tasks import inputs as task_inputs

            if scenario == "step-changed-after-selection":
                original_bind = task_inputs._bind_workspace_read_input

                def observe_bind_after_mutating_committed_result(
                    db, *, operation_id, **kwargs
                ):
                    if operation_id == published.operation_id:
                        with lane.session_factory.begin() as mutation:
                            operation = mutation.get(ToolOperation, operation_id)
                            result = json.loads(operation.result_json)
                            result["sha256"] = "f" * 64
                            operation.result_json = json.dumps(result)
                            operation.result_digest = hashlib.sha256(
                                operation.result_json.encode()
                            ).hexdigest()
                    return original_bind(db, operation_id=operation_id, **kwargs)

                monkeypatch.setattr(
                    task_inputs,
                    "_bind_workspace_read_input",
                    observe_bind_after_mutating_committed_result,
                )

            invocation = SimpleNamespace(
                claim=producer_claim,
                session_factory=lane.session_factory,
            )
            expected_refusal = {
                "step-missing-attempt": "task_input_workspace_read_required",
                "step-ambiguous-origin": "task_input_workspace_read_ambiguous",
                "step-changed-after-selection": "task_input_workspace_read_changed",
            }[scenario]
            with lane.session_factory() as before:
                before_operations = before.query(ToolOperation).count()
                before_attempts = before.query(TaskStepAttempt).count()
                before_bindings = before.query(TaskInputBinding).count()
            with pytest.raises(ProviderError) as caught:
                task_graph._bind_workspace_inputs_for_step(
                    invocation,
                    SimpleNamespace(task_id=consumer_task.id),
                    plan_revision=1,
                    step_id="analyze",
                    capability_id="python_execute",
                    selected_artifact_ids=(source.id,),
                )
            assert caught.value.code == expected_refusal
            assert caught.value.safe_message == SAFE_MESSAGES[expected_refusal]
            assert isinstance(caught.value.cause, HTTPException)
            with lane.session_factory() as diagnostic:
                assert diagnostic.query(ToolOperation).count() == before_operations
                assert diagnostic.query(TaskStepAttempt).count() == before_attempts
                assert diagnostic.query(TaskInputBinding).count() == before_bindings
                assert (
                    diagnostic.query(TaskInputBinding)
                    .filter_by(task_id=consumer_task.id, step_id="analyze")
                    .count()
                    == 0
                )
            return

        bindings = bind_workspace_reads_for_step(
            lane.db,
            claim=producer_claim,
            task_id=consumer_task.id,
            plan_revision=1,
            step_id="analyze",
            selected_artifact_ids=(source.id,),
        )
        assert len(bindings) == 1
        binding = bindings[0]
        if postgres and scenario == "plan-change":
            with lane.session_factory() as before:
                preserved_rows = (
                    _snapshot_row(before, TaskInputBinding, binding.id),
                    _snapshot_row(before, TaskPlanRecord, binding.plan_id),
                    _snapshot_row(before, Artifact, source.id),
                    _snapshot_row(before, TaskRecord, consumer_task.id),
                )

        producer_run.status = "completed"
        consumer_execution = ExecutionConfig(
            graph_kind="chat",
            graph_version=6,
            allowed_capabilities=(python_ref,),
            credential_binding_refs=("consumer-credential-distinct",),
            settings={
                "profile_id": "consumer-profile-distinct",
                "connector_id": "consumer-connector-distinct",
            },
            selected_artifacts=(
                ArtifactRef(
                    id=source.id,
                    sha256=source.sha256,
                    size_bytes=source.size_bytes,
                    media_type=source.media_type,
                ),
            ),
        )
        consumer_run = Run(
            conversation_id=lane.conversation.id,
            project_id=lane.project.id,
            client_request_id=str(uuid.uuid4()),
            status="running",
            kind="chat",
            graph_version=6,
            fence=1,
            execution_configuration=consumer_execution.model_dump_json(),
            session_id=producer_run.session_id,
        )
        lane.db.add(consumer_run)
        lane.db.flush()
        lane.db.add(TaskRunBinding(task_id=consumer_task.id, run_id=consumer_run.id))
        consumer_claim = _claim_for(lane, consumer_run)
        acquire_session_owner(lane.db, claim=consumer_claim)
        consumer_context = lane.context()
        consumer_context.execution = consumer_execution
        consumer_context.claim = consumer_claim
        consumer_context.authorization = consumer_context.authorization.model_copy(
            update={"target_id": str(consumer_run.id)}
        )
        lane.db.commit()

        red_code = os.environ.get("TASK8D3_GATEWAY_MAP_RED")
        removed_message = None
        if scenario == "epoch-change" and red_code == "task_input_session_changed":
            from src.openship.execution.gateway import _PRE_DISPATCH_MESSAGES

            removed_message = _PRE_DISPATCH_MESSAGES.pop(red_code)
        try:
            consumer_result = await gateway.execute_tool(
                claim=consumer_claim,
                context=consumer_context,
                logical_call_id="consumer:python",
                ref=python_ref,
                arguments={
                    "source": "print('consumed')\n",
                    "input_ids": {"source.txt": str(source.id)},
                    "parameters": {},
                    "output_media": {},
                },
                inputs=(),
                task_step_context={
                    "task_id": str(consumer_task.id),
                    "step_id": "analyze",
                    "plan_revision": 1,
                },
                control=InvocationControl(),
            )
        finally:
            if removed_message is not None:
                _PRE_DISPATCH_MESSAGES[red_code] = removed_message
        with lane.session_factory() as diagnostic:
            diagnostic_operation = diagnostic.get(
                ToolOperation, consumer_result.operation_id
            )
            persisted_pin_data = diagnostic_operation.input_artifact_refs
            parsed_pin_data = json.loads(persisted_pin_data)
            if scenario == "bad-pin":
                with pytest.raises(ValidationError):
                    OperationInputPin.model_validate_json(
                        json.dumps(parsed_pin_data[0]["pin"])
                    )
            else:
                round_tripped_pin = OperationInputPin.model_validate_json(
                    json.dumps(parsed_pin_data[0]["pin"])
                )
        if scenario == "bad-pin":
            assert consumer_result.status == "failed"
            assert consumer_result.error.code == "provider_unavailable"
            assert "invalid_response" in handler_errors[0]
            assert captured_uploads == []
            assert preparation_calls == 0
            assert preparation_errors == []
            return

        if scenario in {"revoke", "plan-change", "epoch-change"}:
            red_epoch_projection = (
                scenario == "epoch-change"
                and os.environ.get("TASK8D3_GATEWAY_MAP_RED")
                == "task_input_session_changed"
            )
            if red_epoch_projection:
                assert consumer_result.error.code == "provider_unavailable"
                assert staging_codes == ["task_input_session_changed"]
                assert preparation_calls == 1
                assert captured_uploads == []
                return
            expected_code, expected_message = {
                "revoke": (
                    "task_input_binding_revoked",
                    "binding was revoked or deleted",
                ),
                "plan-change": (
                    "task_input_plan_changed",
                    "validated task plan changed before staging",
                ),
                "epoch-change": (
                    "task_input_session_changed",
                    "task session changed before staging",
                ),
            }[scenario]
            assert consumer_result.status == "failed"
            assert consumer_result.error.code == expected_code, (
                consumer_result.error,
                handler_errors,
                preparation_errors,
            )
            assert expected_message in consumer_result.error.message
            assert captured_uploads == []
            if postgres and scenario == "plan-change":
                assert mutation_observed == [(2, "f" * 64)]
                with lane.session_factory() as after:
                    assert (
                        _snapshot_row(after, TaskInputBinding, binding.id)
                        == preserved_rows[0]
                    )
                    assert (
                        _snapshot_row(after, TaskPlanRecord, binding.plan_id)
                        == preserved_rows[1]
                    )
                    assert (
                        _snapshot_row(after, Artifact, source.id) == preserved_rows[2]
                    )
                    after_task = dict(
                        _snapshot_row(after, TaskRecord, consumer_task.id)
                    )
                    expected_task = dict(preserved_rows[3])
                    expected_task["current_revision"] = 2
                    expected_task["digest"] = "f" * 64
                    assert after_task == expected_task
            return

        expected_pin = OperationInputPin(
            binding_id=binding.id,
            task_id=binding.task_id,
            plan_id=binding.plan_id,
            plan_digest=binding.plan_digest,
            plan_revision=binding.plan_revision,
            step_id=binding.step_id,
            session_id=binding.session_id,
            session_epoch=binding.session_epoch,
            artifact=binding.artifact,
        )
        assert round_tripped_pin == expected_pin
        assert consumer_result.status == "succeeded", (
            consumer_result.error,
            captured_uploads,
            provider.commands,
            preparation_errors,
            handler_errors,
            persisted_pin_data,
        )
        assert captured_uploads.count(payload) == 1

        with lane.session_factory() as fresh:
            consumer_operation = fresh.get(ToolOperation, consumer_result.operation_id)
            assert consumer_operation.input_artifact_refs
            persisted = json.loads(consumer_operation.input_artifact_refs)
            assert len(persisted) == 1
            pin_data = persisted[0]
            assert pin_data["artifact"]["id"] == str(source.id)
            assert pin_data["artifact"]["sha256"] == hashlib.sha256(payload).hexdigest()
            assert pin_data["artifact"]["size_bytes"] == len(payload)
            assert pin_data["artifact"]["media_type"] == "text/plain"
            loaded_binding = fresh.get(TaskInputBinding, binding.id)
            assert loaded_binding.artifact == ArtifactRef(
                id=source.id,
                sha256=hashlib.sha256(payload).hexdigest(),
                size_bytes=len(payload),
                media_type="text/plain",
            )
            assert loaded_binding.artifact_id == source.id
            loaded_artifact = fresh.get(Artifact, source.id)
            assert loaded_artifact.sha256 == hashlib.sha256(payload).hexdigest()
            admitted_input_text = consumer_operation.input_artifact_refs

        resolved_config, _, _ = gateway._resolve_dispatch(
            consumer_claim,
            consumer_context,
            consumer_result.operation_id,
            python_ref,
        )
        resolved_config_text = resolved_config.model_dump_json()
        for producer_identifier in (
            "producer-profile-distinct",
            "producer-connector-distinct",
            "producer-credential-distinct",
        ):
            assert producer_identifier not in admitted_input_text
            assert producer_identifier not in resolved_config_text
        for consumer_identifier in (
            "consumer-profile-distinct",
            "consumer-connector-distinct",
            "consumer-credential-distinct",
        ):
            assert consumer_identifier in resolved_config_text

        with pytest.raises(HTTPException) as producer_capability:
            await gateway.execute_tool(
                claim=consumer_claim,
                context=consumer_context,
                logical_call_id="consumer:producer-only-capability",
                ref=read_ref,
                arguments={
                    "artifact_id": str(source.id),
                    "offset": 0,
                    "max_bytes": 4096,
                },
                control=InvocationControl(),
            )
        assert producer_capability.value.detail["error"]["code"] == (
            "unsupported_capability"
        )
        with pytest.raises(HTTPException) as executable_data:
            await gateway.execute_tool(
                claim=consumer_claim,
                context=consumer_context,
                logical_call_id="consumer:producer-data-as-source",
                ref=python_ref,
                arguments={
                    "source_id": str(unbound_source.id),
                    "input_ids": {},
                    "parameters": {},
                    "output_media": {},
                },
                inputs=(),
                task_step_context={
                    "task_id": str(consumer_task.id),
                    "step_id": "analyze",
                    "plan_revision": 1,
                },
                control=InvocationControl(),
            )
        assert executable_data.value.detail["error"]["code"] == "tool_input_unavailable"
    finally:
        lane.db.close()


@pytest.mark.asyncio
async def test_consumer_profile_requirement_failure_refuses_through_gateway(
    monkeypatch, tmp_path
):
    from src.openship.sandboxes import profiles
    from src.openship.sandboxes.profiles import (
        install_runtime_catalog,
        reset_runtime_catalog,
    )

    pinned_entries = _all_profiles()
    execution = _execution(_catalog(pinned_entries))
    lane = _task_lane(monkeypatch, tmp_path, execution)
    current_entries = _all_profiles()
    current_entries["devops-shell"] = _profile(
        "5",
        label="Consumer profile changed after admission",
        purpose="No longer the pinned runtime",
        use_for="shell tools",
    )
    provider = _provider(monkeypatch)
    gateway = ToolGateway(lane.context().session_factory)
    original_resolve = profiles.resolve_task_requirements
    original_get_definition = gateway_module.get_tool_definition
    profile_checks = []

    def track_profile_requirement(*args, **kwargs):
        profile_checks.append(args[1])
        return original_resolve(*args, **kwargs)

    def replace_profile_after_definition(manifest):
        definition = original_get_definition(manifest)
        install_runtime_catalog(_catalog(current_entries))
        return definition

    monkeypatch.setattr(
        profiles, "resolve_task_requirements", track_profile_requirement
    )
    monkeypatch.setattr(
        gateway_module, "get_tool_definition", replace_profile_after_definition
    )
    try:
        result = await gateway.execute_tool(
            claim=lane.claim,
            context=lane.context(),
            logical_call_id="consumer:profile-requirement-denial",
            ref=lane.ref,
            arguments={
                "source": "print('must not execute')\n",
                "profile_id": "devops-shell",
                "input_ids": {},
                "parameters": {},
                "output_media": {},
            },
            inputs=(),
            control=InvocationControl(),
        )
        assert result.status == "failed"
        assert result.error.code == "changed", (result.error, profile_checks)
        assert profile_checks[-1] == "devops-shell"
        assert len(profile_checks) >= 2
        assert provider.created == 0
        assert provider.commands == []
    finally:
        lane.db.close()
        reset_runtime_catalog()
