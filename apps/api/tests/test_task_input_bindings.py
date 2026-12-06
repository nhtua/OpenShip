from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, event, func, insert, update
from sqlalchemy.exc import IntegrityError

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.chat.models import Conversation
from src.openship.config import settings
from src.openship.execution.admission import (
    _require_declared_step_inputs,
    resolve_chat_inputs,
    resolve_operation_input_pins,
)
from src.openship.execution.publication import ToolPublicationError
from src.openship.runs.models import Run, RunJob
from src.openship.runs.sessions.eligibility import STATE_VERSION
from src.openship.runs.sessions.models import ConversationSession
from src.openship.runs.tasks.contracts import TaskPlan, TaskStep
from src.openship.runs.tasks.inputs import bind_task_input
from src.openship.runs.tasks.models import (
    TaskInputBinding,
    TaskPlanRecord,
    TaskRecord,
)
from src.openship.runs.tasks.v6_contracts import (
    PlannedInput,
    StepOutputRef,
    TaskPlanV2,
    TaskStepV2,
)
from src.openship.sandboxes.tool import prepare_execution
from tests.sandboxes.test_tool import Lane


def _v6_task(lane: Lane, monkeypatch) -> TaskRecord:
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", lane.store.root)
    monkeypatch.setattr(settings, "artifact_storage_id", lane.store.storage_id)
    store_artifact = lane.store_artifact

    def store_artifact_with_producer(*args, **kwargs):
        artifact = store_artifact(*args, **kwargs)
        artifact.originating_run_id = lane.run.id
        lane.db.commit()
        return artifact

    monkeypatch.setattr(lane, "store_artifact", store_artifact_with_producer)
    lane.run.graph_version = 6
    lane.run.kind = "chat"
    session = ConversationSession(
        conversation_id=lane.conversation.id,
        project_id=lane.project.id,
        epoch=1,
        graph_version=6,
        state_version=STATE_VERSION,
        owner_run_id=lane.run.id,
        owner_fence=lane.claim.fence,
        status="active",
    )
    lane.db.add(session)
    lane.db.flush()
    lane.run.session_id = session.id
    task = TaskRecord(
        run_id=lane.run.id,
        project_id=lane.project.id,
        conversation_id=lane.conversation.id,
        initiator_id=lane.user.id,
        graph_version=6,
        current_revision=1,
        status="planned",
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
        with lane.context().session_factory() as fresh:
            persisted_binding = fresh.get(TaskInputBinding, binding.id)
            assert persisted_binding is not None
            assert persisted_binding.artifact == ref
        plan_row = (
            lane.db.query(TaskPlanRecord).filter_by(task_id=task.id, revision=1).one()
        )
        session = (
            lane.db.query(ConversationSession)
            .filter_by(conversation_id=lane.conversation.id)
            .one()
        )
        assert binding.plan_id == plan_row.id
        assert binding.plan_digest == plan_row.digest
        assert binding.session_id == session.id
        assert binding.session_epoch == session.epoch
        lane.db.commit()
        with lane.context().session_factory() as fresh:
            reloaded = fresh.get(TaskInputBinding, binding.id)
            assert reloaded.artifact == ref
            assert reloaded.plan_id == plan_row.id
            assert reloaded.plan_digest == plan_row.digest
            assert reloaded.session_id == session.id
            assert reloaded.session_epoch == session.epoch
        with pytest.raises(HTTPException) as staging_refused:
            resolve_chat_inputs(
                lane.db,
                claim=lane.claim,
                requested_ids=(artifact.id,),
                selected=(),
                step_id="analyze",
            )
        assert staging_refused.value.detail["error"]["code"] == (
            "task_input_authority_unavailable"
        )
        with pytest.raises(HTTPException) as missing_step:
            resolve_chat_inputs(
                lane.db,
                claim=lane.claim,
                requested_ids=(artifact.id,),
                selected=(),
            )
        assert missing_step.value.detail["error"]["code"] == (
            "task_input_authority_unavailable"
        )
        assert "current task step" in missing_step.value.detail["error"]["message"]
        with lane.store.open_verified(artifact) as stream:
            assert stream.read() == content
    finally:
        lane.db.close()


@pytest.mark.parametrize("graph_version", [1, 2, 3, 4, 5, 6])
def test_resolve_chat_inputs_keeps_submission_pins_across_graph_versions(
    tmp_path, graph_version
):
    lane = Lane(tmp_path)
    try:
        lane.run.graph_version = graph_version
        artifact = lane.store_artifact(b"submission-pinned input")
        reference = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        assert resolve_chat_inputs(
            lane.db,
            claim=lane.claim,
            requested_ids=(artifact.id,),
            selected=(reference,),
        ) == (reference,)
    finally:
        lane.db.close()


def test_changed_artifact_producer_refuses_binding_replay(tmp_path, monkeypatch):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        original_producer = _prior_run(lane)
        replacement_producer = _prior_run(lane)
        artifact = lane.store_artifact(b"producer replay")
        artifact.originating_run_id = original_producer.id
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
        lane.db.commit()
        binding = lane.db.get(TaskInputBinding, binding.id)
        artifact.originating_run_id = replacement_producer.id
        lane.db.commit()

        with pytest.raises(HTTPException) as refused:
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                artifact=ref,
                purpose="data",
            )

        assert refused.value.detail["error"]["code"] == "task_input_authority_changed"
        lane.db.expire_all()
        persisted = lane.db.get(TaskInputBinding, binding.id)
        assert persisted.producer_run_id == original_producer.id
    finally:
        lane.db.close()


def test_binding_without_producer_is_refused_without_mutation(tmp_path, monkeypatch):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        artifact = lane.store_artifact(b"producer is required")
        artifact.originating_run_id = None
        lane.db.flush()
        lane.db.commit()
        ref = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        binding_count = lane.db.query(TaskInputBinding).count()

        with pytest.raises(HTTPException) as refused:
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                artifact=ref,
                purpose="data",
            )

        assert refused.value.detail["error"]["code"] == "task_input_producer_missing"
        assert lane.db.query(TaskInputBinding).count() == binding_count
    finally:
        lane.db.close()


def test_legacy_producer_marker_is_nullable_and_unused_by_runtime():
    assert TaskInputBinding.__table__.c.producer_run_required.nullable
    assert "producer_run_required" not in bind_task_input.__code__.co_names


def test_replay_refuses_persisted_null_producer(tmp_path, monkeypatch):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        producer = _prior_run(lane)
        artifact = lane.store_artifact(b"producer cleared")
        artifact.originating_run_id = producer.id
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
        lane.db.commit()
        binding = lane.db.get(TaskInputBinding, binding.id)
        legacy_values = {
            column.key: getattr(binding, column.key)
            for column in TaskInputBinding.__table__.columns
            if column.key != "created_at"
        }
        legacy_values["producer_run_id"] = None
        legacy_values["producer_run_required"] = False
        lane.db.execute(
            delete(TaskInputBinding).where(TaskInputBinding.id == binding.id)
        )
        lane.db.execute(insert(TaskInputBinding).values(**legacy_values))
        lane.db.commit()
        lane.db.expire_all()
        binding = lane.db.get(TaskInputBinding, binding.id)
        assert binding.artifact is None

        with pytest.raises(HTTPException) as refused:
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                artifact=ref,
                purpose="data",
            )

        assert refused.value.detail["error"]["code"] == "task_input_producer_missing"
    finally:
        lane.db.close()


def test_replay_refreshes_cached_binding_after_persisted_invalidation(
    tmp_path, monkeypatch
):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        artifact = lane.store_artifact(b"external invalidation")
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
        lane.db.commit()
        lane.db.expire_on_commit = False
        cached = lane.db.get(TaskInputBinding, binding.id)
        assert cached.producer_run_id == lane.run.id

        lane.db.execute(
            update(TaskInputBinding)
            .where(TaskInputBinding.id == binding.id)
            .values(producer_run_id=None),
            execution_options={"synchronize_session": False},
        )
        lane.db.commit()
        assert cached.producer_run_id == lane.run.id
        binding_count = lane.db.query(TaskInputBinding).count()

        with pytest.raises(HTTPException) as refused:
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                artifact=ref,
                purpose="data",
            )

        assert refused.value.detail["error"]["code"] == "task_input_producer_missing"
        assert lane.db.query(TaskInputBinding).count() == binding_count
    finally:
        lane.db.close()


def test_deleting_input_producer_invalidates_binding_authority(tmp_path, monkeypatch):
    lane = Lane(tmp_path)
    engine = lane.db.get_bind()

    def set_sqlite_foreign_keys(connection, _record, _proxy=None):
        cursor = connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    def clear_sqlite_foreign_keys(connection, _record):
        cursor = connection.cursor()
        cursor.execute("PRAGMA foreign_keys=OFF")
        cursor.close()

    try:
        task = _v6_task(lane, monkeypatch)
        event.listen(engine, "checkout", set_sqlite_foreign_keys)
        event.listen(engine, "checkin", clear_sqlite_foreign_keys)
        lane.db.connection().exec_driver_sql("PRAGMA foreign_keys=ON")
        assert (
            lane.db.connection().exec_driver_sql("PRAGMA foreign_keys").scalar_one()
            == 1
        )
        producer = _prior_run(lane)
        producer_id = producer.id
        replacement = _prior_run(lane)
        artifact = lane.store_artifact(b"deleted producer")
        artifact.originating_run_id = producer.id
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
        lane.db.commit()
        assert binding.producer_run_id == producer.id
        with (
            pytest.raises(
                IntegrityError, match="task input authority pins are immutable"
            ),
            lane.db.begin_nested(),
        ):
            lane.db.execute(
                update(TaskInputBinding)
                .where(TaskInputBinding.id == binding.id)
                .values(producer_run_id=replacement.id)
            )

        fk_rows = (
            lane.db.connection()
            .exec_driver_sql("PRAGMA foreign_key_list(task_input_bindings)")
            .all()
        )
        assert any(
            row[2] == "runs"
            and row[3] == "producer_run_id"
            and row[6].upper() == "SET NULL"
            for row in fk_rows
        )
        assert (
            lane.db.connection().exec_driver_sql("PRAGMA foreign_keys").scalar_one()
            == 1
        )
        lane.db.delete(producer)
        lane.db.commit()
        assert lane.db.get(Run, producer_id) is None

        lane.db.expire_all()
        persisted = lane.db.get(TaskInputBinding, binding.id)
        assert persisted.producer_run_id is None
        with (
            pytest.raises(
                IntegrityError, match="task input authority pins are immutable"
            ),
            lane.db.begin_nested(),
        ):
            lane.db.execute(
                update(TaskInputBinding)
                .where(TaskInputBinding.id == binding.id)
                .values(producer_run_id=producer_id)
            )
        with pytest.raises(HTTPException) as refused:
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                artifact=ref,
                purpose="data",
            )
        assert refused.value.detail["error"]["code"] == "task_input_producer_missing"
        assert (
            refused.value.detail["error"]["message"]
            == "The task input has no producer run and is incomplete"
        )
    finally:
        lane.db.close()
        event.remove(engine, "checkout", set_sqlite_foreign_keys)
        event.remove(engine, "checkin", clear_sqlite_foreign_keys)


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
        assert execute_refused.value.detail["error"]["code"] == (
            "task_input_authority_unavailable"
        )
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


def test_binding_rejects_plan_record_from_another_run(tmp_path, monkeypatch):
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
        plan_row = lane.db.query(TaskPlanRecord).filter_by(task_id=task.id).one()
        plan_row.run_id = _prior_run(lane).id
        lane.db.commit()

        with pytest.raises(HTTPException) as refused:
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                artifact=ref,
                purpose="data",
            )

        assert refused.value.detail["error"]["code"] == "task_input_step_unapproved"
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
    finally:
        lane.db.close()


def test_binding_rejects_non_chat_graph_six_run(tmp_path, monkeypatch):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        lane.run.kind = "tool"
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
                step_id="analyze",
                artifact=ref,
                purpose="data",
            )

        assert refused.value.detail["error"]["code"] == "task_input_scope_mismatch"
    finally:
        lane.db.close()


def test_binding_rechecks_plan_after_artifact_io(tmp_path, monkeypatch):
    from src.openship.runs.tasks import inputs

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
        verify = inputs._verify_artifact_bytes

        def revoke_plan(row, reference):
            verify(row, reference)
            plan = lane.db.query(TaskPlanRecord).filter_by(task_id=task.id).one()
            revised = TaskPlan(
                revision=1,
                intent="A changed but still validated plan.",
                steps=(
                    TaskStep(
                        id="analyze",
                        intent="Analyze the selected data differently.",
                        completion_checks=("Produce a verified analysis.",),
                    ),
                ),
                status="validated",
            )
            plan.digest = revised.digest
            plan.plan_json = revised.model_dump_json()
            task.digest = revised.digest
            lane.db.commit()

        monkeypatch.setattr(inputs, "_verify_artifact_bytes", revoke_plan)
        with pytest.raises(HTTPException) as refused:
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                artifact=ref,
                purpose="data",
            )

        assert refused.value.detail["error"]["code"] == "task_input_authority_changed"
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
    finally:
        lane.db.close()


@pytest.mark.parametrize(
    ("field", "changed"),
    [
        ("status", "cancelled"),
        ("status", "completed"),
        ("status", "blocked"),
        ("status", "failed"),
        ("graph_version", 5),
    ],
)
def test_binding_rechecks_task_status_and_version_after_artifact_io(
    tmp_path, monkeypatch, field, changed
):
    from src.openship.runs.tasks import inputs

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
        verify = inputs._verify_artifact_bytes

        def change_task(row, reference):
            verify(row, reference)
            current = lane.db.query(TaskRecord).filter_by(id=task.id).one()
            setattr(current, field, changed)
            lane.db.commit()

        monkeypatch.setattr(inputs, "_verify_artifact_bytes", change_task)
        with pytest.raises(HTTPException) as refused:
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                artifact=ref,
                purpose="data",
            )

        assert refused.value.detail["error"]["code"] == "task_input_authority_changed"
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
    finally:
        lane.db.close()


def test_binding_rechecks_database_lease_after_artifact_io(tmp_path, monkeypatch):
    from src.openship.runs.tasks import inputs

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
        verify = inputs._verify_artifact_bytes

        def expire_lease(row, reference):
            verify(row, reference)
            job = lane.db.query(RunJob).filter_by(run_id=lane.run.id).one()
            job.lease_until = datetime.now(UTC).replace(tzinfo=None)
            lane.db.commit()

        monkeypatch.setattr(inputs, "_verify_artifact_bytes", expire_lease)
        with pytest.raises(HTTPException) as refused:
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                artifact=ref,
                purpose="data",
            )

        assert refused.value.detail["error"]["code"] == "lease_lost"
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
    finally:
        lane.db.close()


def test_failed_session_lock_does_not_poison_caller_transaction(tmp_path, monkeypatch):
    from src.openship.runs.sessions import admission as session_admission
    from src.openship.runs.sessions.admission import SessionAdmissionError
    from src.openship.runs.tasks import inputs

    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        persisted_title = lane.conversation.title
        artifact = lane.store_artifact(b"candidate")
        lane.conversation.title = "caller-owned uncommitted edit"
        ref = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        verify_calls = []
        verify = inputs._verify_artifact_bytes
        real_lock = session_admission.lock_session_claim

        def count_verify(row, reference):
            verify_calls.append(row.id)
            verify(row, reference)

        def fail_after_scope_lock(db, *, claim):
            db.query(Conversation).filter_by(
                id=lane.conversation.id
            ).with_for_update().first()
            raise SessionAdmissionError("injected failure after scope lock")

        monkeypatch.setattr(inputs, "_verify_artifact_bytes", count_verify)
        monkeypatch.setattr(
            session_admission, "lock_session_claim", fail_after_scope_lock
        )
        with pytest.raises(HTTPException) as first:
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                artifact=ref,
                purpose="data",
            )
        assert first.value.detail["error"]["code"] == "task_input_authority_changed"
        assert lane.conversation.title == "caller-owned uncommitted edit"
        assert lane.db.is_modified(lane.conversation)
        with lane.context().session_factory() as fresh:
            assert (
                fresh.get(Conversation, lane.conversation.id).title == persisted_title
            )

        assert verify_calls == [artifact.id]
        monkeypatch.setattr(session_admission, "lock_session_claim", real_lock)
        bind_task_input(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=1,
            step_id="analyze",
            artifact=ref,
            purpose="data",
        )
        assert verify_calls == [artifact.id, artifact.id]
        assert lane.conversation.title == "caller-owned uncommitted edit"
        assert lane.db.is_modified(lane.conversation)
    finally:
        lane.db.close()


def test_repeated_direct_bind_uses_owned_transactions(tmp_path, monkeypatch):
    from src.openship.runs.tasks import inputs

    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        first = lane.store_artifact(b"first")
        second = lane.store_artifact(b"second")
        verified = []
        verify = inputs._verify_artifact_bytes

        def count_verification(row, reference):
            verified.append(row.id)
            verify(row, reference)

        monkeypatch.setattr(inputs, "_verify_artifact_bytes", count_verification)
        bind_task_input(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=1,
            step_id="analyze",
            artifact=ArtifactRef(
                id=first.id,
                sha256=first.sha256,
                size_bytes=first.size_bytes,
                media_type=first.media_type,
            ),
            purpose="data",
        )

        bind_task_input(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=1,
            step_id="analyze",
            artifact=ArtifactRef(
                id=second.id,
                sha256=second.sha256,
                size_bytes=second.size_bytes,
                media_type=second.media_type,
            ),
            purpose="data",
        )
        assert verified == [first.id, second.id]
    finally:
        lane.db.close()


def test_admission_refuses_binding_without_durable_session_pins(tmp_path, monkeypatch):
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

        assert refused.value.detail["error"]["code"] == (
            "task_input_authority_unavailable"
        )
    finally:
        lane.db.close()


def test_sandbox_staging_fails_closed_without_pinned_task_authority(
    tmp_path, monkeypatch
):
    lane = Lane(tmp_path)
    try:
        _v6_task(lane, monkeypatch)
        source = lane.store_artifact(b"source bytes")
        candidate = lane.store_artifact(b"candidate data")
        request = SimpleNamespace(
            root_run_id=lane.run.id,
            source=ArtifactRef(
                id=source.id,
                sha256=source.sha256,
                size_bytes=source.size_bytes,
                media_type=source.media_type,
            ),
            inputs=(
                SimpleNamespace(
                    alias="data",
                    artifact=ArtifactRef(
                        id=candidate.id,
                        sha256=candidate.sha256,
                        size_bytes=candidate.size_bytes,
                        media_type=candidate.media_type,
                    ),
                ),
            ),
        )

        with pytest.raises(ToolPublicationError) as refused:
            prepare_execution(
                lane.db, claim=lane.claim, request=request, store=lane.store
            )

        assert refused.value.code == "task_input_authority_unavailable"
    finally:
        lane.db.close()


def test_sandbox_stages_only_the_bytes_from_the_current_task_binding(
    tmp_path, monkeypatch
):
    from src.openship.execution.admission import resolve_operation_input_pins

    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        source = lane.store_artifact(b"approved source")
        candidate = lane.store_artifact(b"exact approved input")
        ref = ArtifactRef(
            id=candidate.id,
            sha256=candidate.sha256,
            size_bytes=candidate.size_bytes,
            media_type=candidate.media_type,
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
        pin = resolve_operation_input_pins(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            step_id="analyze",
            artifacts=(ref,),
        )[0]
        request = SimpleNamespace(
            root_run_id=lane.run.id,
            source=ArtifactRef(
                id=source.id,
                sha256=source.sha256,
                size_bytes=source.size_bytes,
                media_type=source.media_type,
            ),
            inputs=(SimpleNamespace(alias="data", artifact=ref),),
            operation_id=uuid.uuid4(),
            task_input_pins=(pin,),
        )

        prepared = prepare_execution(
            lane.db, claim=lane.claim, request=request, store=lane.store
        )

        assert prepared.inputs == {"data": b"exact approved input"}
        assert pin.artifact == ref
        assert (
            pin.binding_id
            == lane.db.query(TaskInputBinding)
            .filter_by(task_id=task.id, artifact_id=candidate.id)
            .one()
            .id
        )
    finally:
        lane.db.close()


def test_sandbox_refuses_a_revoked_binding_before_reading_input_bytes(
    tmp_path, monkeypatch
):
    from src.openship.execution.admission import resolve_operation_input_pins

    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        source = lane.store_artifact(b"approved source")
        candidate = lane.store_artifact(b"exact approved input")
        ref = ArtifactRef(
            id=candidate.id,
            sha256=candidate.sha256,
            size_bytes=candidate.size_bytes,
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
        pin = resolve_operation_input_pins(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            step_id="analyze",
            artifacts=(ref,),
        )[0]
        lane.db.delete(binding)
        lane.db.commit()
        request = SimpleNamespace(
            root_run_id=lane.run.id,
            source=ArtifactRef(
                id=source.id,
                sha256=source.sha256,
                size_bytes=source.size_bytes,
                media_type="text/plain",
            ),
            inputs=(SimpleNamespace(alias="data", artifact=ref),),
            operation_id=uuid.uuid4(),
            task_input_pins=(pin,),
        )
        reads = []
        open_verified = lane.store.open_verified

        def record_read(row):
            reads.append(row.id)
            return open_verified(row)

        monkeypatch.setattr(lane.store, "open_verified", record_read)
        with pytest.raises(ToolPublicationError) as refused:
            prepare_execution(
                lane.db, claim=lane.claim, request=request, store=lane.store
            )

        assert refused.value.code == "task_input_binding_revoked"
        assert reads == []
    finally:
        lane.db.close()


def test_sandbox_staging_reports_disabled_v6_gate(tmp_path, monkeypatch):
    lane = Lane(tmp_path)
    try:
        _v6_task(lane, monkeypatch)
        monkeypatch.setattr(settings, "planning_v2_enabled", False)
        request = SimpleNamespace(root_run_id=lane.run.id, source=None, inputs=())

        with pytest.raises(ToolPublicationError) as refused:
            prepare_execution(
                lane.db, claim=lane.claim, request=request, store=lane.store
            )

        assert refused.value.code == "planning_v2_disabled"
    finally:
        lane.db.close()


@pytest.mark.parametrize(
    ("claim_graph", "request_graph"),
    [(1, 6), (6, 5)],
)
def test_prepare_execution_rejects_claim_request_root_mismatch(
    tmp_path, monkeypatch, claim_graph, request_graph
):
    lane = Lane(tmp_path)
    try:
        if claim_graph == 6:
            _v6_task(lane, monkeypatch)
        else:
            lane.run.graph_version = claim_graph
            lane.db.commit()
        other_root = Run(
            conversation_id=lane.conversation.id,
            project_id=lane.project.id,
            client_request_id=str(uuid.uuid4()),
            status="completed",
            kind="chat" if request_graph in (5, 6) else "tool",
            graph_version=request_graph,
        )
        lane.db.add(other_root)
        lane.db.flush()
        source = lane.store_artifact(b"source bytes")
        request = SimpleNamespace(
            root_run_id=other_root.id,
            source=ArtifactRef(
                id=source.id,
                sha256=source.sha256,
                size_bytes=source.size_bytes,
                media_type=source.media_type,
            ),
            inputs=(),
        )
        lane.db.commit()

        with pytest.raises(ToolPublicationError) as refused:
            prepare_execution(
                lane.db, claim=lane.claim, request=request, store=lane.store
            )

        assert refused.value.code == "execution_interrupted"
    finally:
        lane.db.close()


@pytest.mark.parametrize("graph_version", [1, 2, 3, 4, 5])
def test_prepare_execution_keeps_matching_legacy_claim_root(tmp_path, graph_version):
    lane = Lane(tmp_path)
    try:
        lane.run.graph_version = graph_version
        source = lane.store_artifact(b"legacy source")
        request = lane.request(source, [], [])

        prepared = prepare_execution(
            lane.db, claim=lane.claim, request=request, store=lane.store
        )

        assert prepared.source == b"legacy source"
        assert prepared.inputs == {}
    finally:
        lane.db.close()


@pytest.mark.parametrize(
    ("field", "changed"),
    [("status", "cancelled"), ("graph_version", 6)],
)
def test_prepare_execution_rechecks_run_after_artifact_io(
    tmp_path, monkeypatch, field, changed
):
    from contextlib import contextmanager

    lane = Lane(tmp_path)
    try:
        source = lane.store_artifact(b"source bytes")
        request = lane.request(source, [], [])
        original_open = lane.store.open_verified

        @contextmanager
        def change_run_after_read(row):
            with original_open(row) as stream:
                yield stream
            setattr(lane.run, field, changed)
            lane.db.commit()

        monkeypatch.setattr(lane.store, "open_verified", change_run_after_read)

        with pytest.raises(ToolPublicationError) as refused:
            prepare_execution(
                lane.db, claim=lane.claim, request=request, store=lane.store
            )

        assert refused.value.code == "execution_interrupted"
    finally:
        lane.db.close()


def test_prepare_execution_rechecks_identity_after_locked_claim_refresh(
    tmp_path, monkeypatch
):
    from src.openship.execution import admission as execution_admission

    lane = Lane(tmp_path)
    try:
        monkeypatch.setattr(settings, "planning_v2_enabled", True)
        source = lane.store_artifact(b"source bytes")
        request = lane.request(source, [], [])
        require_live_claim = execution_admission.require_live_claim
        changed_at_lock = False

        def change_run_before_lock(db, claim, *, lock=True):
            nonlocal changed_at_lock
            if lock and not changed_at_lock:
                changed_at_lock = True
                lane.run.graph_version = 6
                db.commit()
            return require_live_claim(db, claim, lock=lock)

        monkeypatch.setattr(
            execution_admission, "require_live_claim", change_run_before_lock
        )

        with pytest.raises(ToolPublicationError) as refused:
            prepare_execution(
                lane.db, claim=lane.claim, request=request, store=lane.store
            )

        assert refused.value.code == "execution_interrupted"
        assert changed_at_lock
    finally:
        lane.db.close()


def test_prepare_execution_locks_claim_before_database_clock_recheck(
    tmp_path, monkeypatch
):
    from src.openship.execution import admission as execution_admission

    lane = Lane(tmp_path)
    try:
        source = lane.store_artifact(b"source bytes")
        request = lane.request(source, [], [])
        events = []
        require_live_claim = execution_admission.require_live_claim
        require_live_claim_at_db_clock = (
            execution_admission.require_live_claim_at_db_clock
        )

        def record_claim(db, claim, *, lock=True):
            events.append(("claim", lock))
            return require_live_claim(db, claim, lock=lock)

        def record_clock(db, claim):
            events.append(("clock", None))
            return require_live_claim_at_db_clock(db, claim)

        monkeypatch.setattr(execution_admission, "require_live_claim", record_claim)
        monkeypatch.setattr(
            execution_admission,
            "require_live_claim_at_db_clock",
            record_clock,
        )
        prepared = prepare_execution(
            lane.db, claim=lane.claim, request=request, store=lane.store
        )

        assert prepared.source == b"source bytes"
        assert events == [("claim", False), ("claim", True), ("clock", None)]
    finally:
        lane.db.close()


def test_planning_v2_gate_blocks_input_binding_when_disabled(tmp_path, monkeypatch):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        monkeypatch.setattr(settings, "planning_v2_enabled", False)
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
                step_id="analyze",
                artifact=ref,
                purpose="data",
            )

        assert refused.value.detail["error"]["code"] == "planning_v2_disabled"
    finally:
        lane.db.close()


@pytest.mark.parametrize("change", ["pruned", "missing", "changed"])
def test_missing_or_changed_bytes_blocks_only_current_work(
    tmp_path, monkeypatch, change
):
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
        elif change == "missing":
            (lane.store.root / artifact.relative_storage_key).unlink()
        else:
            path = lane.store.root / artifact.relative_storage_key
            path.write_bytes(b"altered evidence")
        lane.db.commit()

        if change == "pruned":
            with pytest.raises(HTTPException) as refused:
                resolve_chat_inputs(
                    lane.db,
                    claim=lane.claim,
                    requested_ids=(artifact.id,),
                    selected=(),
                    step_id="analyze",
                )
            assert refused.value.detail["error"]["code"] == (
                "task_input_authority_unavailable"
            )
        else:
            source = lane.store_artifact(b"valid source")
            request = SimpleNamespace(
                root_run_id=lane.run.id,
                source=ArtifactRef(
                    id=source.id,
                    sha256=source.sha256,
                    size_bytes=source.size_bytes,
                    media_type=source.media_type,
                ),
                inputs=(SimpleNamespace(alias="evidence", artifact=ref),),
            )
            with pytest.raises(ToolPublicationError) as refused:
                prepare_execution(
                    lane.db, claim=lane.claim, request=request, store=lane.store
                )
            assert refused.value.code == "task_input_authority_unavailable"
        assert lane.db.get(TaskRecord, task.id).status == "planned"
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
            id=first.id,
            sha256=first.sha256,
            size_bytes=first.size_bytes,
            media_type=first.media_type,
        )
        second_ref = ArtifactRef(
            id=second.id,
            sha256=second.sha256,
            size_bytes=second.size_bytes,
            media_type=second.media_type,
        )

        first_binding = bind_task_input(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=1,
            step_id="analyze",
            artifact=first_ref,
            purpose="data",
        )
        lane.db.commit()
        second_binding = bind_task_input(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=1,
            step_id="analyze",
            artifact=second_ref,
            purpose="data",
        )
        assert first_binding.artifact_id != second_binding.artifact_id
        assert first_binding.artifact_sha256 != second_binding.artifact_sha256
        with pytest.raises(HTTPException) as refused:
            resolve_chat_inputs(
                lane.db,
                claim=lane.claim,
                requested_ids=(first.id, second.id),
                selected=(),
                step_id="analyze",
            )
        assert refused.value.detail["error"]["code"] == (
            "task_input_authority_unavailable"
        )

        other_conversation = Conversation(
            user_id=lane.user.id, project_id=lane.project.id, title="other"
        )
        lane.db.add(other_conversation)
        lane.db.commit()
        foreign = lane.store_artifact(b"foreign", conversation_id=other_conversation.id)
        foreign_ref = ArtifactRef(
            id=foreign.id,
            sha256=foreign.sha256,
            size_bytes=foreign.size_bytes,
            media_type=foreign.media_type,
        )
        with pytest.raises(HTTPException) as refused:
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                artifact=foreign_ref,
                purpose="data",
            )
        assert refused.value.detail["error"]["code"] == "task_input_scope_mismatch"
    finally:
        lane.db.close()


def test_rebind_is_idempotent_and_plan_revision_preserves_step_identity(
    tmp_path, monkeypatch
):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        artifact = lane.store_artifact(b"same exact input")
        artifact.originating_run_id = _prior_run(lane).id
        lane.db.commit()
        ref = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        first = bind_task_input(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=1,
            step_id="analyze",
            artifact=ref,
            purpose="data",
        )
        lane.db.commit()
        again = bind_task_input(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=1,
            step_id="analyze",
            artifact=ref,
            purpose="data",
        )
        lane.db.commit()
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
        with pytest.raises(HTTPException) as stale_plan:
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                artifact=ref,
                purpose="data",
            )
        assert stale_plan.value.detail["error"]["code"] == "task_input_step_unapproved"
        revised = bind_task_input(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=2,
            step_id="analyze",
            artifact=ref,
            purpose="data",
        )

        assert first.id == again.id
        assert revised.id != first.id
        assert revised.step_id == first.step_id
    finally:
        lane.db.close()


def test_changed_session_epoch_refuses_input_binding_replay(tmp_path, monkeypatch):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        artifact = lane.store_artifact(b"epoch-pinned input")
        ref = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        original = bind_task_input(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=1,
            step_id="analyze",
            artifact=ref,
            purpose="data",
        )
        lane.db.commit()
        session = (
            lane.db.query(ConversationSession)
            .filter_by(conversation_id=lane.conversation.id)
            .one()
        )
        session.epoch += 1
        lane.db.commit()

        with pytest.raises(HTTPException) as refused:
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                artifact=ref,
                purpose="data",
            )
        assert refused.value.detail["error"]["code"] == "task_input_authority_changed"
        assert original.session_epoch == 1
    finally:
        lane.db.close()


def test_binding_pins_are_derived_not_caller_supplied(tmp_path, monkeypatch):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        artifact = lane.store_artifact(b"derived identity")
        ref = ArtifactRef(
            id=artifact.id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=artifact.media_type,
        )
        with pytest.raises(TypeError):
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                artifact=ref,
                purpose="data",
                plan_id=uuid.uuid4(),
                plan_digest="caller-controlled",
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
        assert binding.plan_id != uuid.UUID(int=0)
        assert binding.plan_digest == task.digest
    finally:
        lane.db.close()


def test_persisted_authority_pins_cannot_be_mutated(tmp_path, monkeypatch):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        artifact = lane.store_artifact(b"conflicting pin")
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
        lane.db.commit()
        binding = lane.db.get(TaskInputBinding, binding.id)
        with pytest.raises(
            IntegrityError, match="task input authority pins are immutable"
        ):
            binding.plan_digest = "f" * 64
            lane.db.flush()
        lane.db.rollback()
        replay = bind_task_input(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=1,
            step_id="analyze",
            artifact=ref,
            purpose="data",
        )
        assert replay.id == binding.id
    finally:
        lane.db.close()


@pytest.mark.parametrize(
    ("field", "changed"),
    [
        ("task_id", uuid.uuid4()),
        ("plan_revision", 2),
        ("plan_id", uuid.uuid4()),
        ("plan_digest", "f" * 64),
        ("session_id", uuid.uuid4()),
        ("session_epoch", 2),
        ("step_id", "other"),
        ("artifact_id", uuid.uuid4()),
        ("artifact_sha256", "e" * 64),
        ("artifact_size_bytes", 999),
        ("artifact_media_type", "application/json"),
        ("producer_run_id", uuid.uuid4()),
        ("purpose", "other"),
    ],
)
def test_complete_binding_identity_cannot_be_mutated(
    tmp_path, monkeypatch, field, changed
):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        artifact = lane.store_artifact(b"immutable identity")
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
        lane.db.commit()
        binding = lane.db.get(TaskInputBinding, binding.id)
        with pytest.raises(
            IntegrityError, match="task input authority pins are immutable"
        ):
            setattr(binding, field, changed)
            lane.db.flush()
        lane.db.rollback()
    finally:
        lane.db.close()


def test_incomplete_legacy_binding_is_not_execution_authority(tmp_path, monkeypatch):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        artifact = lane.store_artifact(b"incomplete legacy")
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
        lane.db.commit()
        task_id = task.id
        binding_id = binding.id
        identity = {
            "id": binding.id,
            "task_id": binding.task_id,
            "plan_revision": binding.plan_revision,
            "plan_id": binding.plan_id,
            "plan_digest": binding.plan_digest,
            "session_id": binding.session_id,
            "session_epoch": binding.session_epoch,
            "step_id": binding.step_id,
            "artifact_id": binding.artifact_id,
            "producer_run_id": binding.producer_run_id,
            "purpose": binding.purpose,
            "artifact_sha256": binding.artifact_sha256,
        }
        lane.db.execute(
            delete(TaskInputBinding).where(TaskInputBinding.id == binding_id)
        )
        lane.db.execute(
            insert(TaskInputBinding).values(
                **identity,
                artifact_size_bytes=None,
                artifact_media_type=ref.media_type,
            ),
        )
        lane.db.commit()
        lane.db.expunge_all()
        incomplete = lane.db.get(TaskInputBinding, binding_id)
        assert incomplete.artifact is None
        with pytest.raises(HTTPException) as refused:
            bind_task_input(
                lane.db,
                claim=lane.claim,
                task_id=task_id,
                plan_revision=1,
                step_id="analyze",
                artifact=ref,
                purpose="data",
            )
        assert refused.value.detail["error"]["code"] == "task_input_reference_changed"
        assert (
            refused.value.detail["error"]["message"]
            == "Bound artifact reference changed"
        )
    finally:
        lane.db.close()


def test_binding_allows_identity_noop_and_created_at_update(tmp_path, monkeypatch):
    lane = Lane(tmp_path)
    try:
        task = _v6_task(lane, monkeypatch)
        artifact = lane.store_artifact(b"no-op identity")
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
        lane.db.commit()
        result = lane.db.execute(
            update(TaskInputBinding)
            .where(TaskInputBinding.id == binding.id)
            .values(
                producer_run_id=TaskInputBinding.producer_run_id,
                created_at=func.current_timestamp(),
            )
        )
        assert result.rowcount == 1
        lane.db.commit()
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
                step_id="analyze",
                artifact=ref,
                purpose="source",
            )

        assert refused.value.detail["error"]["code"] == "task_source_approval_required"
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task.id).count() == 0
        assert lane.db.get(Run, producer_run_id) is None
    finally:
        lane.db.close()


def _v6_step_declaring_inputs(
    lane: Lane,
    monkeypatch,
    payloads: tuple[bytes, ...],
    *,
    step_output: tuple[str, str] | None = None,
) -> tuple[TaskRecord, tuple[ArtifactRef, ...]]:
    """A v6 task whose canonical step declares one artifact input per payload.

    Unlike the :func:`_v6_task` fixture this writes the one canonical v2 plan
    the maintained reader accepts, so the row's ``digest`` is the SHA-256 of
    exactly its own bytes and every declared ``kind == "artifact"`` binding
    names a stored artifact with its exact digest - the shape the backend
    derives server-side from a step's ``input_names``, never a model- or
    caller-supplied identity. An empty ``payloads`` writes a step that
    declares no artifact input at all, which is what a plan whose model named
    no inputs looks like. ``step_output`` adds an earlier producer step plus a
    ``kind == "step_output"`` binding, which resolves only through that
    producer and must never demand a pin. Returns the task and the stored
    artifact refs in payload order.
    """
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "artifact_root", lane.store.root)
    monkeypatch.setattr(settings, "artifact_storage_id", lane.store.storage_id)
    lane.run.graph_version = 6
    lane.run.kind = "chat"
    session = ConversationSession(
        conversation_id=lane.conversation.id,
        project_id=lane.project.id,
        epoch=1,
        graph_version=6,
        state_version=STATE_VERSION,
        owner_run_id=lane.run.id,
        owner_fence=lane.claim.fence,
        status="active",
    )
    lane.db.add(session)
    lane.db.flush()
    lane.run.session_id = session.id
    task = TaskRecord(
        run_id=lane.run.id,
        project_id=lane.project.id,
        conversation_id=lane.conversation.id,
        initiator_id=lane.user.id,
        graph_version=6,
        current_revision=1,
        status="planned",
    )
    lane.db.add(task)
    lane.db.commit()
    refs = []
    for payload in payloads:
        artifact = lane.store_artifact(payload)
        artifact.originating_run_id = lane.run.id
        lane.db.commit()
        refs.append(
            ArtifactRef(
                id=artifact.id,
                sha256=artifact.sha256,
                size_bytes=artifact.size_bytes,
                media_type=artifact.media_type,
            )
        )
    bindings = tuple(
        PlannedInput(
            binding_id=uuid.uuid5(uuid.NAMESPACE_OID, f"declared:{ref.id}"),
            kind="artifact",
            ref=ref.id,
            expected_sha256=ref.sha256,
        )
        for ref in refs
    )
    if step_output is None:
        plan_steps = (
            TaskStepV2(
                id="analyze",
                title="Analyze the declared inputs.",
                input_bindings=bindings,
            ),
        )
    else:
        producer_id, alias = step_output
        bindings = bindings + (
            PlannedInput(
                binding_id=uuid.uuid5(uuid.NAMESPACE_OID, f"produced:{alias}"),
                kind="step_output",
                selector=StepOutputRef(step_id=producer_id, alias=alias),
            ),
        )
        plan_steps = (
            TaskStepV2(
                id=producer_id,
                title="Produce the aliased output.",
                output_aliases=(alias,),
            ),
            TaskStepV2(
                id="analyze",
                title="Analyze the declared inputs.",
                dependencies=(producer_id,),
                input_bindings=bindings,
            ),
        )
    plan = TaskPlanV2(
        revision=1,
        goal="Analyze exactly the declared task inputs.",
        summary="One analyze step consumes the declared task inputs.",
        steps=plan_steps,
    )
    plan_json = plan.model_dump_json()
    digest = hashlib.sha256(plan_json.encode("utf-8")).hexdigest()
    lane.db.add(
        TaskPlanRecord(
            task_id=task.id,
            run_id=lane.run.id,
            revision=1,
            digest=digest,
            status="validated",
            plan_json=plan_json,
        )
    )
    task.digest = digest
    lane.db.commit()
    return task, tuple(refs)


def _store_bound_artifact(lane: Lane, task: TaskRecord, payload: bytes) -> ArtifactRef:
    """Store an artifact and bind it to the fixture step, as a call's selection does."""
    artifact = lane.store_artifact(payload)
    artifact.originating_run_id = lane.run.id
    lane.db.commit()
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
    return ref


def _bind_artifact_to_analyze(lane: Lane, task: TaskRecord, ref: ArtifactRef) -> None:
    """Bind one artifact ref to the fixture step, as a call-driven selection does."""
    bind_task_input(
        lane.db,
        claim=lane.claim,
        task_id=task.id,
        plan_revision=1,
        step_id="analyze",
        artifact=ref,
        purpose="data",
    )


def _pins_for_analyze(lane: Lane, task: TaskRecord, refs: tuple[ArtifactRef, ...]):
    """Derive the pins the maintained resolver authorizes for ``refs``, as production does."""
    lane.db.commit()
    return resolve_operation_input_pins(
        lane.db,
        claim=lane.claim,
        task_id=task.id,
        step_id="analyze",
        artifacts=refs,
    )


def test_admitted_pin_for_an_undeclared_artifact_refuses(tmp_path, monkeypatch):
    """A step that named its inputs admits no extra input, even a bound one."""
    lane = Lane(tmp_path)
    try:
        task, (declared_ref,) = _v6_step_declaring_inputs(
            lane, monkeypatch, (b"declared input",)
        )
        _bind_artifact_to_analyze(lane, task, declared_ref)
        undeclared_ref = _store_bound_artifact(lane, task, b"named by the call only")

        pins = _pins_for_analyze(lane, task, (declared_ref, undeclared_ref))
        assert len(pins) == 2, "both durable rows authorize their own pins"
        with pytest.raises(HTTPException) as refused:
            _require_declared_step_inputs(
                lane.db,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                pins=pins,
            )
        assert refused.value.status_code == 409
        assert (
            refused.value.detail["error"]["code"] == "task_input_authority_changed"
        )
        assert (
            refused.value.detail["error"]["message"]
            == "The admitted input is not an artifact the step declared"
        )
        assert (
            lane.db.query(TaskInputBinding)
            .filter_by(task_id=task.id, step_id="analyze")
            .count()
            == 2
        ), "the refusal is a door, not a retraction of the durable rows"
    finally:
        lane.db.close()


def test_declared_step_input_without_a_pin_still_refuses(tmp_path, monkeypatch):
    """A call cannot run on a subset of the inputs its step was planned over."""
    lane = Lane(tmp_path)
    try:
        task, refs = _v6_step_declaring_inputs(
            lane, monkeypatch, (b"first input", b"second input")
        )
        for ref in refs:
            _bind_artifact_to_analyze(lane, task, ref)

        pins = _pins_for_analyze(lane, task, refs[:1])
        assert len(pins) == 1, "only the pinned artifact carries authority"
        with pytest.raises(HTTPException) as refused:
            _require_declared_step_inputs(
                lane.db,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                pins=pins,
            )
        assert refused.value.status_code == 409
        assert refused.value.detail["error"]["code"] == "task_input_binding_missing"
        assert (
            refused.value.detail["error"]["message"]
            == "A declared task step input carries no admitted pin"
        )
    finally:
        lane.db.close()


def test_exact_declared_pin_set_admits_the_step_inputs(tmp_path, monkeypatch):
    """Every declared artifact carries exactly one pin: the step is admitted."""
    lane = Lane(tmp_path)
    try:
        task, refs = _v6_step_declaring_inputs(
            lane, monkeypatch, (b"first input", b"second input")
        )
        for ref in refs:
            _bind_artifact_to_analyze(lane, task, ref)

        pins = _pins_for_analyze(lane, task, refs)
        assert len(pins) == len(refs)
        assert (
            _require_declared_step_inputs(
                lane.db,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                pins=pins,
            )
            is None
        )
    finally:
        lane.db.close()


def test_declared_step_output_binding_still_demands_no_pin(tmp_path, monkeypatch):
    """A producer alias resolves at execution, so it must not need a pin."""
    lane = Lane(tmp_path)
    try:
        task, (artifact_ref,) = _v6_step_declaring_inputs(
            lane,
            monkeypatch,
            (b"declared input",),
            step_output=("prepare", "report"),
        )
        _bind_artifact_to_analyze(lane, task, artifact_ref)

        pins = _pins_for_analyze(lane, task, (artifact_ref,))
        assert len(pins) == 1, "only the declared artifact carries authority"
        assert (
            _require_declared_step_inputs(
                lane.db,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                pins=pins,
            )
            is None
        )
    finally:
        lane.db.close()


def test_step_naming_no_inputs_admits_its_call_side_binding(tmp_path, monkeypatch):
    """The deliberate gap: a step that named no inputs keeps call-side authority.

    The backend derives a step's artifact bindings from the model's optional
    ``input_names``, so the plans that name none declare an empty set. Their
    calls select a ready conversation artifact - typically an earlier step's
    published output - and that row was written under the live claim for this
    very step, so it is authorized data. Refusing it would break every such
    journey; this test pins the gap so nobody tightens the door back to an
    empty-declared-equals-no-pins rule by accident.
    """
    lane = Lane(tmp_path)
    try:
        task, _ = _v6_step_declaring_inputs(lane, monkeypatch, ())
        bound_ref = _store_bound_artifact(lane, task, b"selected by the call only")

        pins = _pins_for_analyze(lane, task, (bound_ref,))
        assert len(pins) == 1, "the call-side row authorizes its pin"
        assert (
            _require_declared_step_inputs(
                lane.db,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                pins=pins,
            )
            is None
        )
    finally:
        lane.db.close()


def test_custom_descriptor_read_origin_and_input_extraction(tmp_path, monkeypatch):
    """Descriptor traits drive input extraction and read-origin enforcement with zero tool-ID hardcoding."""
    import json

    from pydantic import BaseModel, ConfigDict

    from src.openship.capabilities.contracts import (
        CapabilityIOTraits,
        CapabilityManifestV2,
        ProfileRequirement,
        canonical_digest,
    )
    from src.openship.capabilities.definitions import (
        ToolDefinitionEntry,
        implementation_digest_for,
        register_tool_definition,
        unregister_tool_definition,
    )
    from src.openship.execution.models import ToolOperation
    from src.openship.providers.errors import ProviderError
    from src.openship.runs.nodes.execution import (
        _bind_workspace_inputs_for_step,
        _selected_task_input_ids,
    )
    from src.openship.runs.tasks.inputs import bind_workspace_reads_for_step
    from src.openship.runs.tasks.models import TaskStepAttempt

    class CustomReaderArgs(BaseModel):
        model_config = ConfigDict(extra="forbid", frozen=True)
        target_doc: uuid.UUID

    class CustomReaderResult(BaseModel):
        model_config = ConfigDict(extra="forbid", frozen=True)
        artifact_id: uuid.UUID
        sha256: str
        size_bytes: int
        media_type: str

    class CustomConsumerNoReadArgs(BaseModel):
        model_config = ConfigDict(extra="forbid", frozen=True)
        doc_ref: uuid.UUID

    class CustomConsumerNeedsReadArgs(BaseModel):
        model_config = ConfigDict(extra="forbid", frozen=True)
        source_doc: uuid.UUID

    class CustomConsumerResult(BaseModel):
        model_config = ConfigDict(extra="forbid", frozen=True)
        ok: bool

    impl_files = ("tests/test_task_input_bindings.py",)
    impl_digest = implementation_digest_for(impl_files)

    def _make_manifest(cap_id: str, arg_model, res_model, desc: str) -> CapabilityManifestV2:
        fields = {
            "schema_version": 2,
            "id": cap_id,
            "version": "1.0.0",
            "implementation_digest": impl_digest,
            "description": desc,
            "input_schema": arg_model.model_json_schema(),
            "output_schema": res_model.model_json_schema(),
            "effect": "read_only_local",
            "enablement_requirements": ("operator_enabled",),
            "limits": {"timeout_seconds": 5},
            "outputs": (),
            "connector_kinds": (),
            "operations": (),
            "target_kinds": (),
            "execution_kind": "maintained",
        }
        return CapabilityManifestV2(**fields, manifest_digest=canonical_digest(fields))

    reader_entry = ToolDefinitionEntry(
        manifest=_make_manifest(
            "custom_local_reader",
            CustomReaderArgs,
            CustomReaderResult,
            "Read a local artifact via a custom descriptor.",
        ),
        description="Read a local artifact via a custom descriptor.",
        argument_model=CustomReaderArgs,
        result_model=CustomReaderResult,
        handler=lambda args, _ctx, _ctl: args,
        input_artifact_ids=lambda args: (args.target_doc,),
        implementation_files=impl_files,
        risk_tier="read_only_local",
        profile_requirement=ProfileRequirement(required=False),
        io_traits=CapabilityIOTraits(
            produces_artifact=True,
            media_types=("text/plain",),
            max_output_aliases=1,
            requires_prior_read=False,
        ),
    )
    no_read_consumer = ToolDefinitionEntry(
        manifest=_make_manifest(
            "custom_consumer_no_read",
            CustomConsumerNoReadArgs,
            CustomConsumerResult,
            "Consume an artifact reference without requiring a prior read.",
        ),
        description="Consume an artifact reference without requiring a prior read.",
        argument_model=CustomConsumerNoReadArgs,
        result_model=CustomConsumerResult,
        handler=lambda args, _ctx, _ctl: {"ok": True},
        input_artifact_ids=lambda args: (args.doc_ref,),
        implementation_files=impl_files,
        risk_tier="read_only_local",
        profile_requirement=ProfileRequirement(required=False),
        io_traits=CapabilityIOTraits(produces_artifact=False, requires_prior_read=False),
    )
    needs_read_consumer = ToolDefinitionEntry(
        manifest=_make_manifest(
            "custom_consumer_needs_read",
            CustomConsumerNeedsReadArgs,
            CustomConsumerResult,
            "Consume an artifact that requires a prior read origin.",
        ),
        description="Consume an artifact that requires a prior read origin.",
        argument_model=CustomConsumerNeedsReadArgs,
        result_model=CustomConsumerResult,
        handler=lambda args, _ctx, _ctl: {"ok": True},
        input_artifact_ids=lambda args: (args.source_doc,),
        implementation_files=impl_files,
        risk_tier="read_only_local",
        profile_requirement=ProfileRequirement(required=False),
        io_traits=CapabilityIOTraits(produces_artifact=False, requires_prior_read=True),
    )

    for entry in (reader_entry, no_read_consumer, needs_read_consumer):
        register_tool_definition(entry)
    lane = Lane(tmp_path)
    try:
        task, _ = _v6_step_declaring_inputs(lane, monkeypatch, ())
        payload = b"custom reader bytes"
        artifact = lane.store_artifact(payload)
        artifact.originating_run_id = lane.run.id
        lane.db.commit()

        # 1. Input extraction uses entry.input_artifact_ids over custom arg keys.
        assert _selected_task_input_ids(
            {"doc_ref": str(artifact.id)}, entry=no_read_consumer
        ) == (artifact.id,)
        assert _selected_task_input_ids(
            {"source_doc": str(artifact.id)}, entry=needs_read_consumer
        ) == (artifact.id,)

        # 2. requires_prior_read=False skips read-origin enforcement.
        assert (
            _bind_workspace_inputs_for_step(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                capability_id="custom_consumer_no_read",
                selected_artifact_ids=(artifact.id,),
                requires_prior_read=False,
            )
            == ()
        )

        # 3. requires_prior_read=True enforces prior read-origin before any read commits.
        with pytest.raises(ProviderError) as refused:
            _bind_workspace_inputs_for_step(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                capability_id="custom_consumer_needs_read",
                selected_artifact_ids=(artifact.id,),
                requires_prior_read=True,
            )
        assert refused.value.code == "task_input_workspace_read_required"

        # 4. A committed custom read-origin capability satisfies inputs.py without "workspace_read_file".
        result_json = json.dumps(
            {
                "artifact_id": str(artifact.id),
                "sha256": artifact.sha256,
                "size_bytes": artifact.size_bytes,
                "media_type": artifact.media_type,
            }
        )
        op = ToolOperation(
            run_id=lane.run.id,
            project_id=lane.project.id,
            conversation_id=lane.conversation.id,
            principal_id=lane.user.id,
            logical_call_id="custom-read-call-0",
            capability_id="custom_local_reader",
            capability_version="1.0.0",
            manifest_digest=reader_entry.manifest.manifest_digest,
            arguments_json=json.dumps({"target_doc": str(artifact.id)}),
            arguments_digest="a" * 64,
            request_digest="b" * 64,
            configuration_revision="test",
            execution_bundle_digest="c" * 64,
            status="succeeded",
            result_json=result_json,
            result_digest=hashlib.sha256(result_json.encode("utf-8")).hexdigest(),
            output_artifact_ids="[]",
        )
        lane.db.add(op)
        lane.db.flush()
        lane.db.add(
            TaskStepAttempt(
                task_id=task.id,
                run_id=lane.run.id,
                plan_revision=1,
                step_id="analyze",
                ordinal=1,
                graph_version=6,
                status="succeeded",
                operation_id=op.id,
            )
        )
        lane.db.commit()

        bound_directly = bind_workspace_reads_for_step(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            plan_revision=1,
            step_id="analyze",
            selected_artifact_ids=(artifact.id,),
        )
        assert len(bound_directly) == 1
        assert bound_directly[0].artifact_id == artifact.id
    finally:
        lane.db.close()
        for cap_id in (
            "custom_local_reader",
            "custom_consumer_no_read",
            "custom_consumer_needs_read",
        ):
            unregister_tool_definition(cap_id)
