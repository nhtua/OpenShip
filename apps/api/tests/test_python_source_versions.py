from uuid import uuid4

import pytest
from sqlalchemy import UniqueConstraint


def test_source_version_model_has_idempotent_lineage_and_full_artifact_reference():
    from src.openship.sandboxes.source_versions import SourceVersion

    constraints = {
        constraint.name: tuple(column.name for column in constraint.columns)
        for constraint in SourceVersion.__table__.constraints
        if isinstance(constraint, UniqueConstraint)
    }
    assert constraints["uq_python_source_versions_task_step_version"] == (
        "task_id",
        "step_id",
        "version",
    )
    assert constraints["uq_python_source_versions_operation"] == ("originating_operation_id",)
    for column in (
        "series_id",
        "task_id",
        "step_id",
        "version",
        "artifact_id",
        "artifact_sha256",
        "artifact_size_bytes",
        "artifact_media_type",
        "parent_source_id",
        "originating_operation_id",
        "reason_digest",
    ):
        assert column in SourceVersion.__table__.c


def test_source_version_reference_is_frozen_and_contains_complete_artifact_ref():
    from src.openship.artifacts.contracts import ArtifactRef
    from src.openship.sandboxes.source_versions import SourceVersionRef

    reference = SourceVersionRef(
        series_id=uuid4(),
        version=2,
        artifact=ArtifactRef(
            id=uuid4(),
            sha256="a" * 64,
            size_bytes=17,
            media_type="text/plain",
        ),
        parent_source_id=uuid4(),
        originating_operation_id=uuid4(),
        reason_digest="b" * 64,
        source_id=uuid4(),
    )
    assert reference.version == 2
    assert reference.source_id is not None
    assert reference.artifact.size_bytes == 17
    assert reference.artifact.media_type == "text/plain"


def test_capture_source_version_reuses_operation_idempotently(tmp_path):
    import hashlib
    import json

    from src.openship.artifacts.models import Artifact
    from src.openship.capabilities.contracts import canonical_digest
    from src.openship.execution.models import ToolOperation
    from src.openship.runs.tasks.contracts import TaskPlan
    from src.openship.runs.tasks.models import TaskPlanRecord, TaskRecord
    from src.openship.sandboxes.python_tool import PythonArguments
    from src.openship.sandboxes.source_versions import (
        SourceSeries,
        capture_source_version,
    )
    from tests.tools.test_download_gateway import DownloadLane

    lane = DownloadLane(tmp_path)
    try:
        task = TaskRecord(
            run_id=lane.run.id,
            project_id=lane.project.id,
            conversation_id=lane.conversation.id,
            initiator_id=lane.user.id,
            mode="auto",
            graph_version=6,
            current_revision=1,
            digest="e" * 64,
            call_bindings_json=json.dumps(
                [
                    {
                        "schema_version": 1,
                        "plan_revision": 1,
                        "step_id": "analysis",
                        "attempt": 1,
                        "logical_call_id": "model:1:call:1",
                    }
                ]
            ),
        )
        lane.db.add(task)
        lane.db.flush()
        operation_id = uuid4()
        source = b"print(1)"
        arguments_json = json.dumps(
            {
                "source": source.decode(),
                "input_ids": {},
                "parameters": {},
                "output_media": {},
            }
        )
        operation = ToolOperation(
            id=operation_id,
            run_id=lane.run.id,
            project_id=lane.project.id,
            conversation_id=lane.conversation.id,
            principal_id=lane.user.id,
            logical_call_id="model:1:call:1",
            capability_id="python_execute",
            capability_version="1.0.0",
            manifest_digest="a" * 64,
            arguments_json=arguments_json,
            arguments_digest=canonical_digest(
                PythonArguments.model_validate_json(arguments_json).model_dump(mode="json")
            ),
            request_digest="c" * 64,
            configuration_revision="1",
            execution_bundle_digest="d" * 64,
            status="running",
        )
        lane.db.add(operation)
        plan = TaskPlan.model_validate_json(
            json.dumps({
                "schema_version": 1,
                "revision": 1,
                "intent": "analyze",
                "steps": [
                    {
                        "schema_version": 1,
                        "id": "analysis",
                        "intent": "analyze",
                        "completion_checks": ["result exists"],
                    }
                ],
                "status": "validated",
            })
        )
        task.digest = plan.digest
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
        lane.db.commit()
        persisted_series_id = uuid4()
        lane.db.add(
            SourceSeries(
                series_id=persisted_series_id,
                task_id=task.id,
                step_id="analysis",
            )
        )
        lane.db.commit()
        reference = capture_source_version(
            lane.context(),
            lane.claim,
            operation_id=operation_id,
            task_id=task.id,
            step_id="analysis",
            source=source,
            parent_source_id=None,
            reason_digest=hashlib.sha256(b"initial").hexdigest(),
        )
        replay = capture_source_version(
            lane.context(),
            lane.claim,
            operation_id=operation_id,
            task_id=task.id,
            step_id="analysis",
            source=source,
            parent_source_id=None,
            reason_digest=hashlib.sha256(b"initial").hexdigest(),
        )
        assert reference.version == replay.version == 1
        assert reference.series_id == persisted_series_id
        assert reference == replay
        assert reference.artifact.sha256 == hashlib.sha256(source).hexdigest()
        artifact = lane.db.get(Artifact, reference.artifact.id)
        assert artifact.display_name == "analysis_v1.py"

        next_source = b"print(2)"
        next_arguments_json = json.dumps(
            {
                "source": next_source.decode(),
                "input_ids": {},
                "parameters": {},
                "output_media": {},
            }
        )
        next_operation = ToolOperation(
            run_id=lane.run.id,
            project_id=lane.project.id,
            conversation_id=lane.conversation.id,
            principal_id=lane.user.id,
            logical_call_id="model:1:call:2",
            capability_id="python_execute",
            capability_version="1.0.0",
            manifest_digest="a" * 64,
            arguments_json=next_arguments_json,
            arguments_digest=canonical_digest(
                PythonArguments.model_validate_json(next_arguments_json).model_dump(mode="json")
            ),
            request_digest="1" * 64,
            configuration_revision="1",
            execution_bundle_digest="d" * 64,
            status="running",
        )
        call_bindings = json.loads(task.call_bindings_json)
        call_bindings.append(
            {
                "schema_version": 1,
                "plan_revision": 1,
                "step_id": "analysis",
                "attempt": 2,
                "logical_call_id": "model:1:call:2",
            }
        )
        task.call_bindings_json = json.dumps(call_bindings)
        lane.db.add(next_operation)
        lane.db.commit()
        second = capture_source_version(
            lane.context(),
            lane.claim,
            operation_id=next_operation.id,
            task_id=task.id,
            step_id="analysis",
            source=next_source,
            parent_source_id=reference.source_id,
            reason_digest=hashlib.sha256(b"repair").hexdigest(),
        )
        assert second.version == 2
        assert second.parent_source_id == reference.source_id
        assert second.source_id != reference.source_id
        second_artifact = lane.db.get(Artifact, second.artifact.id)
        assert second_artifact.display_name == "analysis_v2.py"

        stale_source = b"print(3)"
        stale_arguments_json = json.dumps(
            {
                "source": stale_source.decode(),
                "input_ids": {},
                "parameters": {},
                "output_media": {},
            }
        )
        stale_operation = ToolOperation(
            run_id=lane.run.id,
            project_id=lane.project.id,
            conversation_id=lane.conversation.id,
            principal_id=lane.user.id,
            logical_call_id="model:1:call:3",
            capability_id="python_execute",
            capability_version="1.0.0",
            manifest_digest="a" * 64,
            arguments_json=stale_arguments_json,
            arguments_digest=canonical_digest(
                PythonArguments.model_validate_json(
                    stale_arguments_json
                ).model_dump(mode="json")
            ),
            request_digest="2" * 64,
            configuration_revision="1",
            execution_bundle_digest="d" * 64,
            status="running",
        )
        call_bindings.append(
            {
                "schema_version": 1,
                "plan_revision": 1,
                "step_id": "analysis",
                "attempt": 3,
                "logical_call_id": "model:1:call:3",
            }
        )
        task.call_bindings_json = json.dumps(call_bindings)
        lane.db.add(stale_operation)
        lane.db.commit()
        with pytest.raises(ValueError, match="latest same-step"):
            capture_source_version(
                lane.context(),
                lane.claim,
                operation_id=stale_operation.id,
                task_id=task.id,
                step_id="analysis",
                source=stale_source,
                parent_source_id=reference.source_id,
                reason_digest=hashlib.sha256(b"repair").hexdigest(),
            )
        assert lane.db.query(Artifact).filter_by(
            originating_operation_id=stale_operation.id
        ).count() == 0

    finally:
        lane.db.close()


def test_capture_source_version_rejects_source_not_bound_to_operation_before_storage(
    tmp_path,
):
    import hashlib
    import json
    from datetime import UTC, datetime, timedelta

    from src.openship.capabilities.contracts import canonical_digest
    from src.openship.execution.models import ToolOperation
    from src.openship.runs.tasks.contracts import TaskPlan
    from src.openship.runs.tasks.models import (
        TaskDecisionRecord,
        TaskPlanRecord,
        TaskRecord,
    )
    from src.openship.sandboxes.python_tool import PythonArguments
    from src.openship.sandboxes.source_versions import capture_source_version
    from tests.tools.test_download_gateway import DownloadLane

    lane = DownloadLane(tmp_path)
    try:
        source = b"print(approved)"
        task = TaskRecord(
            run_id=lane.run.id,
            project_id=lane.project.id,
            conversation_id=lane.conversation.id,
            initiator_id=lane.user.id,
            mode="copilot",
            graph_version=6,
            current_revision=1,
            digest="e" * 64,
            call_bindings_json=json.dumps(
                [
                    {
                        "schema_version": 1,
                        "plan_revision": 1,
                        "step_id": "analysis",
                        "attempt": 1,
                        "logical_call_id": "model:1:call:1",
                    }
                ]
            ),
        )
        lane.db.add(task)
        lane.db.flush()
        arguments_json = json.dumps(
            {
                "source": source.decode(),
                "input_ids": {},
                "parameters": {},
                "output_media": {},
            }
        )
        operation = ToolOperation(
            run_id=lane.run.id,
            project_id=lane.project.id,
            conversation_id=lane.conversation.id,
            principal_id=lane.user.id,
            logical_call_id="model:1:call:1",
            capability_id="python_execute",
            capability_version="1.0.0",
            manifest_digest="a" * 64,
            arguments_json=arguments_json,
            arguments_digest=canonical_digest(
                PythonArguments.model_validate_json(arguments_json).model_dump(mode="json")
            ),
            request_digest="c" * 64,
            configuration_revision="1",
            execution_bundle_digest="d" * 64,
            status="running",
        )
        lane.db.add(operation)
        plan = TaskPlan.model_validate_json(
            json.dumps({
                "schema_version": 1,
                "revision": 1,
                "intent": "analyze",
                "steps": [
                    {
                        "schema_version": 1,
                        "id": "analysis",
                        "intent": "analyze",
                        "completion_checks": ["result exists"],
                    }
                ],
                "status": "validated",
            })
        )
        task.digest = plan.digest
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
        lane.db.commit()

        with pytest.raises(ValueError, match="confirmed approval"):
            capture_source_version(
                lane.context(),
                lane.claim,
                operation_id=operation.id,
                task_id=task.id,
                step_id="analysis",
                source=source,
                parent_source_id=None,
                reason_digest=hashlib.sha256(b"repair").hexdigest(),
            )
        from src.openship.artifacts.models import Artifact

        assert lane.db.query(Artifact).filter_by(
            originating_operation_id=operation.id
        ).count() == 0
        lane.db.add(
            TaskDecisionRecord(
                task_id=task.id,
                run_id=lane.run.id,
                request_id=uuid4(),
                kind="plan_confirmation",
                plan_revision=1,
                expected_digest=plan.digest,
                state="confirmed",
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
        lane.db.commit()
        with pytest.raises(ValueError, match="step are not bound"):
            capture_source_version(
                lane.context(),
                lane.claim,
                operation_id=operation.id,
                task_id=task.id,
                step_id="unplanned",
                source=source,
                parent_source_id=None,
                reason_digest=hashlib.sha256(b"repair").hexdigest(),
            )
        assert lane.db.query(Artifact).filter_by(
            originating_operation_id=operation.id
        ).count() == 0
        try:
            capture_source_version(
                lane.context(),
                lane.claim,
                operation_id=operation.id,
                task_id=task.id,
                step_id="analysis",
                source=b"print(not_approved)",
                parent_source_id=None,
                reason_digest=hashlib.sha256(b"repair").hexdigest(),
            )
        except ValueError as error:
            assert "operation" in str(error) or "source" in str(error)
        else:
            raise AssertionError("unbound source bytes were accepted")
        assert lane.db.query(Artifact).filter_by(
            originating_operation_id=operation.id
        ).count() == 0
    finally:
        lane.db.close()
