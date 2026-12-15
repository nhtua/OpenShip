import hashlib
import json
from uuid import uuid4

import httpx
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


def _v6_python_lane(monkeypatch, tmp_path):
    """Task-bound v6 chat lane: validated analysis plan, two committed call
    bindings, one bound task input artifact, ExecutionConfigV6 pin, and a mock-transport
    sandbox provider.

    Credential-free sqlite lane with the ``planning_v2_enabled`` gate
    monkeypatched only; the sandbox provider records every dispatch.
    """
    from src.openship.artifacts.contracts import ArtifactRef
    from src.openship.capabilities.catalog import list_capability_manifests
    from src.openship.capabilities.contracts import CapabilityRef
    from src.openship.config import settings
    from src.openship.runs.sessions.models import ConversationSession
    from src.openship.runs.tasks.contracts import TaskContext, TaskPlan
    from src.openship.runs.tasks.inputs import bind_task_input
    from src.openship.runs.tasks.models import TaskPlanRecord, TaskRecord
    from src.openship.runs.tasks.v6_contracts import (
        ConversationEpisodeLimits,
        ExecutionConfigV6,
    )
    from src.openship.sandboxes.profile_schema import ProfileCatalog, catalog_digest
    from tests.sandboxes.test_python_tool import PythonLane
    from tests.sandboxes.test_tool import Provider, enable_sandbox

    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    enable_sandbox(monkeypatch, tmp_path)
    monkeypatch.setattr(settings, "tool_enabled_ids", "python_execute")
    lane = PythonLane(tmp_path)
    monkeypatch.setattr(settings, "artifact_root", lane.store.root)
    monkeypatch.setattr(settings, "artifact_storage_id", lane.store.storage_id)
    lane.run.kind = "chat"
    lane.run.graph_version = 6
    session = ConversationSession(
        conversation_id=lane.conversation.id,
        project_id=lane.project.id,
        epoch=1,
        graph_version=6,
        state_version=1,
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
        mode="auto",
        graph_version=6,
        current_revision=1,
        status="planned",
        digest="e" * 64,
        call_bindings_json=json.dumps(
            [
                {
                    "schema_version": 1,
                    "plan_revision": 1,
                    "step_id": "analysis",
                    "attempt": 1,
                    "logical_call_id": "model:1:call:1",
                },
                {
                    "schema_version": 1,
                    "plan_revision": 1,
                    "step_id": "analysis",
                    "attempt": 2,
                    "logical_call_id": "model:1:call:2",
                },
            ]
        ),
    )
    lane.db.add(task)
    lane.db.flush()
    plan = TaskPlan.model_validate_json(
        json.dumps(
            {
                "schema_version": 1,
                "revision": 1,
                "intent": "Analyze the committed data.",
                "steps": [
                    {
                        "schema_version": 1,
                        "id": "analysis",
                        "intent": "Analyze the selected data.",
                        "completion_checks": ["A verified analysis result exists."],
                    }
                ],
                "status": "validated",
            }
        )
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
    # A v6 Python dispatch only runs on bytes the durable task binding pins.
    input_artifact = lane.store_artifact(b"analysis-input-42\n")
    input_artifact.originating_run_id = lane.run.id
    lane.db.commit()
    input_ref = ArtifactRef(
        id=input_artifact.id,
        sha256=input_artifact.sha256,
        size_bytes=input_artifact.size_bytes,
        media_type=input_artifact.media_type,
    )
    bind_task_input(
        lane.db,
        claim=lane.claim,
        task_id=task.id,
        plan_revision=1,
        step_id="analysis",
        artifact=input_ref,
        purpose="data",
    )
    lane.db.commit()
    manifest = next(
        item for item in list_capability_manifests() if item.id == "python_execute"
    )
    python_ref = CapabilityRef(
        id=manifest.id,
        version=manifest.version,
        manifest_digest=manifest.manifest_digest,
    )
    catalog = ProfileCatalog.model_validate({"schema_version": 1, "profiles": {}})
    lane.execution = ExecutionConfigV6(
        runtime_generation="v6-native-1",
        session_id=session.id,
        session_epoch=session.epoch,
        input_frontier=0,
        allowed_capabilities=(python_ref,),
        selected_artifacts=(input_ref,),
        aws_read_catalog_digest="a" * 64,
        task_context=TaskContext(
            root_run_id=lane.run.id,
            project_id=lane.project.id,
            conversation_id=lane.conversation.id,
            initiator_id=lane.user.id,
            scope="conversation",
            mode="auto",
            graph_version=6,
            original_intent="Analyze the committed data.",
        ),
        profile_catalog=catalog,
        profile_catalog_digest=catalog_digest(catalog),
        episode_limits=ConversationEpisodeLimits(
            max_plan_steps=4,
            max_tool_calls=6,
            max_model_turns=8,
            max_generation_attempts=8,
            max_output_tokens=32_000,
        ),
    )
    lane.run.execution_configuration = lane.execution.model_dump_json()
    provider = Provider()
    provider.command_response = lambda _body: httpx.Response(
        200, content=b'{"type":"execution_complete","exit_code":0}\n'
    )
    provider.listing = lambda _path: []
    provider.install(monkeypatch)
    lane.db.commit()
    return lane, provider, task, python_ref, input_ref


def _v6_route_arguments(input_ref, source: bytes):
    """One python route call whose only input is the bound task artifact."""
    return {
        "source": source.decode(),
        "input_ids": {"data.txt": str(input_ref.id)},
        "parameters": {},
        "output_media": {},
    }


def _v6_task_step_context(task):
    return {
        "task_id": str(task.id),
        "step_id": "analysis",
        "plan_revision": 1,
    }


def _seed_analysis_v1(lane, task, source: bytes):
    """Fully capture the first durable analysis version via reviewed machinery."""
    from src.openship.capabilities.contracts import canonical_digest
    from src.openship.execution.models import ToolOperation
    from src.openship.sandboxes.python_tool import PythonArguments
    from src.openship.sandboxes.source_versions import capture_source_version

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
    lane.db.commit()
    return capture_source_version(
        lane.context(),
        lane.claim,
        operation_id=operation.id,
        task_id=task.id,
        step_id="analysis",
        source=source,
        parent_source_id=None,
        reason_digest=hashlib.sha256(b"initial").hexdigest(),
    )


@pytest.mark.asyncio
async def test_v6_capture_allocates_series_once_per_operation(monkeypatch, tmp_path):
    from src.openship.artifacts.models import Artifact
    from src.openship.execution.gateway import ToolGateway
    from src.openship.providers.control import InvocationControl
    from src.openship.runs.tasks.models import TaskStepAttempt
    from src.openship.sandboxes.source_versions import SourceVersion

    lane, provider, task, python_ref, input_ref = _v6_python_lane(monkeypatch, tmp_path)
    try:
        initial = b"print('analysis v1')\n"
        first = _seed_analysis_v1(lane, task, initial)
        repaired = b"print('analysis v2 repaired')\n"
        published = await ToolGateway(lane.session_factory).execute_tool(
            claim=lane.claim,
            context=lane.context(),
            logical_call_id="model:1:call:2",
            ref=python_ref,
            arguments=_v6_route_arguments(input_ref, repaired),
            inputs=(),
            task_step_context=_v6_task_step_context(task),
            control=InvocationControl(),
        )
        assert published.status == "succeeded", published.error
        assert len(provider.commands) == 1, "the repaired program dispatched once"
        lane.db.expire_all()
        rows = (
            lane.db.query(SourceVersion)
            .filter_by(task_id=task.id, step_id="analysis")
            .order_by(SourceVersion.version)
            .all()
        )
        assert [row.version for row in rows] == [1, 2]
        assert len({row.series_id for row in rows}) == 1, "one durable series per step"
        allocated = [
            row for row in rows if row.originating_operation_id == published.operation_id
        ]
        assert len(allocated) == 1, "analysis_v2 allocated exactly once for the operation"
        second = allocated[0]
        assert second.version == 2
        assert second.parent_source_id == first.source_id
        assert second.capture_state == "ready"
        assert second.source_sha256 == hashlib.sha256(repaired).hexdigest()
        assert rows[0].source_sha256 == hashlib.sha256(initial).hexdigest()
        assert second.artifact_sha256 == second.source_sha256
        assert second.artifact_size_bytes == len(repaired)
        artifact = lane.db.get(Artifact, second.artifact_id)
        assert artifact.display_name == "analysis_v2.py"
        assert artifact.status == "ready"
        assert artifact.originating_operation_id == published.operation_id
        assert artifact.sha256 == second.artifact_sha256
        assert published.result["source"]["id"] == str(second.artifact_id)

        lane.db.add(
            TaskStepAttempt(
                task_id=task.id,
                run_id=lane.run.id,
                plan_revision=1,
                step_id="analysis",
                ordinal=2,
                graph_version=6,
                status="succeeded",
                operation_id=published.operation_id,
                source_version_id=second.id,
            )
        )
        lane.db.commit()
        lane.db.expire_all()
        attempt = lane.db.query(TaskStepAttempt).filter_by(
            task_id=task.id, operation_id=published.operation_id
        ).one()
        assert attempt.source_version_id == second.id
        assert lane.db.get(SourceVersion, attempt.source_version_id).capture_state == "ready"
    finally:
        lane.db.close()


@pytest.mark.asyncio
async def test_v6_replay_reuses_source_ref_no_new_version(monkeypatch, tmp_path):
    from src.openship.execution.gateway import ToolGateway
    from src.openship.providers.control import InvocationControl
    from src.openship.sandboxes.source_versions import (
        SourceVersion,
        capture_source_version,
    )

    lane, provider, task, python_ref, input_ref = _v6_python_lane(monkeypatch, tmp_path)
    try:
        initial = b"print('analysis v1')\n"
        first = _seed_analysis_v1(lane, task, initial)
        repaired = b"print('analysis v2 repaired')\n"
        arguments = _v6_route_arguments(input_ref, repaired)
        task_step_context = _v6_task_step_context(task)
        published = await ToolGateway(lane.session_factory).execute_tool(
            claim=lane.claim,
            context=lane.context(),
            logical_call_id="model:1:call:2",
            ref=python_ref,
            arguments=arguments,
            inputs=(),
            task_step_context=task_step_context,
            control=InvocationControl(),
        )
        assert published.status == "succeeded", published.error
        assert len(provider.commands) == 1
        lane.db.expire_all()
        allocated = lane.db.query(SourceVersion).filter_by(
            originating_operation_id=published.operation_id
        ).one()
        assert allocated.version == 2 and allocated.capture_state == "ready"

        replay = await ToolGateway(lane.session_factory).execute_tool(
            claim=lane.claim,
            context=lane.context(),
            logical_call_id="model:1:call:2",
            ref=python_ref,
            arguments=arguments,
            inputs=(),
            task_step_context=task_step_context,
            control=InvocationControl(),
        )
        assert replay == published
        assert replay.result["source"]["id"] == str(allocated.artifact_id)
        assert len(provider.commands) == 1, "authorized replay never re-dispatches"

        # Replay of the still-open capture re-derives the same durable
        # reference through capture's existing-row branch.
        again = capture_source_version(
            lane.context(),
            lane.claim,
            operation_id=first.originating_operation_id,
            task_id=task.id,
            step_id="analysis",
            source=initial,
            parent_source_id=first.parent_source_id,
            reason_digest=first.reason_digest,
        )
        assert again == first
        assert again.source_id == first.source_id
        assert again.artifact.id == first.artifact.id
        assert again.version == first.version == 1
        lane.db.expire_all()
        assert lane.db.query(SourceVersion).filter_by(
            originating_operation_id=first.originating_operation_id
        ).count() == 1, "authorized replay adds no phantom version"
        assert lane.db.query(SourceVersion).filter_by(
            originating_operation_id=published.operation_id
        ).count() == 1, "the dispatched operation still owns exactly one version"
        assert lane.db.query(SourceVersion).filter_by(
            task_id=task.id, step_id="analysis"
        ).count() == 2, "the step series still has exactly two durable versions"
    finally:
        lane.db.close()


@pytest.mark.asyncio
async def test_v6_interrupted_capture_blocks_dispatch(monkeypatch, tmp_path):
    from src.openship.artifacts.filesystem import ArtifactStorageError
    from src.openship.artifacts.models import Artifact
    from src.openship.execution.gateway import ToolGateway
    from src.openship.providers.control import InvocationControl
    from src.openship.sandboxes.source_versions import SourceVersion

    lane, provider, task, python_ref, input_ref = _v6_python_lane(monkeypatch, tmp_path)
    try:
        real_store = lane.store

        class InterruptedStore:
            def __getattr__(self, name):
                return getattr(real_store, name)

            def stage(self, *args, **kwargs):
                raise ArtifactStorageError("injected capture interruption")

        lane.store = InterruptedStore()
        repaired = b"print('never dispatched')\n"
        result = await ToolGateway(lane.session_factory).execute_tool(
            claim=lane.claim,
            context=lane.context(),
            logical_call_id="model:1:call:2",
            ref=python_ref,
            arguments=_v6_route_arguments(input_ref, repaired),
            inputs=(),
            task_step_context=_v6_task_step_context(task),
            control=InvocationControl(),
        )
        assert result.status != "succeeded", "storage-blocked capture never succeeds"
        assert not provider.commands, "missing bytes are never handed to the sandbox"
        lane.db.expire_all()
        pending = lane.db.query(SourceVersion).filter_by(
            originating_operation_id=result.operation_id
        ).all()
        assert len(pending) == 1, "the interrupted allocation stays reconcilable"
        row = pending[0]
        assert row.capture_state == "capturing"
        assert row.version == 1
        assert row.parent_source_id is None
        assert row.source_sha256 == hashlib.sha256(repaired).hexdigest()
        assert (
            row.artifact_id,
            row.artifact_sha256,
            row.artifact_size_bytes,
            row.artifact_media_type,
        ) == (None, None, None, None)
        assert lane.db.query(Artifact).filter_by(
            originating_operation_id=result.operation_id, status="ready"
        ).count() == 0, "no ready bytes after the interrupted capture"
        assert not list(
            real_store.root.rglob(".staging/*/content")
        ), "interrupted staging is reconciled away"
    finally:
        lane.db.close()


@pytest.mark.asyncio
async def test_v6_identical_source_retry_and_invalid_lineage_never_report_provider_unavailable(
    monkeypatch, tmp_path
):
    from src.openship.execution.gateway import _PRE_DISPATCH_MESSAGES, ToolGateway
    from src.openship.execution.publication import _ERROR_MESSAGES
    from src.openship.providers.control import InvocationControl

    lane, provider, task, python_ref, input_ref = _v6_python_lane(monkeypatch, tmp_path)
    try:
        initial = b"print('analysis v1')\n"
        _seed_analysis_v1(lane, task, initial)
        gateway = ToolGateway(lane.session_factory)
        repeated = await gateway.execute_tool(
            claim=lane.claim,
            context=lane.context(),
            logical_call_id="model:1:call:2",
            ref=python_ref,
            arguments=_v6_route_arguments(input_ref, initial),
            inputs=(),
            task_step_context=_v6_task_step_context(task),
            control=InvocationControl(),
        )
        assert repeated.status == "failed"
        assert repeated.error is not None
        assert repeated.error.code == "python_source_identical_retry"
        assert (
            repeated.error.message
            == _PRE_DISPATCH_MESSAGES["python_source_identical_retry"]
            == _ERROR_MESSAGES["python_source_identical_retry"]
        )
        assert "unavailable" not in repeated.error.message.lower()
        assert provider.commands == []
    finally:
        lane.db.close()

    mismatch_dir = tmp_path / "mismatch"
    mismatch_dir.mkdir()
    mismatch_lane, mismatch_provider, mismatch_task, mismatch_ref, mismatch_input = (
        _v6_python_lane(monkeypatch, mismatch_dir)
    )
    try:
        from src.openship.sandboxes.source_versions import SourceSeries, SourceVersion

        stale_series_id = uuid4()
        mismatch_lane.db.add(
            SourceSeries(
                series_id=stale_series_id,
                task_id=mismatch_task.id,
                step_id="analysis",
            )
        )
        mismatch_lane.db.add(
            SourceVersion(
                series_id=stale_series_id,
                task_id=mismatch_task.id,
                step_id="analysis",
                version=1,
                source_sha256=hashlib.sha256(b"prior").hexdigest(),
                capture_state="capturing",
                parent_source_id=None,
                originating_operation_id=uuid4(),
                reason_digest=hashlib.sha256(b"initial").hexdigest(),
            )
        )
        mismatch_lane.db.commit()
        mismatched = await ToolGateway(mismatch_lane.session_factory).execute_tool(
            claim=mismatch_lane.claim,
            context=mismatch_lane.context(),
            logical_call_id="model:1:call:1",
            ref=mismatch_ref,
            arguments=_v6_route_arguments(mismatch_input, b"print('new source')\n"),
            inputs=(),
            task_step_context=_v6_task_step_context(mismatch_task),
            control=InvocationControl(),
        )
        assert mismatched.status == "failed"
        assert mismatched.error is not None
        assert mismatched.error.code == "python_source_lineage_invalid"
        assert (
            mismatched.error.message
            == _PRE_DISPATCH_MESSAGES["python_source_lineage_invalid"]
            == _ERROR_MESSAGES["python_source_lineage_invalid"]
        )
        assert "unavailable" not in mismatched.error.message.lower()
        assert mismatch_provider.commands == []
    finally:
        mismatch_lane.db.close()
