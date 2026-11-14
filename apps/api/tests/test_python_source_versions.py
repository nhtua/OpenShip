from uuid import uuid4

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
    )
    assert reference.version == 2
    assert reference.artifact.size_bytes == 17
    assert reference.artifact.media_type == "text/plain"


def test_capture_source_version_reuses_operation_idempotently(tmp_path):
    import hashlib
    import json

    from src.openship.artifacts.models import Artifact
    from src.openship.execution.models import ToolOperation
    from src.openship.runs.tasks.models import TaskRecord
    from src.openship.sandboxes.source_versions import capture_source_version
    from tests.tools.test_download_gateway import DownloadLane

    lane = DownloadLane(tmp_path)
    try:
        task = TaskRecord(
            run_id=lane.run.id,
            project_id=lane.project.id,
            conversation_id=lane.conversation.id,
            initiator_id=lane.user.id,
            graph_version=6,
            current_revision=1,
        )
        lane.db.add(task)
        operation_id = uuid4()
        source = b"print(1)"
        operation = ToolOperation(
            id=operation_id,
            run_id=lane.run.id,
            project_id=lane.project.id,
            conversation_id=lane.conversation.id,
            principal_id=lane.user.id,
            logical_call_id="python:v1",
            capability_id="python_execute",
            capability_version="1.0.0",
            manifest_digest="a" * 64,
            arguments_json=json.dumps({"source": source.decode()}),
            arguments_digest="b" * 64,
            request_digest="c" * 64,
            configuration_revision="1",
            execution_bundle_digest="d" * 64,
            status="running",
        )
        lane.db.add(operation)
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
        assert reference == replay
        assert reference.artifact.sha256 == hashlib.sha256(source).hexdigest()
        artifact = lane.db.get(Artifact, reference.artifact.id)
        assert artifact.display_name == "analysis_v1.py"
    finally:
        lane.db.close()
