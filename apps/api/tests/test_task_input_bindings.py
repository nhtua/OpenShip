from __future__ import annotations

import hashlib
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.chat.models import Conversation
from src.openship.config import settings
from src.openship.execution.admission import resolve_chat_inputs
from src.openship.execution.publication import ToolPublicationError
from src.openship.runs.models import Run
from src.openship.runs.tasks.contracts import TaskPlan, TaskStep
from src.openship.runs.tasks.inputs import bind_task_input
from src.openship.runs.tasks.models import (
    TaskInputBinding,
    TaskPlanRecord,
    TaskRecord,
)
from src.openship.sandboxes.tool import prepare_execution
from tests.sandboxes.test_tool import Lane


def _v6_task(lane: Lane, monkeypatch) -> TaskRecord:
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", lane.store.root)
    monkeypatch.setattr(settings, "artifact_storage_id", lane.store.storage_id)
    lane.run.graph_version = 6
    task = TaskRecord(
        run_id=lane.run.id,
        project_id=lane.project.id,
        conversation_id=lane.conversation.id,
        initiator_id=lane.user.id,
        graph_version=6,
        current_revision=1,
    )
    lane.db.add(task)
    lane.db.commit()
    plan = TaskPlan(
        revision=1,
        intent="Analyze the approved workspace artifact.",
        steps=(
            TaskStep(
                id="analyze",
                intent="Analyze the selected data.",
                completion_checks=("Produce a verified analysis.",),
            ),
        ),
        status="validated",
    )
    lane.db.add(
        TaskPlanRecord(
            task_id=task.id,
            run_id=lane.run.id,
            revision=1,
            digest=plan.digest,
            status="validated",
            plan_json=plan.model_dump_json(),
        )
    )
    task.digest = plan.digest
    lane.db.commit()
    return task


def _prior_run(lane: Lane) -> Run:
    run = Run(
        conversation_id=lane.conversation.id,
        project_id=lane.project.id,
        client_request_id=str(uuid.uuid4()),
        status="completed",
        kind="chat",
        graph_version=6,
    )
    lane.db.add(run)
    lane.db.flush()
    return run


def test_prior_run_workspace_read_can_bind_exact_file(tmp_path, monkeypatch):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        content = b"prior run's actual bytes"
        producer = _prior_run(lane)
        artifact = lane.store_artifact(content)
        artifact.originating_run_id = producer.id
        lane.db.commit()
        ref = ArtifactRef(
            id=artifact.id,
            sha256=hashlib.sha256(content).hexdigest(),
            size_bytes=len(content),
            media_type="text/plain",
        )

        binding = bind_task_input(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=1,
            step_id="analyze",
            artifact=ref,
            purpose="data",
        )

        assert binding.artifact_id == artifact.id
        assert binding.artifact_sha256 == ref.sha256
        assert binding.producer_run_id == producer.id
        assert binding.artifact == ref
        lane.db.commit()
        with lane.context().session_factory() as fresh:
            reloaded = fresh.get(TaskInputBinding, binding.id)
            assert reloaded.artifact == ref
        assert resolve_chat_inputs(
            lane.db,
            claim=lane.claim,
            requested_ids=(artifact.id,),
            selected=(),
            step_id="analyze",
        ) == (ref,)
        with pytest.raises(HTTPException) as wrong_step:
            resolve_chat_inputs(
                lane.db,
                claim=lane.claim,
                requested_ids=(artifact.id,),
                selected=(),
                step_id="another-step",
            )
        assert wrong_step.value.detail["error"]["code"] == "tool_input_unavailable"
        with lane.context().session_factory() as fresh:
            incomplete = fresh.get(TaskInputBinding, binding.id)
            incomplete.artifact_size_bytes = None
            fresh.commit()
        lane.db.expire_all()
        with pytest.raises(HTTPException) as incomplete_reference:
            resolve_chat_inputs(
                lane.db,
                claim=lane.claim,
                requested_ids=(artifact.id,),
                selected=(),
                step_id="analyze",
            )
        assert incomplete_reference.value.detail["error"]["code"] == "tool_input_unavailable"
        with lane.context().session_factory() as fresh:
            complete = fresh.get(TaskInputBinding, binding.id)
            complete.artifact_size_bytes = ref.size_bytes
            complete.artifact_media_type = "application/json"
            fresh.commit()
        lane.db.expire_all()
        with pytest.raises(HTTPException) as changed_reference:
            resolve_chat_inputs(
                lane.db,
                claim=lane.claim,
                requested_ids=(artifact.id,),
                selected=(),
                step_id="analyze",
            )
        assert changed_reference.value.detail["error"]["code"] == "tool_input_unavailable"
        with lane.store.open_verified(artifact) as stream:
            assert stream.read() == content
    finally:
        lane.db.close()


def test_listing_name_grants_no_input_or_source_authority(tmp_path, monkeypatch):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        artifact = lane.store_artifact(b"source")
        producer = _prior_run(lane)
        artifact.originating_run_id = producer.id
        lane.db.commit()
        with pytest.raises(HTTPException) as refused:
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                artifact="source.txt",
                purpose="source",
            )

        assert refused.value.detail["error"]["code"] == "task_input_reference_required"
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
        with pytest.raises(HTTPException) as execute_refused:
            resolve_chat_inputs(
                lane.db, claim=lane.claim, requested_ids=(artifact.id,), selected=()
            )
        assert execute_refused.value.detail["error"]["code"] == "tool_input_unavailable"
    finally:
        lane.db.close()


def test_binding_requires_a_step_in_the_current_validated_plan(tmp_path, monkeypatch):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        artifact = lane.store_artifact(b"candidate")
        ref = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )

        with pytest.raises(HTTPException) as refused:
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="invented-step",
                artifact=ref,
                purpose="data",
            )

        assert refused.value.detail["error"]["code"] == "task_input_step_unapproved"
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
    finally:
        lane.db.close()


def test_dispatch_revalidates_current_plan_after_binding(tmp_path, monkeypatch):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        artifact = lane.store_artifact(b"approved data")
        ref = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        bind_task_input(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=1,
            step_id="analyze",
            artifact=ref,
            purpose="data",
        )
        plan_row = lane.db.query(TaskPlanRecord).filter_by(task_id=task.id).one()
        plan_row.status = "proposed"
        lane.db.commit()

        with pytest.raises(HTTPException) as refused:
            resolve_chat_inputs(
                lane.db,
                claim=lane.claim,
                requested_ids=(artifact.id,),
                selected=(),
                step_id="analyze",
            )

        assert refused.value.detail["error"]["code"] == "task_input_step_unapproved"
    finally:
        lane.db.close()


def test_planning_v2_gate_blocks_input_binding_when_disabled(tmp_path, monkeypatch):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        monkeypatch.setattr(settings, "planning_v2_enabled", False)
        artifact = lane.store_artifact(b"candidate")
        ref = ArtifactRef(
            id=artifact.id, sha256=artifact.sha256,
            size_bytes=artifact.size_bytes, media_type=artifact.media_type,
        )

        with pytest.raises(HTTPException) as refused:
            bind_task_input(
                lane.db, claim=lane.claim, task_id=task.id, plan_revision=1,
                step_id="analyze", artifact=ref, purpose="data",
            )

        assert refused.value.detail["error"]["code"] == "planning_v2_disabled"
    finally:
        lane.db.close()


@pytest.mark.parametrize("change", ["pruned", "missing", "changed"])
def test_missing_or_changed_bytes_blocks_only_current_work(tmp_path, monkeypatch, change):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        artifact = lane.store_artifact(b"durable evidence")
        artifact.originating_run_id = _prior_run(lane).id
        lane.db.commit()
        ref = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        binding = bind_task_input(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=1,
            step_id="analyze",
            artifact=ref,
            purpose="data",
        )
        if change == "pruned":
            artifact.status = "unavailable"
            expected_code = "task_input_unavailable"
        elif change == "missing":
            (lane.store.root / artifact.relative_storage_key).unlink()
            expected_code = "task_input_bytes_unavailable"
        else:
            path = lane.store.root / artifact.relative_storage_key
            path.write_bytes(b"altered evidence")
            expected_code = "task_input_digest_changed"
        lane.db.commit()

        if change == "pruned":
            with pytest.raises(HTTPException) as refused:
                resolve_chat_inputs(
                    lane.db, claim=lane.claim, requested_ids=(artifact.id,),
                    selected=(), step_id="analyze",
                )
            assert refused.value.detail["error"]["code"] == expected_code
        else:
            source = lane.store_artifact(b"valid source")
            request = SimpleNamespace(
                root_run_id=lane.run.id,
                source=ArtifactRef(
                    id=source.id, sha256=source.sha256,
                    size_bytes=source.size_bytes, media_type=source.media_type,
                ),
                inputs=(
                    SimpleNamespace(alias="evidence", artifact=ref),
                ),
            )
            with pytest.raises(ToolPublicationError) as refused:
                prepare_execution(
                    lane.db, claim=lane.claim, request=request, store=lane.store
                )
            assert refused.value.code == expected_code
        assert lane.db.get(TaskRecord, task.id).status == "unknown"
        assert lane.db.get(TaskInputBinding, binding.id) is not None
        assert lane.db.get(Conversation, lane.conversation.id) is not None
    finally:
        lane.db.close()


def test_foreign_scope_and_duplicate_names_do_not_alias(tmp_path, monkeypatch):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        first_bytes, second_bytes = b"first", b"second"
        producer = _prior_run(lane)
        first = lane.store_artifact(first_bytes)
        second = lane.store_artifact(second_bytes)
        first.display_name = second.display_name = "same.txt"
        first.originating_run_id = second.originating_run_id = producer.id
        lane.db.commit()
        first_ref = ArtifactRef(
            id=first.id, sha256=first.sha256, size_bytes=first.size_bytes,
            media_type=first.media_type,
        )
        second_ref = ArtifactRef(
            id=second.id, sha256=second.sha256, size_bytes=second.size_bytes,
            media_type=second.media_type,
        )

        first_binding = bind_task_input(
            lane.db, claim=lane.claim, task_id=task.id, plan_revision=1,
            step_id="analyze", artifact=first_ref, purpose="data",
        )
        second_binding = bind_task_input(
            lane.db, claim=lane.claim, task_id=task.id, plan_revision=1,
            step_id="analyze", artifact=second_ref, purpose="data",
        )
        assert first_binding.artifact_id != second_binding.artifact_id
        assert first_binding.artifact_sha256 != second_binding.artifact_sha256
        assert resolve_chat_inputs(
            lane.db,
            claim=lane.claim,
            requested_ids=(first.id, second.id),
            selected=(),
            step_id="analyze",
        ) == (first_ref, second_ref)

        other_conversation = Conversation(
            user_id=lane.user.id, project_id=lane.project.id, title="other"
        )
        lane.db.add(other_conversation)
        lane.db.commit()
        foreign = lane.store_artifact(
            b"foreign", conversation_id=other_conversation.id
        )
        foreign_ref = ArtifactRef(
            id=foreign.id, sha256=foreign.sha256, size_bytes=foreign.size_bytes,
            media_type=foreign.media_type,
        )
        with pytest.raises(HTTPException) as refused:
            bind_task_input(
                lane.db, claim=lane.claim, task_id=task.id, plan_revision=1,
                step_id="analyze", artifact=foreign_ref, purpose="data",
            )
        assert refused.value.detail["error"]["code"] == "task_input_scope_mismatch"
    finally:
        lane.db.close()


def test_rebind_is_idempotent_and_plan_revision_preserves_step_identity(tmp_path, monkeypatch):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        artifact = lane.store_artifact(b"same exact input")
        artifact.originating_run_id = _prior_run(lane).id
        lane.db.commit()
        ref = ArtifactRef(
            id=artifact.id, sha256=artifact.sha256, size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        first = bind_task_input(
            lane.db, claim=lane.claim, task_id=task.id, plan_revision=1,
            step_id="analyze", artifact=ref, purpose="data",
        )
        again = bind_task_input(
            lane.db, claim=lane.claim, task_id=task.id, plan_revision=1,
            step_id="analyze", artifact=ref, purpose="data",
        )
        task.current_revision = 2
        plan = TaskPlan(
            revision=2,
            intent="Analyze the approved workspace artifact.",
            steps=(
                TaskStep(
                    id="analyze",
                    intent="Analyze the selected data.",
                    completion_checks=("Produce a verified analysis.",),
                ),
            ),
            status="validated",
        )
        lane.db.add(
            TaskPlanRecord(
                task_id=task.id,
                run_id=lane.run.id,
                revision=2,
                digest=plan.digest,
                status="validated",
                plan_json=plan.model_dump_json(),
            )
        )
        task.digest = plan.digest
        lane.db.commit()
        revised = bind_task_input(
            lane.db, claim=lane.claim, task_id=task.id, plan_revision=2,
            step_id="analyze", artifact=ref, purpose="data",
        )

        assert first.id == again.id
        assert revised.id != first.id
        assert revised.step_id == first.step_id
    finally:
        lane.db.close()


def test_consumer_does_not_inherit_producer_permissions(tmp_path, monkeypatch):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        artifact = lane.store_artifact(b"previous source")
        producer_run_id = uuid.uuid4()
        artifact.originating_run_id = producer_run_id
        lane.db.commit()
        ref = ArtifactRef(
            id=artifact.id, sha256=artifact.sha256, size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )

        with pytest.raises(HTTPException) as refused:
            bind_task_input(
                lane.db, claim=lane.claim, task_id=task.id, plan_revision=1,
                step_id="analyze", artifact=ref, purpose="source",
            )

        assert refused.value.detail["error"]["code"] == "task_source_approval_required"
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
        assert lane.db.get(Run, producer_run_id) is None
    finally:
        lane.db.close()
