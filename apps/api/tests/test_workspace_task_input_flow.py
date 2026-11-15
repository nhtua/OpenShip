from __future__ import annotations

import hashlib
import json
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.capabilities.catalog import list_capability_manifests
from src.openship.capabilities.contracts import CapabilityRef, ExecutionConfig
from src.openship.config import settings
from src.openship.execution.gateway import ToolGateway
from src.openship.execution.models import ToolOperation
from src.openship.providers.control import InvocationControl
from src.openship.runs.sessions.models import ConversationSession
from src.openship.runs.task_graph import _bind_workspace_inputs_for_step
from src.openship.runs.tasks.contracts import TaskPlan, TaskStep
from src.openship.runs.tasks.inputs import (
    bind_task_input,
    bind_workspace_read_input,
    bind_workspace_reads_for_step,
)
from src.openship.runs.tasks.models import (
    TaskInputBinding,
    TaskPlanRecord,
    TaskStepAttempt,
)
from tests.conftest import TestSessionLocal
from tests.sandboxes.test_tool import Lane
from tests.test_task_input_bindings import _prior_run, _v6_task


def test_committed_workspace_read_binds_exact_artifact_and_reloads(
    tmp_path, monkeypatch
):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        monkeypatch.setattr(settings, "artifact_root", lane.store.root)
        monkeypatch.setattr(settings, "artifact_storage_id", lane.store.storage_id)
        producer = _prior_run(lane)
        content = b"exact earlier conversation bytes"
        artifact = lane.store_artifact(content)
        artifact.originating_run_id = producer.id
        operation_id = uuid.uuid4()
        artifact.originating_operation_id = operation_id
        result = {
            "workspace_id": str(uuid.uuid4()),
            "artifact_id": str(artifact.id),
            "version_id": str(artifact.id),
            "sha256": hashlib.sha256(content).hexdigest(),
            "media_type": "text/plain",
            "size_bytes": len(content),
            "offset": 0,
            "content": content.decode(),
            "next_offset": None,
        }
        operation = ToolOperation(
            id=operation_id,
        run_id=lane.run.id,
            project_id=lane.project.id,
            conversation_id=lane.conversation.id,
            principal_id=lane.user.id,
            logical_call_id="workspace-read",
            capability_id="workspace_read_file",
            capability_version="1",
            manifest_digest="a" * 64,
            arguments_json=json.dumps({"artifact_id": str(artifact.id), "offset": 0}),
            arguments_digest="b" * 64,
            request_digest="c" * 64,
            configuration_revision="test",
            execution_bundle_digest="d" * 64,
            status="succeeded",
            result_json=json.dumps(result),
            result_digest=hashlib.sha256(json.dumps(result).encode()).hexdigest(),
            output_artifact_ids="[]",
        )
        lane.db.add(operation)
        lane.db.commit()

        binding = bind_workspace_read_input(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=1,
            step_id="analyze",
            operation_id=operation_id,
        )
        assert binding.artifact == ArtifactRef(
            id=artifact.id,
            sha256=hashlib.sha256(content).hexdigest(),
            size_bytes=len(content),
            media_type="text/plain",
        )
        lane.db.commit()
        with lane.context().session_factory() as fresh:
            loaded = fresh.get(TaskInputBinding, binding.id)
            assert loaded.artifact == binding.artifact
    finally:
        lane.db.close()


def test_workspace_input_refuses_non_read_operation(tmp_path, monkeypatch):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        operation = ToolOperation(
            run_id=lane.run.id,
            project_id=lane.project.id,
            conversation_id=lane.conversation.id,
            principal_id=lane.user.id,
            logical_call_id="committed-not-a-read",
            capability_id="python_execute",
            capability_version="1",
            manifest_digest="a" * 64,
            arguments_json="{}",
            arguments_digest="b" * 64,
            request_digest="c" * 64,
            configuration_revision="test",
            execution_bundle_digest="d" * 64,
            status="succeeded",
            result_json="{}",
            result_digest=hashlib.sha256(b"{}").hexdigest(),
            output_artifact_ids="[]",
        )
        lane.db.add(operation)
        lane.db.commit()
        with pytest.raises(HTTPException) as caught:
            bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                operation_id=operation.id,
            )
        assert caught.value.detail["error"]["code"] == (
            "task_input_workspace_read_required"
        )
    finally:
        lane.db.close()


def test_uncommitted_workspace_read_operation_is_not_publication_evidence(
    tmp_path, monkeypatch
):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        pending = ToolOperation(
            run_id=lane.run.id,
            project_id=lane.project.id,
            conversation_id=lane.conversation.id,
            principal_id=lane.user.id,
            logical_call_id="pending-workspace-read",
            capability_id="workspace_read_file",
            capability_version="1",
            manifest_digest="a" * 64,
            arguments_json="{}",
            arguments_digest="b" * 64,
            request_digest="c" * 64,
            configuration_revision="test",
            execution_bundle_digest="d" * 64,
            status="succeeded",
            result_json="{}",
            result_digest=hashlib.sha256(b"{}").hexdigest(),
            output_artifact_ids="[]",
        )
        lane.db.add(pending)
        lane.db.flush()

        with pytest.raises(HTTPException) as caught:
            bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                operation_id=pending.id,
            )

        assert caught.value.detail["error"]["code"] == (
            "task_input_workspace_read_uncommitted"
        )
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
    finally:
        lane.db.rollback()
        lane.db.close()


def test_non_object_workspace_read_arguments_are_a_controlled_refusal(
    tmp_path, monkeypatch
):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        result = json.dumps(
            {
                "workspace_id": str(uuid.uuid4()),
                "artifact_id": str(uuid.uuid4()),
                "version_id": str(uuid.uuid4()),
                "sha256": "e" * 64,
                "media_type": "text/plain",
                "size_bytes": 1,
                "offset": 0,
                "content": "x",
                "next_offset": None,
            }
        )
        # Keep the identity pair aligned so the malformed non-object arguments
        # are the actual reason for refusal.
        result_payload = json.loads(result)
        result_payload["version_id"] = result_payload["artifact_id"]
        result = json.dumps(result_payload)
        operation = ToolOperation(
            run_id=lane.run.id,
            project_id=lane.project.id,
            conversation_id=lane.conversation.id,
            principal_id=lane.user.id,
            logical_call_id="list-workspace-arguments",
            capability_id="workspace_read_file",
            capability_version="1",
            manifest_digest="a" * 64,
            arguments_json="[]",
            arguments_digest="b" * 64,
            request_digest="c" * 64,
            configuration_revision="test",
            execution_bundle_digest="d" * 64,
            status="succeeded",
            result_json=result,
            result_digest=hashlib.sha256(result.encode()).hexdigest(),
            output_artifact_ids="[]",
        )
        lane.db.add(operation)
        lane.db.commit()

        with pytest.raises(HTTPException) as caught:
            bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                operation_id=operation.id,
            )
        assert caught.value.detail["error"]["code"] == (
            "task_input_workspace_read_invalid"
        )
        operation.arguments_json = json.dumps(
            {"artifact_id": result_payload["artifact_id"], "offset": 0}
        )
        operation.result_json = "[]"
        operation.result_digest = hashlib.sha256(b"[]").hexdigest()
        lane.db.commit()
        with pytest.raises(HTTPException) as non_object_result:
            bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                operation_id=operation.id,
            )
        assert non_object_result.value.detail["error"]["code"] == (
            "task_input_workspace_read_invalid"
        )
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
    finally:
        lane.db.close()


def test_foreign_scope_workspace_read_operation_is_refused(tmp_path, monkeypatch):
    lane = Lane(tmp_path)
    foreign = Lane(tmp_path / "foreign")
    try:
        task = _v6_task(lane, monkeypatch)
        operation = ToolOperation(
            run_id=foreign.run.id,
            project_id=foreign.project.id,
            conversation_id=foreign.conversation.id,
            principal_id=foreign.user.id,
            logical_call_id="foreign-workspace-read",
            capability_id="workspace_read_file",
            capability_version="1",
            manifest_digest="a" * 64,
            arguments_json="{}",
            arguments_digest="b" * 64,
            request_digest="c" * 64,
            configuration_revision="test",
            execution_bundle_digest="d" * 64,
            status="succeeded",
            result_json="{}",
            result_digest=hashlib.sha256(b"{}").hexdigest(),
            output_artifact_ids="[]",
        )
        lane.db.add(operation)
        lane.db.commit()

        with pytest.raises(HTTPException) as caught:
            bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                operation_id=operation.id,
            )
        assert caught.value.detail["error"]["code"] == "task_input_scope_mismatch"
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
    finally:
        lane.db.close()
        foreign.db.close()


def test_filename_only_workspace_selection_is_refused(tmp_path, monkeypatch):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        with pytest.raises(HTTPException) as caught:
            bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                operation_id="same-name.txt",
            )
        assert caught.value.detail["error"]["code"] == (
            "task_input_reference_required"
        )
    finally:
        lane.db.close()


def test_absent_committed_workspace_result_is_a_controlled_refusal(
    tmp_path, monkeypatch
):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        operation = ToolOperation(
            run_id=lane.run.id,
            project_id=lane.project.id,
            conversation_id=lane.conversation.id,
            principal_id=lane.user.id,
            logical_call_id="workspace-read-without-result",
            capability_id="workspace_read_file",
            capability_version="1",
            manifest_digest="a" * 64,
            arguments_json="{}",
            arguments_digest="b" * 64,
            request_digest="c" * 64,
            configuration_revision="test",
            execution_bundle_digest="d" * 64,
            status="succeeded",
            result_json=None,
            result_digest=None,
            output_artifact_ids="[]",
        )
        lane.db.add(operation)
        lane.db.commit()
        with pytest.raises(HTTPException) as caught:
            bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                operation_id=operation.id,
            )
        assert caught.value.detail["error"]["code"] == (
            "task_input_workspace_read_invalid"
        )
    finally:
        lane.db.close()


@pytest.mark.asyncio
async def test_real_workspace_read_publication_binds_for_consuming_step(
    tmp_path, monkeypatch
):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        task_id = task.id
        conversation_id = lane.conversation.id
        read_manifest = next(
            item
            for item in list_capability_manifests()
            if item.id == "workspace_read_file"
        )
        list_manifest = next(
            item
            for item in list_capability_manifests()
            if item.id == "workspace_list_files"
        )
        ref = CapabilityRef(
            id=read_manifest.id,
            version=read_manifest.version,
            manifest_digest=read_manifest.manifest_digest,
        )
        list_ref = CapabilityRef(
            id=list_manifest.id,
            version=list_manifest.version,
            manifest_digest=list_manifest.manifest_digest,
        )
        plan_row = lane.db.query(TaskPlanRecord).filter_by(task_id=task.id).one()
        plan = TaskPlan.model_validate_json(plan_row.plan_json).model_copy(
            update={
                "steps": (
                    TaskStep(
                        id="read",
                        intent="Read the prior artifact",
                        capability=ref,
                        completion_checks=("the read completes",),
                    ),
                    TaskStep(
                        id="consume",
                        intent="Consume the prior artifact",
                        depends_on=("read",),
                        capability=list_ref,
                        completion_checks=("the artifact is consumed",),
                    ),
                ),
                "available_capabilities": (ref, list_ref),
            }
        )
        plan_row.plan_json = plan.model_dump_json()
        plan_row.digest = plan.digest
        task.digest = plan.digest
        lane.db.commit()
        monkeypatch.setattr(settings, "artifact_root", lane.store.root)
        monkeypatch.setattr(settings, "artifact_storage_id", lane.store.storage_id)
        monkeypatch.setattr(
            settings, "tool_enabled_ids", "workspace_read_file,workspace_list_files"
        )
        artifact = lane.store_artifact(b"real workspace capability bytes")
        same_name_artifact = lane.store_artifact(b"different bytes, same filename")
        unrelated_artifact = lane.store_artifact(b"not selected by any task attempt")
        assert same_name_artifact.display_name == artifact.display_name
        producer = _prior_run(lane)
        artifact.originating_run_id = producer.id
        same_name_artifact.originating_run_id = producer.id
        unrelated_artifact.originating_run_id = producer.id
        producer.execution_configuration = ExecutionConfig(
            graph_kind="tool",
            graph_version=1,
            credential_binding_refs=("producer-only-profile-pin",),
        ).model_dump_json()
        lane.db.commit()
        execution = ExecutionConfig(
            graph_kind="chat",
            graph_version=6,
            allowed_capabilities=(ref,),
            credential_binding_refs=("consumer-only-profile-pin",),
        )
        assert "producer-only-profile-pin" in producer.execution_configuration
        assert "consumer-only-profile-pin" in execution.model_dump_json()
        lane.run.kind = "chat"
        lane.run.graph_version = 6
        lane.run.execution_configuration = execution.model_dump_json()
        lane.db.commit()
        context = lane.context()
        context.execution = execution

        gateway = ToolGateway(TestSessionLocal)
        for ordinal, read_artifact in enumerate((artifact, same_name_artifact), start=1):
            result = await gateway.execute_tool(
                claim=lane.claim,
                context=context,
                logical_call_id=f"model:{ordinal}:read",
                ref=ref,
                arguments={
                    "artifact_id": str(read_artifact.id),
                    "offset": 0,
                    "max_bytes": 4096,
                },
                control=InvocationControl(),
            )
            assert result.status == "succeeded"
            published_operation = lane.db.get(ToolOperation, result.operation_id)
            assert published_operation.credential_binding_ref is None
            lane.db.add(
                TaskStepAttempt(
                    task_id=task_id,
                    run_id=lane.run.id,
                    plan_revision=1,
                    step_id="read",
                    ordinal=ordinal,
                    graph_version=6,
                    status="succeeded",
                    operation_id=result.operation_id,
                )
            )
            lane.db.commit()
        unrelated_result = await gateway.execute_tool(
            claim=lane.claim,
            context=context,
            logical_call_id="model:3:non-task-read",
            ref=ref,
            arguments={
                "artifact_id": str(unrelated_artifact.id),
                "offset": 0,
                "max_bytes": 4096,
            },
            control=InvocationControl(),
        )
        assert unrelated_result.status == "succeeded"
        assert lane.db.query(ToolOperation).filter_by(run_id=lane.run.id).count() == 3
        invocation = SimpleNamespace(
            claim=lane.claim,
            session_factory=TestSessionLocal,
        )
        current_task = SimpleNamespace(task_id=task_id)
        _bind_workspace_inputs_for_step(
            invocation,
            current_task,
            plan_revision=1,
            step_id="read",
            capability_id="workspace_read_file",
        )
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task_id).count() == 0
        for revision, selected_step in ((1, "absent-step"), (2, "consume")):
            with pytest.raises(HTTPException) as caught:
                bind_workspace_reads_for_step(
                    lane.db,
                    claim=lane.claim,
                    task_id=task_id,
                    plan_revision=revision,
                    step_id=selected_step,
                )
            assert caught.value.detail["error"]["code"] == (
                "task_input_step_unapproved"
            ), caught.value.detail
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task_id).count() == 0
        _bind_workspace_inputs_for_step(
            invocation,
            current_task,
            plan_revision=1,
            step_id="consume",
            capability_id="workspace_list_files",
        )
        bindings = (
            lane.db.query(TaskInputBinding).filter_by(task_id=task_id).all()
        )
        assert len(bindings) == 2
        expected = {
            artifact.id: ArtifactRef(
                id=artifact.id,
                sha256=artifact.sha256,
                size_bytes=artifact.size_bytes,
                media_type=artifact.media_type,
            ),
            same_name_artifact.id: ArtifactRef(
                id=same_name_artifact.id,
                sha256=same_name_artifact.sha256,
                size_bytes=same_name_artifact.size_bytes,
                media_type=same_name_artifact.media_type,
            ),
        }
        with pytest.raises(HTTPException) as source_approval:
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task_id,
                plan_revision=1,
                step_id="consume",
                artifact=expected[artifact.id],
                purpose="source",
            )
        assert source_approval.value.detail["error"]["code"] == (
            "task_source_approval_required"
        )
        assert {binding.artifact_id for binding in bindings} == set(expected)
        assert {binding.artifact_id: binding.artifact for binding in bindings} == expected
        assert {binding.step_id for binding in bindings} == {"consume"}
        assert {binding.purpose for binding in bindings} == {"data"}
        assert {binding.producer_run_id for binding in bindings} == {producer.id}
        # A data reference grants no executable-source, connector, or profile
        # authority from the producer.
        assert all(not hasattr(binding, "connector_id") for binding in bindings)
        assert all(not hasattr(binding, "profile_id") for binding in bindings)
        lane.db.commit()
        lane.db.expunge_all()
        reloaded = lane.db.query(TaskInputBinding).filter_by(task_id=task_id).all()
        assert {
            binding.artifact_id: binding.artifact for binding in reloaded
        } == expected
        session = (
            lane.db.query(ConversationSession)
            .filter_by(conversation_id=conversation_id)
            .one()
        )
        session.epoch += 1
        lane.db.commit()
        with pytest.raises(HTTPException) as stale_epoch:
            bind_workspace_reads_for_step(
                lane.db,
                claim=lane.claim,
                task_id=task_id,
                plan_revision=1,
                step_id="consume",
            )
        assert stale_epoch.value.detail["error"]["code"] == (
            "task_input_authority_changed"
        )
    finally:
        lane.db.close()
