from __future__ import annotations

import hashlib
import json
import uuid

import pytest
from fastapi import HTTPException

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.config import settings
from src.openship.execution.models import ToolOperation
from src.openship.runs.tasks.inputs import bind_workspace_read_input
from src.openship.runs.tasks.models import TaskInputBinding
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
        with pytest.raises(HTTPException):
            bind_workspace_read_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                operation_id=uuid.uuid4(),
            )
    finally:
        lane.db.close()
