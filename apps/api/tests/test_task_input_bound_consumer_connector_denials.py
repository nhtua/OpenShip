"""Qualification of task-input authority vs. connector broker reachability."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from src.openship.artifacts.models import Artifact
from src.openship.capabilities.catalog import list_capability_manifests
from src.openship.capabilities.contracts import (
    CapabilityRef,
    ConnectorRef,
    ExecutionConfig,
    ExecutionConfigV2,
)
from src.openship.config import settings
from src.openship.connectors.credentials.broker import (
    ConnectorCredentialError,
    SearchCredentialBroker,
)
from src.openship.connectors.models import Connector, CredentialVersion
from src.openship.database.session import SessionLocal
from src.openship.execution import gateway as gateway_module
from src.openship.execution.gateway import ToolGateway
from src.openship.execution.models import ToolOperation
from src.openship.providers.control import InvocationControl
from src.openship.runs.tasks.models import TaskInputBinding, TaskStepAttempt


def _manifest_ref(capability_id: str) -> CapabilityRef:
    manifest = next(
        item for item in list_capability_manifests() if item.id == capability_id
    )
    return CapabilityRef(
        id=manifest.id,
        version=manifest.version,
        manifest_digest=manifest.manifest_digest,
    )


@pytest.mark.asyncio
async def test_bound_workspace_read_is_not_a_connector_broker_dispatch(
    monkeypatch, tmp_path
):
    """The bound step is persisted, while its matching local capability has no broker."""
    from tests.sandboxes.test_tool import Lane
    from tests.test_task_input_bindings import _prior_run, _v6_task

    lane = Lane(tmp_path)
    broker_constructions = []
    original_broker = gateway_module.SearchCredentialBroker

    def observe_broker(*args, **kwargs):
        broker_constructions.append((args, kwargs))
        return original_broker(*args, **kwargs)

    monkeypatch.setattr(gateway_module, "SearchCredentialBroker", observe_broker)
    try:
        task = _v6_task(lane, monkeypatch)
        producer = _prior_run(lane)
        producer_id = producer.id
        consumer_id = lane.run.id
        connector_id = uuid.uuid4()
        credential_id = uuid.uuid4()
        assert len({producer_id, consumer_id, connector_id, credential_id}) == 4

        artifact = lane.store_artifact(b"bound consumer evidence")
        artifact.originating_run_id = producer_id
        lane.db.commit()
        from src.openship.artifacts.contracts import ArtifactRef
        from src.openship.runs.tasks.inputs import bind_task_input

        reference = ArtifactRef(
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
            artifact=reference,
            purpose="data",
        )
        lane.db.commit()
        assert lane.db.get(TaskInputBinding, binding.id) is not None

        from src.openship.workspace.store import ConversationWorkspaceStore

        workspace_root = tmp_path / "workspaces"
        workspace_root.mkdir()
        monkeypatch.setattr(settings, "workspace_root", workspace_root)
        workspace_store = ConversationWorkspaceStore(workspace_root)

        # The local workspace-read reference exactly matches the pinned capability.
        workspace_ref = _manifest_ref("workspace_read")
        assert workspace_ref.id == "workspace_read"
        workspace_manifest = next(
            item for item in list_capability_manifests() if item.id == workspace_ref.id
        )
        execution = ExecutionConfig(
            graph_kind="chat",
            graph_version=6,
            allowed_capabilities=(workspace_ref,),
        )
        lane.run.kind = "chat"
        lane.run.graph_version = 6
        lane.run.execution_configuration = execution.model_dump_json()
        lane.db.commit()
        context = lane.context()
        context.execution = execution
        context.workspace_store = workspace_store
        context.authorization = context.authorization.model_copy(
            update={"target_id": str(lane.run.id)}
        )
        with context.session_factory() as before:
            counts_before = (
                before.query(ToolOperation).filter_by(run_id=producer_id).count(),
                before.query(TaskStepAttempt)
                .filter_by(task_id=task.id, step_id="analyze")
                .count(),
                before.query(Artifact)
                .filter_by(originating_run_id=producer_id)
                .count(),
                before.query(TaskInputBinding).filter_by(task_id=task.id).count(),
            )
        result = await ToolGateway(context.session_factory).execute_tool(
            claim=lane.claim,
            context=context,
            logical_call_id="consumer:workspace-read-unavailable-path",
            ref=workspace_ref,
            arguments={
                "operation": "read_file",
                "path": "missing.txt",
                "start_line": 1,
                "max_lines": 50,
                "max_bytes": 4096,
            },
            task_step_context={
                "task_id": str(task.id),
                "step_id": "analyze",
                "plan_revision": 1,
            },
            control=InvocationControl(),
        )
        assert result.status == "failed"
        assert result.error.code == "path_not_found"
        with context.session_factory() as after:
            counts_after = (
                after.query(ToolOperation).filter_by(run_id=producer_id).count(),
                after.query(TaskStepAttempt)
                .filter_by(task_id=task.id, step_id="analyze")
                .count(),
                after.query(Artifact).filter_by(originating_run_id=producer_id).count(),
                after.query(TaskInputBinding).filter_by(task_id=task.id).count(),
            )
            assert counts_after == counts_before
            after.rollback()
        with context.session_factory() as after_rollback:
            assert (
                after_rollback.query(ToolOperation)
                .filter_by(run_id=producer_id)
                .count()
                == counts_before[0]
            )
            assert (
                after_rollback.query(TaskStepAttempt)
                .filter_by(task_id=task.id, step_id="analyze")
                .count()
                == counts_before[1]
            )
            assert (
                after_rollback.query(Artifact)
                .filter_by(originating_run_id=producer_id)
                .count()
                == counts_before[2]
            )
            assert (
                after_rollback.query(TaskInputBinding)
                .filter_by(task_id=task.id)
                .count()
                == counts_before[3]
            )
        assert broker_constructions == []
        connector_kinds = getattr(workspace_manifest, "connector_kinds", ())
        assert not connector_kinds
        # The merged workspace_read manifest is schema 2 (the only version that
        # carries ``operations``), but broker dispatch additionally requires
        # connector_kinds — a local capability never has any, so no broker.
        assert workspace_manifest.schema_version == 2
        # Broker dispatch is guarded by schema 2/3 plus connector_kinds.
        assert not (workspace_manifest.schema_version in (2, 3) and connector_kinds)
        assert broker_constructions == []
    finally:
        lane.db.close()


@pytest.mark.asyncio
async def test_bound_python_consumer_consumes_input_without_connector_broker(
    monkeypatch, tmp_path
):
    import httpx

    from src.openship.capabilities.contracts import ArtifactRef
    from src.openship.runs.tasks.inputs import bind_task_input
    from src.openship.sandboxes import tool as sandbox_tool
    from tests.sandboxes.test_python_tool import PythonLane
    from tests.sandboxes.test_tool import Provider, enable_sandbox
    from tests.test_task_input_bindings import _prior_run, _v6_task

    enable_sandbox(monkeypatch, tmp_path)
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "tool_enabled_ids", "python_execute")
    lane = PythonLane(tmp_path)
    broker_constructions = []
    original_broker = gateway_module.SearchCredentialBroker
    original_prepare = sandbox_tool.prepare_execution
    staged_inputs = []

    def observe_broker(*args, **kwargs):
        broker_constructions.append((args, kwargs))
        return original_broker(*args, **kwargs)

    def observe_prepare(*args, **kwargs):
        prepared = original_prepare(*args, **kwargs)
        staged_inputs.append(prepared.inputs)
        return prepared

    monkeypatch.setattr(gateway_module, "SearchCredentialBroker", observe_broker)
    monkeypatch.setattr(sandbox_tool, "prepare_execution", observe_prepare)
    producer = None
    try:
        task = _v6_task(lane, monkeypatch)
        producer = _prior_run(lane)
        artifact_bytes = b"bound-consumer-payload"
        artifact = lane.store_artifact(artifact_bytes)
        artifact.originating_run_id = producer.id
        lane.db.commit()
        artifact_ref = ArtifactRef(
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
            artifact=artifact_ref,
            purpose="data",
        )
        lane.db.commit()

        python_ref = lane.ref
        execution = ExecutionConfig(
            graph_kind="chat",
            graph_version=6,
            allowed_capabilities=(python_ref,),
            selected_artifacts=(artifact_ref,),
        )
        lane.execution = execution
        lane.run.kind = "chat"
        lane.run.graph_version = 6
        lane.run.execution_configuration = execution.model_dump_json()
        lane.db.commit()

        provider = Provider()
        provider.command_response = lambda _body: httpx.Response(
            200, content=b'{"type":"execution_complete","exit_code":0}\n'
        )
        provider.listing = lambda _path: []
        provider.install(monkeypatch)

        producer_id = producer.id
        consumer_id = lane.run.id
        connector_id = uuid.uuid4()
        credential_id = uuid.uuid4()
        assert (
            len(
                {
                    producer_id,
                    consumer_id,
                    connector_id,
                    credential_id,
                    artifact.id,
                    binding.id,
                }
            )
            == 6
        )

        def state(db):
            operation_rows = (
                db.query(ToolOperation)
                .filter_by(run_id=producer_id)
                .order_by(ToolOperation.id)
                .all()
            )
            artifact_rows = (
                db.query(Artifact)
                .filter_by(originating_run_id=producer_id)
                .order_by(Artifact.id)
                .all()
            )
            binding_rows = (
                db.query(TaskInputBinding)
                .filter_by(task_id=task.id)
                .order_by(TaskInputBinding.id)
                .all()
            )
            attempt_rows = (
                db.query(TaskStepAttempt)
                .filter_by(run_id=producer_id)
                .order_by(TaskStepAttempt.id)
                .all()
            )
            return (
                tuple((row.id, row.status) for row in operation_rows),
                tuple(
                    (row.id, row.sha256, row.size_bytes, row.originating_operation_id)
                    for row in artifact_rows
                ),
                tuple(
                    (
                        row.id,
                        row.producer_run_id,
                        row.artifact_id,
                        row.artifact_sha256,
                    )
                    for row in binding_rows
                ),
                tuple((row.id, row.operation_id, row.status) for row in attempt_rows),
            )

        with lane.session_factory() as before:
            before_state = state(before)
        result = await ToolGateway(lane.context().session_factory).execute_tool(
            claim=lane.claim,
            context=lane.context(),
            logical_call_id="consumer:bound-python-input",
            ref=python_ref,
            arguments={
                "source": "print('consumed bound input')\n",
                "input_ids": {"bound.txt": str(artifact.id)},
                "parameters": {},
                "output_media": {},
            },
            inputs=(),
            task_step_context={
                "task_id": str(task.id),
                "step_id": "analyze",
                "plan_revision": 1,
            },
            control=InvocationControl(),
        )

        assert result.status == "succeeded", result.error
        assert staged_inputs == [{"bound.txt": artifact_bytes}]
        assert broker_constructions == []
        assert result.error is None
        with lane.session_factory() as after:
            consumer_operation = after.get(ToolOperation, result.operation_id)
            assert consumer_operation is not None
            refs = json.loads(consumer_operation.input_artifact_refs)
            assert refs[0]["pin"]["binding_id"] == str(binding.id)
            assert refs[0]["pin"]["task_id"] == str(task.id)
            assert refs[0]["pin"]["step_id"] == "analyze"
            assert refs[0]["artifact"]["id"] == str(artifact.id)
            assert state(after) == before_state
            after.rollback()
        with lane.session_factory() as after_rollback:
            assert state(after_rollback) == before_state
        python_manifest = next(
            item for item in list_capability_manifests() if item.id == python_ref.id
        )
        assert python_manifest.schema_version == 1
        assert not getattr(python_manifest, "connector_kinds", ())
        assert not (
            python_manifest.schema_version in (2, 3)
            and getattr(python_manifest, "connector_kinds", ())
        )
        assert result.error is None
    finally:
        lane.db.close()


@pytest.mark.parametrize(
    ("scenario", "expected_code"),
    [
        ("revoked-credential", "connector_revoked"),
        ("disabled-connector", "connector_unavailable"),
        ("expired-credential", "connector_expired"),
        ("missing-credential", "connector_scope_denied"),
        ("missing-revision", "connector_scope_denied"),
        ("kind-mismatch", "connector_scope_denied"),
        ("unavailable-store", "credential_store_unavailable"),
    ],
)
def test_search_broker_real_lookup_denial_family(
    scenario, expected_code, monkeypatch, tmp_path
):
    """Use persisted Connector rows at the broker's maintained lookup."""
    from src.openship.execution.gateway import _PRE_DISPATCH_MESSAGES
    from tests.connectors.test_search_broker import _create_connector, _identity, _keys

    _keys(monkeypatch, tmp_path)
    with SessionLocal() as db:
        owner, project = _identity(db, f"broker-{scenario}")
        consumer, consumer_project = _identity(db, f"consumer-{scenario}")
        assert owner.id != consumer.id
        assert project.id != consumer_project.id
        reference = _create_connector(db, owner, project, visibility="project")
        connector = db.get(Connector, reference.id)
        credential = db.get(CredentialVersion, reference.credential_version_id)
        if scenario == "revoked-credential":
            credential.state = "revoked"
        elif scenario == "disabled-connector":
            connector.enabled = False
        elif scenario == "expired-credential":
            credential.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        db.commit()
        project_id = project.id

    broker = SearchCredentialBroker(SessionLocal)
    if scenario in {"missing-credential", "missing-revision", "kind-mismatch"}:
        if scenario == "missing-credential":
            reference = reference.model_copy(
                update={"credential_version_id": uuid.uuid4()}
            )
        elif scenario == "missing-revision":
            reference = reference.model_copy(
                update={"configuration_revision": reference.configuration_revision + 1}
            )
        else:
            reference = reference.model_copy(update={"kind": "tavily"})
        operation = lambda: broker.validate(
            project_id=project_id, kind="brave", reference=reference
        )
    elif scenario == "unavailable-store":
        monkeypatch.setattr(settings, "connector_installation_id", None)
        operation = lambda: broker.acquire(
            project_id=project_id, kind="brave", reference=reference
        )
    else:
        operation = lambda: broker.validate(
            project_id=project_id, kind="brave", reference=reference
        )

    with pytest.raises(ConnectorCredentialError) as refused:
        operation()
    assert refused.value.code == expected_code
    assert _PRE_DISPATCH_MESSAGES[refused.value.code]


@pytest.mark.asyncio
@pytest.mark.parametrize("code", sorted(ConnectorCredentialError._CODES))
async def test_search_connector_gateway_classifies_broker_refusal(
    code, monkeypatch, tmp_path
):
    """Search dispatch preserves the closed broker code and maintained copy."""
    from src.openship.artifacts.filesystem import LocalArtifactStore
    from src.openship.execution.gateway import _PRE_DISPATCH_MESSAGES
    from tests.execution.test_gateway import _running_tool

    monkeypatch.setattr(settings, "tool_enabled_ids", "brave_web_search")
    manifest = next(
        item for item in list_capability_manifests() if item.id == "brave_web_search"
    )
    search_ref = CapabilityRef(
        id=manifest.id,
        version=manifest.version,
        manifest_digest=manifest.manifest_digest,
    )
    with SessionLocal() as db:
        user, project, _conversation, run, claim, _legacy_ref, context = _running_tool(
            db
        )
        user_id = user.id
        project_id = project.id
        connector_ref = ConnectorRef(
            id=uuid.uuid4(),
            kind="brave",
            configuration_revision=1,
            visibility="project",
            credential_version_id=uuid.uuid4(),
        )
        execution = ExecutionConfigV2(
            graph_kind="chat",
            graph_version=2,
            allowed_capabilities=(search_ref,),
            connector_refs=(connector_ref,),
        )
        run.kind = execution.graph_kind
        run.graph_version = execution.graph_version
        run.execution_configuration = execution.model_dump_json()
        context.execution = execution
        store = LocalArtifactStore(tmp_path / "search-artifacts", uuid.uuid4())
        store.initialize()
        context.artifact_store = store
        context.authorization = context.authorization.model_copy(
            update={"target_id": str(run.id)}
        )
        db.commit()

    observed = []

    def refuse(self, *, project_id, kind, reference):
        observed.append((project_id, kind, reference))
        raise ConnectorCredentialError(code)

    monkeypatch.setattr(gateway_module.SearchCredentialBroker, "validate", refuse)
    result = await ToolGateway(SessionLocal).execute_tool(
        claim=claim,
        context=context,
        logical_call_id=f"consumer:broker-refusal:{uuid.uuid4()}",
        ref=search_ref,
        arguments={"query": "safe synthetic query", "max_results": 1},
        control=InvocationControl(),
    )

    assert observed == [(project_id, "brave", connector_ref)], result.error
    assert result.status == "failed"
    assert result.error.code == code
    assert result.error.message == _PRE_DISPATCH_MESSAGES[code]
    assert user_id != project_id
