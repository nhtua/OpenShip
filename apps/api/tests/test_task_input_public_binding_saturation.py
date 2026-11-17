from __future__ import annotations

import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import QueuePool

from src.openship.artifacts.models import Artifact
from src.openship.config import settings
from src.openship.execution.models import ToolOperation
from src.openship.runs.tasks.inputs import (
    _independent_session,
    bind_workspace_reads_for_step,
)
from src.openship.runs.tasks.models import (
    TaskInputBinding,
    TaskRecord,
    TaskStepAttempt,
)
from tests.sandboxes.test_tool import Lane
from tests.test_task_input_bindings import _v6_task
from tests.test_task_input_committed_read_pool import _persist_workspace_read


@pytest.mark.parametrize(
    ("pool_size", "expected_code"),
    [(1, None), (2, "task_input_workspace_read_required")],
)
def test_public_step_binding_classifies_real_queuepool_capacity(
    tmp_path, monkeypatch, pool_size, expected_code
):
    engine = create_engine(
        f"sqlite:///{tmp_path / f'public-binding-pool-{pool_size}.db'}",
        poolclass=QueuePool,
        pool_size=pool_size,
        max_overflow=0,
        pool_timeout=0.1,
    )
    event.listen(
        engine,
        "connect",
        lambda connection, _record: connection.execute("PRAGMA foreign_keys=ON"),
    )
    from src.openship.auth.models import Base as AppBase

    AppBase.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    lane = Lane(tmp_path, session_factory=factory)
    pool_checkouts = []
    event.listen(
        engine, "checkout", lambda connection, *_: pool_checkouts.append(connection)
    )
    try:
        task = _v6_task(lane, monkeypatch)
        task_id = task.id
        call_bindings_before = task.call_bindings_json
        monkeypatch.setattr(settings, "artifact_root", lane.store.root)
        monkeypatch.setattr(settings, "artifact_storage_id", lane.store.storage_id)
        artifact = lane.store_artifact(b"public pool classification")
        artifact_id = artifact.id
        artifact.originating_run_id = lane.run.id
        lane.db.commit()
        operation_id = uuid.uuid4()
        _persist_workspace_read(lane, artifact, operation_id)
        artifact.originating_operation_id = operation_id
        lane.db.commit()
        operation_before = lane.db.query(ToolOperation).filter_by(id=operation_id).one()
        operation_snapshot = (
            operation_before.status,
            operation_before.result_json,
            operation_before.result_digest,
            operation_before.output_artifact_ids,
        )
        artifact_snapshot = (
            artifact.status,
            artifact.sha256,
            artifact.size_bytes,
            artifact.media_type,
            artifact.originating_run_id,
            artifact.originating_operation_id,
        )

        held = lane.db.connection()
        assert type(engine.pool) is QueuePool
        assert engine.pool.size() == pool_size
        assert engine.pool._max_overflow == 0
        assert engine.pool.checkedout() == 1
        held_driver = held.connection.driver_connection
        checkouts_before_public_call = len(pool_checkouts)

        if pool_size == 1:
            with (
                pytest.raises(HTTPException) as source_refusal,
                _independent_session(lane.db),
            ):
                pytest.fail("the saturated pool unexpectedly supplied a connection")
            expected_detail = source_refusal.value.detail
            assert expected_detail["error"]["code"] == (
                "task_input_committed_read_unavailable"
            )

        with pytest.raises(HTTPException) as refusal:
            bind_workspace_reads_for_step(
                lane.db,
                claim=lane.claim,
                task_id=task.id,
                plan_revision=1,
                step_id="analyze",
                selected_artifact_ids=(artifact_id,),
            )
        if pool_size == 1:
            assert refusal.value.detail == expected_detail
            assert refusal.value.detail["error"]["code"] == (
                "task_input_committed_read_unavailable"
            )
        else:
            assert refusal.value.detail["error"]["code"] == expected_code
            assert refusal.value.detail["error"]["code"].startswith(
                "task_input_workspace_read_"
            )
            assert refusal.value.detail["error"]["code"] != (
                "task_input_committed_read_unavailable"
            )
        assert task.call_bindings_json == call_bindings_before

        assert pool_checkouts
        if pool_size == 2:
            assert len(pool_checkouts) > checkouts_before_public_call
        assert lane.db.is_active
        assert lane.db.connection().connection.driver_connection is held_driver
        assert lane.db.query(TaskInputBinding).filter_by(task_id=task_id).count() == 0
        assert lane.db.query(TaskStepAttempt).filter_by(task_id=task_id).count() == 0
        operation_after = lane.db.query(ToolOperation).filter_by(id=operation_id).one()
        assert (
            operation_after.status,
            operation_after.result_json,
            operation_after.result_digest,
            operation_after.output_artifact_ids,
        ) == operation_snapshot
        artifact_after = lane.db.query(Artifact).filter_by(id=artifact_id).one()
        assert (
            artifact_after.status,
            artifact_after.sha256,
            artifact_after.size_bytes,
            artifact_after.media_type,
            artifact_after.originating_run_id,
            artifact_after.originating_operation_id,
        ) == artifact_snapshot
        lane.db.rollback()
        lane.db.close()
        with factory() as fresh:
            persisted_task = fresh.query(TaskRecord).filter_by(id=task_id).one()
            assert persisted_task.call_bindings_json == call_bindings_before
            assert fresh.query(TaskInputBinding).filter_by(task_id=task_id).count() == 0
            assert fresh.query(TaskStepAttempt).filter_by(task_id=task_id).count() == 0
            persisted_operation = (
                fresh.query(ToolOperation).filter_by(id=operation_id).one()
            )
            assert (
                persisted_operation.status,
                persisted_operation.result_json,
                persisted_operation.result_digest,
                persisted_operation.output_artifact_ids,
            ) == operation_snapshot
            persisted_artifact = fresh.query(Artifact).filter_by(id=artifact_id).one()
            assert (
                persisted_artifact.status,
                persisted_artifact.sha256,
                persisted_artifact.size_bytes,
                persisted_artifact.media_type,
                persisted_artifact.originating_run_id,
                persisted_artifact.originating_operation_id,
            ) == artifact_snapshot
        assert engine.pool.checkedout() == 0
    finally:
        lane.db.close()
        engine.dispose()
