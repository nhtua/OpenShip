import base64
import hashlib
import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.artifacts.filesystem import LocalArtifactStore
from src.openship.artifacts.models import Artifact
from src.openship.auth.models import User
from src.openship.capabilities.catalog import (
    list_capability_manifests,
    list_legacy_search_manifests,
)
from src.openship.capabilities.contracts import (
    AuthorizationContext,
    CapabilityManifestV2,
    CapabilityRef,
    ConnectorRef,
    ExecutionConfig,
    ExecutionConfigV2,
    ProfileRequirement,
    ToolInvocationContext,
    canonical_digest,
)
from src.openship.capabilities.definitions import (
    TOOL_HANDLER_OVERRIDES,
    ToolDefinitionEntry,
    get_tool_definition,
    implementation_digest_for,
    register_tool_definition,
    unregister_tool_definition,
)
from src.openship.chat.models import Conversation
from src.openship.config import settings
from src.openship.connectors.models import Connector, ConnectorRevision
from src.openship.connectors.service import create_connector
from src.openship.database.session import SessionLocal
from src.openship.events.service import Event
from src.openship.execution.admission import (
    acquire_execution_slot,
    admit_operation,
    release_execution_slot,
)
from src.openship.execution.gateway import ToolGateway
from src.openship.execution.models import ExecutionSlot, ToolAttempt, ToolOperation
from src.openship.execution.projections import project_operation
from src.openship.execution.publication import (
    ToolPublicationError,
    validate_workspace_result,
)
from src.openship.providers.control import InvocationControl
from src.openship.runs.models import Outbox, Run, RunJob
from src.openship.runs.queue import Claim
from src.openship.runs.worker import Worker
from src.openship.tools.search.contracts import SearchObservation
from src.openship.tools.search.http import SearchToolError
from src.openship.workspace.models import Project
from src.openship.workspace.store import ConversationWorkspaceStore

MANAGED_API_KEY = "synthetic-managed-gateway-key"  # rayloc:ignore


def _running_tool(db, *, tool_id="brave_web_search", worker_id="gateway-worker"):
    manifests = (
        list_legacy_search_manifests()
        if tool_id in {"brave_web_search", "tavily_web_search"}
        else list_capability_manifests()
    )
    manifest = next(item for item in manifests if item.id == tool_id)
    ref = CapabilityRef(
        id=manifest.id,
        version=manifest.version,
        manifest_digest=manifest.manifest_digest,
    )
    user = User(
        username=f"gateway_{uuid.uuid4().hex[:12]}",
        email=f"gateway_{uuid.uuid4().hex}@example.test",
        password_hash="test-hash",
    )
    db.add(user)
    db.flush()
    project = Project(owner_user_id=user.id, name="Gateway test")
    db.add(project)
    db.flush()
    conversation = Conversation(
        user_id=user.id, project_id=project.id, title="Gateway test"
    )
    db.add(conversation)
    db.flush()
    # Review C4 / plan Task 21: the gateway picks the serving branch by the
    # definition's dispatch surface, not by the manifest effect label, so the
    # fixture mirrors the surface too.
    local = get_tool_definition(manifest).dispatch_surface == "local"
    refs = (ref,)
    execution = ExecutionConfig(
        graph_kind="chat" if local else "tool",
        graph_version=2 if local else 1,
        allowed_capabilities=refs,
        credential_binding_refs=(manifest.credential_binding_ref,)
        if getattr(manifest, "credential_binding_ref", None)
        else (),
    )
    run = Run(
        conversation_id=conversation.id,
        project_id=project.id,
        client_request_id=str(uuid.uuid4()),
        status="running",
        kind=execution.graph_kind,
        graph_version=execution.graph_version,
        fence=1,
        execution_configuration=execution.model_dump_json(),
    )
    db.add(run)
    db.flush()
    job = RunJob(
        run_id=run.id,
        fence=1,
        owner_id=worker_id,
        lease_until=datetime.now(UTC) + timedelta(minutes=1),
    )
    db.add(job)
    db.commit()
    claim = Claim(
        run_id=run.id,
        fence=1,
        lease_until=job.lease_until,
        worker_id=worker_id,
        user_id=user.id,
    )
    context = ToolInvocationContext(
        authorization=AuthorizationContext(
            principal_id=user.id,
            project_id=project.id,
            conversation_id=conversation.id,
            action="execute_tool",
            target_id=str(run.id),
        ),
        execution=execution,
        credential_resolver=lambda name: (
            f"{tool_id}-test-key" if name == manifest.credential_binding_ref else None
        ),
        session_factory=SessionLocal,
    )
    return user, project, conversation, run, claim, ref, context


def _observation(ref, query="gateway test"):
    return SearchObservation(
        schema_version=1,
        tool=ref,
        query=query,
        observed_at=datetime.now(UTC),
        requested_count=2,
        returned_count=1,
        items=(
            {
                "title": "Gateway result",
                "url": "https://example.com/result",
                "snippet": "A normalized result.",
                "rank": 1,
            },
        ),
        truncated=False,
        provider_metadata={},
    )


class RegistryArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    count: int = Field(ge=1, le=3)


class RegistryHandlerResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    private_label: str
    object_id: uuid.UUID


class RegistryPublicResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    label: str
    result_id: uuid.UUID


def _registry_manifest(
    *,
    effect: str = "read_only_local",
    enablement_requirements: tuple[str, ...] = (),
) -> CapabilityManifestV2:
    implementation_files = ("tests/execution/test_gateway.py",)
    fields: dict[str, Any] = {
        "schema_version": 2,
        "id": "registry_gateway_tool",
        "version": "1.0.0",
        "implementation_digest": implementation_digest_for(implementation_files),
        "description": "Return a safe summary for one bounded count.",
        "input_schema": RegistryArguments.model_json_schema(),
        "output_schema": RegistryPublicResult.model_json_schema(),
        "effect": effect,
        "enablement_requirements": enablement_requirements,
        "limits": {"max_model_result_bytes": 1024},
        "outputs": (),
        "connector_kinds": (),
        "operations": (),
        "target_kinds": (),
        "execution_kind": "maintained",
    }
    return CapabilityManifestV2(**fields, manifest_digest=canonical_digest(fields))


@pytest.mark.asyncio
async def test_registered_definition_runs_through_generic_gateway_and_projects_safe_result(
    monkeypatch, tmp_path
):
    manifest = _registry_manifest()
    object_id = uuid.uuid4()

    async def handler(arguments, _context, _control):
        return RegistryHandlerResult(
            private_label=f"result-{arguments.count}", object_id=object_id
        )

    entry = ToolDefinitionEntry(
        manifest=manifest,
        description="Return a safe summary for one bounded count.",
        argument_model=RegistryArguments,
        result_model=RegistryPublicResult,
        handler=handler,
        handler_result_model=RegistryHandlerResult,
        implementation_files=("tests/execution/test_gateway.py",),
        result_projector=lambda value: {
            "label": value["private_label"],
            "result_id": value["object_id"],
        },
    )
    register_tool_definition(entry)
    monkeypatch.setattr(settings, "tool_enabled_ids", manifest.id)
    db = SessionLocal()
    try:
        _user, _project, _conversation, _run, claim, ref, context = _running_tool(
            db, tool_id=manifest.id
        )
        context.artifact_store = LocalArtifactStore(
            tmp_path / "registry-store", uuid.uuid4()
        )
        context.artifact_store.initialize()

        result = await ToolGateway(SessionLocal).execute_tool(
            claim=claim,
            context=context,
            logical_call_id="model:0:registry",
            ref=ref,
            arguments={"count": 2},
            control=InvocationControl(),
        )

        assert result.status == "succeeded", result.error
        assert result.result == {"label": "result-2", "result_id": str(object_id)}
        operation = db.query(ToolOperation).filter_by(run_id=claim.run_id).one()
        assert project_operation(db, operation).result == result.result
    finally:
        db.close()
        unregister_tool_definition(manifest.id)


class _WorkspaceTestError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@pytest.mark.asyncio
async def test_gateway_requires_workspace_store_when_conversation_workspace_enabled(
    monkeypatch, tmp_path
):
    manifest = _registry_manifest(
        effect="read_only_local",
        enablement_requirements=("conversation_workspace",),
    )
    called = []

    async def handler(_arguments, _invocation, _control):
        called.append(True)
        return RegistryHandlerResult(private_label="unused", object_id=uuid.uuid4())

    entry = ToolDefinitionEntry(
        manifest=manifest,
        description="Return a safe summary for one bounded count.",
        argument_model=RegistryArguments,
        result_model=RegistryPublicResult,
        handler=handler,
        handler_result_model=RegistryHandlerResult,
        implementation_files=("tests/execution/test_gateway.py",),
        result_projector=lambda value: {
            "label": value["private_label"],
            "result_id": value["object_id"],
        },
    )
    register_tool_definition(entry)
    monkeypatch.setattr(settings, "tool_enabled_ids", manifest.id)
    db = SessionLocal()
    try:
        _user, _project, _conversation, run, claim, ref, context = _running_tool(
            db, tool_id=manifest.id
        )
        store = LocalArtifactStore(tmp_path / "artifact-store", uuid.uuid4())
        store.initialize()
        context.artifact_store = store
        context.workspace_store = None

        result = await ToolGateway(SessionLocal).execute_tool(
            claim=claim,
            context=context,
            logical_call_id="model:0:missing-workspace-store",
            ref=ref,
            arguments={"count": 1},
            control=InvocationControl(),
        )

        assert result.status == "failed"
        assert result.error.code == "workspace_unavailable"
        assert called == []
        assert (
            db.query(ToolAttempt)
            .join(ToolOperation)
            .filter(ToolOperation.run_id == run.id)
            .count()
            == 0
        )
    finally:
        db.close()
        unregister_tool_definition(manifest.id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_code",
    ["path_not_found", "symlink_not_allowed", "edit_conflict", "quota_exceeded"],
)
async def test_gateway_preserves_workspace_error_codes_from_local_tool(
    monkeypatch, tmp_path, error_code
):
    manifest = _registry_manifest(
        effect="mutating_local",
        enablement_requirements=("conversation_workspace",),
    )

    async def handler(_arguments, _invocation, _control):
        raise _WorkspaceTestError(error_code)

    entry = ToolDefinitionEntry(
        manifest=manifest,
        description="Return a safe summary for one bounded count.",
        argument_model=RegistryArguments,
        result_model=RegistryPublicResult,
        handler=handler,
        handler_result_model=RegistryHandlerResult,
        implementation_files=("tests/execution/test_gateway.py",),
        result_projector=lambda value: {
            "label": value["private_label"],
            "result_id": value["object_id"],
        },
        error_mapper=lambda err: (
            err.code if isinstance(err, _WorkspaceTestError) else None
        ),
        safe_failure_code="workspace_unavailable",
    )
    register_tool_definition(entry)
    monkeypatch.setattr(settings, "tool_enabled_ids", manifest.id)
    workspace_root = tmp_path / "workspaces"
    workspace_root.mkdir()
    db = SessionLocal()
    try:
        _user, _project, _conversation, _run, claim, ref, context = _running_tool(
            db, tool_id=manifest.id
        )
        context.workspace_store = ConversationWorkspaceStore(workspace_root)

        result = await ToolGateway(SessionLocal).execute_tool(
            claim=claim,
            context=context,
            logical_call_id=f"model:0:{error_code}",
            ref=ref,
            arguments={"count": 1},
            control=InvocationControl(),
        )

        assert result.status == "failed"
        assert result.error.code == error_code
    finally:
        db.close()
        unregister_tool_definition(manifest.id)


@pytest.mark.parametrize(
    "capability_id",
    [
        "workspace_read",
        "workspace_fs",
        "workspace_write_file",
        "workspace_edit_file",
    ],
)
def test_validate_workspace_result_checks_ids_size_and_conversation(
    monkeypatch, capability_id
):
    db = SessionLocal()
    try:
        user = User(
            username=f"ws_pub_{uuid.uuid4().hex[:12]}",
            email=f"ws_pub_{uuid.uuid4().hex}@example.test",
            password_hash="test-hash",
        )
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name="Workspace pub test")
        db.add(project)
        db.flush()
        conversation = Conversation(
            user_id=user.id, project_id=project.id, title="Workspace pub test"
        )
        db.add(conversation)
        db.commit()

        class _FakeDefinition:
            def validate_public_result(self, value):
                return RegistryPublicResult.model_validate_json(
                    json.dumps(value)
                ).model_dump(mode="json")

        monkeypatch.setattr(
            "src.openship.execution.publication.get_tool_definition_by_id",
            lambda _cap_id: _FakeDefinition(),
        )

        op = SimpleNamespace(
            capability_id=capability_id,
            conversation_id=conversation.id,
            project_id=project.id,
        )
        object_id = uuid.uuid4()
        validated = validate_workspace_result(
            db, op, {"label": "ok", "result_id": str(object_id)}
        )
        assert validated == {"label": "ok", "result_id": str(object_id)}

        with pytest.raises(ToolPublicationError) as unrelated:
            validate_workspace_result(
                db,
                SimpleNamespace(
                    capability_id="python_execute",
                    conversation_id=conversation.id,
                    project_id=project.id,
                ),
                {"label": "ok", "result_id": str(object_id)},
            )
        assert unrelated.value.code == "invalid_tool_output"

        with pytest.raises(ToolPublicationError) as oversized:
            validate_workspace_result(
                db, op, {"label": "x" * (16 * 1024 + 1), "result_id": str(object_id)}
            )
        assert oversized.value.code == "output_limit_exceeded"

        with pytest.raises(ToolPublicationError) as missing_conv:
            validate_workspace_result(
                db,
                SimpleNamespace(
                    capability_id=capability_id,
                    conversation_id=uuid.uuid4(),
                    project_id=project.id,
                ),
                {"label": "ok", "result_id": str(object_id)},
            )
        assert missing_conv.value.code == "invalid_tool_output"
    finally:
        db.close()


def test_validate_workspace_result_enforces_the_manifest_declared_limit(monkeypatch):
    """The publication size gate follows the manifest, not a second constant.

    Review S2: `validate_workspace_result` re-hardcoded 16 KiB while every
    other enforcement site reads the manifest's `max_model_result_bytes`.
    Moving the declared limit in the catalog must move this gate with it -
    the shared resolver in `workspace.tools` is the single source, and this
    test changes the limit and proves the enforcement follows in BOTH
    directions (a lowered limit rejects a result the old gate accepted; a
    raised limit accepts one the old gate rejected).
    """
    from src.openship.capabilities import catalog as catalog_module
    from src.openship.workspace.tools import manifest_result_limit

    real = catalog_module.list_capability_manifests()

    def with_workspace_read_limit(limit: int):
        return tuple(
            manifest.model_copy(
                update={"limits": {**manifest.limits, "max_model_result_bytes": limit}}
            )
            if manifest.id == "workspace_read"
            else manifest
            for manifest in real
        )

    assert any(manifest.id == "workspace_read" for manifest in real)

    class _FakeDefinition:
        def validate_public_result(self, value):
            return RegistryPublicResult.model_validate_json(
                json.dumps(value)
            ).model_dump(mode="json")

    db = SessionLocal()
    try:
        user = User(
            username=f"ws_limit_{uuid.uuid4().hex[:12]}",
            email=f"ws_limit_{uuid.uuid4().hex}@example.test",
            password_hash="test-hash",
        )
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name="Workspace limit test")
        db.add(project)
        db.flush()
        conversation = Conversation(
            user_id=user.id, project_id=project.id, title="Workspace limit test"
        )
        db.add(conversation)
        db.commit()

        op = SimpleNamespace(
            capability_id="workspace_read",
            conversation_id=conversation.id,
            project_id=project.id,
        )
        monkeypatch.setattr(
            "src.openship.execution.publication.get_tool_definition_by_id",
            lambda _cap_id: _FakeDefinition(),
        )

        # Lowered to 512 bytes: a ~1 KiB result - far under the hardcoded
        # 16 KiB - must now be rejected because the manifest says so.
        monkeypatch.setattr(
            catalog_module, "list_capability_manifests", lambda: with_workspace_read_limit(512)
        )
        manifest_result_limit.cache_clear()
        try:
            with pytest.raises(ToolPublicationError) as oversized:
                validate_workspace_result(
                    db,
                    op,
                    {"label": "x" * 1024, "result_id": str(uuid.uuid4())},
                )
            assert oversized.value.code == "output_limit_exceeded"
        finally:
            manifest_result_limit.cache_clear()

        # Raised to 64 KiB: a 32 KiB result - over the hardcoded 16 KiB -
        # must now validate because the manifest says so.
        monkeypatch.setattr(
            catalog_module,
            "list_capability_manifests",
            lambda: with_workspace_read_limit(64 * 1024),
        )
        manifest_result_limit.cache_clear()
        try:
            validated = validate_workspace_result(
                db, op, {"label": "y" * (32 * 1024), "result_id": str(uuid.uuid4())}
            )
            assert len(validated["label"]) == 32 * 1024
        finally:
            manifest_result_limit.cache_clear()
    finally:
        db.close()


@pytest.mark.parametrize(
    ("query", "expected_filename"),
    [
        ("Café: stars & galaxies!", "cafe_stars_galaxies.json"),
        ("🌙", "search-results.json"),
        ("é" * 300, "e" * 250 + ".json"),
    ],
)
@pytest.mark.asyncio
async def test_gateway_dispatches_once_and_publishes_artifact_result_event_atomically(
    monkeypatch, tmp_path, query, expected_filename
):
    monkeypatch.setattr(settings, "tool_enabled_ids", "brave_web_search")
    db = SessionLocal()
    _user, _project, conversation, run, claim, ref, context = _running_tool(db)
    store = LocalArtifactStore(tmp_path / "artifact-store", uuid.uuid4())
    store.initialize()
    context.artifact_store = store
    calls = []

    async def search(arguments, invocation, control):
        calls.append((arguments, invocation, control))
        return _observation(ref, arguments.query)

    monkeypatch.setitem(
        TOOL_HANDLER_OVERRIDES,
        "brave_web_search",
        search,
    )
    gateway = ToolGateway(SessionLocal)

    result = await gateway.execute_tool(
        claim=claim,
        context=context,
        logical_call_id="manual:0",
        ref=ref,
        arguments={"query": query, "max_results": 2},
        control=InvocationControl(),
    )

    assert result.status == "succeeded"
    assert len(calls) == 1
    assert result.result["tool"]["id"] == "brave_web_search"
    assert len(result.artifacts) == 1
    assert result.result["artifact"]["id"] == str(result.artifacts[0].id)
    operation = db.query(ToolOperation).filter(ToolOperation.run_id == run.id).one()
    attempt = (
        db.query(ToolAttempt).filter(ToolAttempt.operation_id == operation.id).one()
    )
    artifact = db.query(Artifact).filter_by(id=result.artifacts[0].id).one()
    assert operation.status == "succeeded"
    assert operation.error_code is None
    assert json.loads(operation.output_artifact_ids) == [str(artifact.id)]
    assert attempt.outcome == "succeeded"
    assert attempt.request_digest == operation.arguments_digest
    assert attempt.response_digest == artifact.sha256
    assert artifact.status == "ready"
    assert artifact.originating_run_id == run.id
    assert artifact.originating_operation_id == operation.id
    assert artifact.source == "tool"
    assert artifact.display_name == expected_filename
    with store.open_verified(artifact) as content:
        snapshot = content.read()
    assert hashlib.sha256(snapshot).hexdigest() == artifact.sha256
    assert json.loads(snapshot)["query"] == query
    assert [
        event.type
        for event in db.query(Event)
        .filter(Event.run_id == run.id)
        .order_by(Event.sequence)
    ] == [
        "tool.requested",
        "tool.started",
        "artifact.created",
        "tool.completed",
    ]
    assert (
        db.query(Outbox).filter(Outbox.conversation_id == conversation.id).count() == 4
    )
    for event in db.query(Event).filter(Event.run_id == run.id):
        assert query not in event.payload
        assert "test-key" not in event.payload
    db.close()


@pytest.mark.asyncio
async def test_connector_revoked_after_dispatch_cannot_publish_result(
    monkeypatch, tmp_path
):
    encryption_file = tmp_path / "gateway-encryption.json"
    hmac_file = tmp_path / "gateway-hmac.json"
    for path, key in ((encryption_file, b"e" * 32), (hmac_file, b"h" * 32)):
        path.write_text(
            json.dumps(
                {
                    "active_key_id": "gateway-managed-v1",
                    "keys": {
                        "gateway-managed-v1": base64.b64encode(key).decode("ascii")
                    },
                }
            ),
            encoding="utf-8",
        )
        path.chmod(0o600)
    monkeypatch.setattr(settings, "connector_installation_id", uuid.uuid4())
    monkeypatch.setattr(settings, "connector_encryption_key_file", encryption_file)
    monkeypatch.setattr(settings, "connector_idempotency_hmac_key_file", hmac_file)
    monkeypatch.setattr(settings, "tool_enabled_ids", "brave_web_search")

    manifest = next(
        item for item in list_capability_manifests() if item.id == "brave_web_search"
    )
    ref = CapabilityRef(
        id=manifest.id,
        version=manifest.version,
        manifest_digest=manifest.manifest_digest,
    )
    db = SessionLocal()
    user = User(
        username=f"gateway-managed-{uuid.uuid4().hex[:12]}",
        email=f"gateway-managed-{uuid.uuid4().hex}@example.test",
        password_hash="test-hash",
    )
    db.add(user)
    db.flush()
    project = Project(owner_user_id=user.id, name="Managed gateway")
    db.add(project)
    db.flush()
    conversation = Conversation(
        user_id=user.id, project_id=project.id, title="Managed gateway"
    )
    db.add(conversation)
    db.flush()
    monkeypatch.setattr(settings, "connector_operator_username", user.username)
    connector = create_connector(
        db,
        actor=user,
        visibility="global",
        project_id=None,
        kind="brave",
        name="Managed Brave",
        configuration_raw={"schema_version": 1, "kind": "brave"},
        api_key=MANAGED_API_KEY,
    )
    connector_id = uuid.UUID(connector["id"])
    revision = (
        db.query(ConnectorRevision)
        .filter(ConnectorRevision.connector_id == connector_id)
        .one()
    )
    connector_ref = ConnectorRef(
        id=connector_id,
        kind="brave",
        configuration_revision=revision.revision,
        visibility="global",
        credential_version_id=revision.credential_version_id,
    )
    execution = ExecutionConfigV2(
        graph_kind="tool",
        graph_version=2,
        allowed_capabilities=(ref,),
        connector_refs=(connector_ref,),
    )
    run = Run(
        conversation_id=conversation.id,
        project_id=project.id,
        client_request_id=str(uuid.uuid4()),
        status="running",
        kind="tool",
        graph_version=2,
        fence=1,
        execution_configuration=execution.model_dump_json(),
    )
    db.add(run)
    db.flush()
    job = RunJob(
        run_id=run.id,
        fence=1,
        owner_id="managed-gateway-worker",
        lease_until=datetime.now(UTC) + timedelta(minutes=1),
    )
    db.add(job)
    db.commit()
    claim = Claim(
        run_id=run.id,
        fence=1,
        lease_until=job.lease_until,
        worker_id=job.owner_id,
        user_id=user.id,
    )
    context = ToolInvocationContext(
        authorization=AuthorizationContext(
            principal_id=user.id,
            project_id=project.id,
            conversation_id=conversation.id,
            action="execute_tool",
            target_id=str(run.id),
        ),
        execution=execution,
        credential_resolver=lambda _name: pytest.fail(
            "managed Connector key must not use the operator resolver"
        ),
    )
    store = LocalArtifactStore(tmp_path / "managed-store", uuid.uuid4())
    store.initialize()
    context.artifact_store = store

    dispatch_trace = []

    async def revoke_after_acquisition(arguments, invocation, _control):
        try:
            acquired = invocation.credential_resolver("BRAVE_SEARCH_API_KEY")
        except Exception as failure:
            dispatch_trace.append(
                (
                    "acquire_failed",
                    type(failure).__name__,
                    getattr(failure, "code", None),
                )
            )
            raise
        dispatch_trace.append(("acquired", acquired == MANAGED_API_KEY))
        assert acquired == MANAGED_API_KEY
        with SessionLocal() as revoke_db:
            row = revoke_db.query(Connector).filter(Connector.id == connector_id).one()
            row.revoked_at = datetime.now(UTC)
            revoke_db.commit()
        return _observation(ref, arguments.query)

    monkeypatch.setitem(
        TOOL_HANDLER_OVERRIDES, "brave_web_search", revoke_after_acquisition
    )
    result = await ToolGateway(SessionLocal).execute_tool(
        claim=claim,
        context=context,
        logical_call_id="manual:0",
        ref=ref,
        arguments={"query": "late revoke", "max_results": 2},
        control=InvocationControl(),
    )

    db.expire_all()
    operation = db.query(ToolOperation).filter(ToolOperation.run_id == run.id).one()
    artifact = (
        db.query(Artifact)
        .filter(Artifact.originating_operation_id == operation.id)
        .one()
    )
    assert result.status == "failed"
    assert dispatch_trace == [("acquired", True)]
    assert result.error.code == "connector_revoked"
    assert operation.status == "failed"
    assert artifact.status == "deleted"
    assert (
        db.query(Event)
        .filter(Event.run_id == run.id, Event.type == "tool.completed")
        .count()
        == 0
    )
    events = db.query(Event).filter(Event.run_id == run.id).all()
    outbox_rows = db.query(Outbox).filter(Outbox.conversation_id == conversation.id).all()
    public_projection = project_operation(db, operation).model_dump_json()
    durable_surfaces = [
        *(str(getattr(run, column.name)) for column in Run.__table__.columns),
        *(str(getattr(operation, column.name)) for column in ToolOperation.__table__.columns),
        *(event.payload for event in events),
        *(row.payload for row in outbox_rows),
        public_projection,
    ]
    assert all(MANAGED_API_KEY not in surface for surface in durable_surfaces)
    db.close()


@pytest.mark.asyncio
async def test_completed_logical_call_replay_returns_recorded_result_without_dispatch(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(settings, "tool_enabled_ids", "brave_web_search")
    db = SessionLocal()
    _user, _project, _conversation, _run, claim, ref, context = _running_tool(db)
    context.artifact_store = LocalArtifactStore(tmp_path / "store", uuid.uuid4())
    context.artifact_store.initialize()
    calls = []

    async def search(arguments, _invocation, _control):
        calls.append(arguments.query)
        return _observation(ref, arguments.query)

    monkeypatch.setitem(TOOL_HANDLER_OVERRIDES, "brave_web_search", search)
    gateway = ToolGateway(SessionLocal)
    command = {
        "claim": claim,
        "context": context,
        "logical_call_id": "manual:0",
        "ref": ref,
        "arguments": {"query": "gateway test", "max_results": 2},
        "control": InvocationControl(),
    }

    first = await gateway.execute_tool(**command)
    replay = await gateway.execute_tool(**command)

    assert first == replay
    assert calls == ["gateway test"]
    db.close()


@pytest.mark.asyncio
async def test_uncertain_provider_timeout_is_recorded_and_never_retried(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(settings, "tool_enabled_ids", "brave_web_search")
    db = SessionLocal()
    _user, _project, _conversation, run, claim, ref, context = _running_tool(db)
    context.artifact_store = LocalArtifactStore(tmp_path / "store", uuid.uuid4())
    context.artifact_store.initialize()
    calls = []

    async def search(_arguments, _invocation, _control):
        calls.append("sent")
        raise SearchToolError("provider_timeout")

    monkeypatch.setitem(TOOL_HANDLER_OVERRIDES, "brave_web_search", search)
    gateway = ToolGateway(SessionLocal)
    command = {
        "claim": claim,
        "context": context,
        "logical_call_id": "manual:0",
        "ref": ref,
        "arguments": {"query": "gateway test", "max_results": 2},
        "control": InvocationControl(),
    }

    failed = await gateway.execute_tool(**command)
    replay = await gateway.execute_tool(**command)

    assert failed.status == "failed"
    assert failed.error.code == "provider_timeout"
    assert replay == failed
    assert calls == ["sent"]
    assert (
        db.query(ToolAttempt)
        .join(ToolOperation)
        .filter(ToolOperation.run_id == run.id)
        .count()
        == 1
    )
    assert (
        db.query(ToolOperation).filter(ToolOperation.run_id == run.id).one().status
        == "failed"
    )
    db.close()


@pytest.mark.asyncio
async def test_stale_fence_during_file_publication_cannot_mark_output_ready(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(settings, "tool_enabled_ids", "brave_web_search")
    db = SessionLocal()
    _user, _project, _conversation, run, claim, ref, context = _running_tool(db)
    store = LocalArtifactStore(tmp_path / "store", uuid.uuid4())
    store.initialize()
    context.artifact_store = store
    calls = []
    publish_file = store.publish_file

    async def search(arguments, _invocation, _control):
        calls.append(arguments.query)

        return _observation(ref, arguments.query)

    def publish_then_replace_owner(staged, relative_key):
        publish_file(staged, relative_key)
        changed = SessionLocal()
        try:
            stale_run = changed.query(Run).filter(Run.id == run.id).one()
            stale_job = changed.query(RunJob).filter(RunJob.run_id == run.id).one()
            stale_run.fence = claim.fence + 1
            stale_job.fence = claim.fence + 1
            stale_job.owner_id = "replacement-worker"
            stale_job.lease_until = datetime.now(UTC) + timedelta(minutes=1)
            changed.commit()
        finally:
            changed.close()

    monkeypatch.setattr(store, "publish_file", publish_then_replace_owner)

    monkeypatch.setitem(TOOL_HANDLER_OVERRIDES, "brave_web_search", search)
    gateway = ToolGateway(SessionLocal)
    command = {
        "claim": claim,
        "context": context,
        "logical_call_id": "manual:0",
        "ref": ref,
        "arguments": {"query": "gateway test", "max_results": 2},
        "control": InvocationControl(),
    }

    result = await gateway.execute_tool(**command)

    db.expire_all()
    operation = db.query(ToolOperation).filter(ToolOperation.run_id == run.id).one()
    artifact = (
        db.query(Artifact)
        .filter(Artifact.originating_operation_id == operation.id)
        .one()
    )
    assert result.status == "interrupted"
    assert operation.status == "running"
    assert artifact.status == "staging"
    assert operation.output_artifact_ids == "[]"
    assert not (store.root / artifact.relative_storage_key).exists()
    assert (
        db.query(Event)
        .filter(Event.run_id == run.id, Event.type == "tool.completed")
        .count()
        == 0
    )
    assert calls == ["gateway test"]

    with pytest.raises(HTTPException):
        await gateway.execute_tool(**command)
    assert calls == ["gateway test"]
    db.query(ExecutionSlot).filter(ExecutionSlot.run_id == run.id).delete(
        synchronize_session=False
    )
    db.commit()
    db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("commit_applied", [False, True])
async def test_uncertain_publication_commit_keeps_only_unready_hidden_output(
    monkeypatch, tmp_path, commit_applied
):
    monkeypatch.setattr(settings, "tool_enabled_ids", "brave_web_search")
    db = SessionLocal()
    _user, _project, _conversation, run, claim, ref, context = _running_tool(db)
    store = LocalArtifactStore(tmp_path / "store", uuid.uuid4())
    store.initialize()
    context.artifact_store = store
    calls = []

    async def search(arguments, _invocation, _control):
        calls.append(arguments.query)
        return _observation(ref, arguments.query)

    monkeypatch.setitem(TOOL_HANDLER_OVERRIDES, "brave_web_search", search)
    original_commit = Session.commit
    commit_count = 0

    def fail_before_fourth_commit(session):
        nonlocal commit_count
        commit_count += 1
        if commit_count == 4:
            if commit_applied:
                original_commit(session)
            raise RuntimeError("simulated lost commit acknowledgement")
        return original_commit(session)

    monkeypatch.setattr(Session, "commit", fail_before_fourth_commit)
    gateway = ToolGateway(SessionLocal)
    command = {
        "claim": claim,
        "context": context,
        "logical_call_id": "manual:0",
        "ref": ref,
        "arguments": {"query": "gateway test", "max_results": 2},
        "control": InvocationControl(),
    }

    result = await gateway.execute_tool(**command)

    db.expire_all()
    operation = db.query(ToolOperation).filter(ToolOperation.run_id == run.id).one()
    artifact = (
        db.query(Artifact)
        .filter(Artifact.originating_operation_id == operation.id)
        .one()
    )
    assert (store.root / artifact.relative_storage_key).is_file()
    assert calls == ["gateway test"]

    if commit_applied:
        assert result.status == "succeeded"
        assert operation.status == "succeeded"
        assert artifact.status == "ready"
        assert (
            db.query(Event)
            .filter(Event.run_id == run.id, Event.type == "tool.completed")
            .count()
            == 1
        )
        assert await gateway.execute_tool(**command) == result
    else:
        assert result.status == "interrupted"
        assert operation.status == "running"
        assert artifact.status == "staging"
        assert (
            db.query(Event)
            .filter(Event.run_id == run.id, Event.type == "tool.completed")
            .count()
            == 0
        )
        with pytest.raises(HTTPException):
            await gateway.execute_tool(**command)
        db.query(ExecutionSlot).filter(ExecutionSlot.run_id == run.id).delete(
            synchronize_session=False
        )
        db.commit()
    assert calls == ["gateway test"]
    db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["authority", "disabled", "digest", "arguments"])
async def test_invalid_admission_never_dispatches_or_reserves_artifacts(
    monkeypatch, tmp_path, invalid
):
    monkeypatch.setattr(settings, "tool_enabled_ids", "brave_web_search")
    db = SessionLocal()
    _user, _project, _conversation, run, claim, ref, context = _running_tool(db)
    context.artifact_store = LocalArtifactStore(tmp_path / "store", uuid.uuid4())
    context.artifact_store.initialize()
    if invalid == "authority":
        context.authorization = AuthorizationContext(
            principal_id=uuid.uuid4(),
            project_id=context.authorization.project_id,
            conversation_id=context.authorization.conversation_id,
            action="execute_tool",
            target_id=str(run.id),
        )
    elif invalid == "disabled":
        monkeypatch.setattr(settings, "tool_enabled_ids", "")
    elif invalid == "digest":
        ref = CapabilityRef(id=ref.id, version=ref.version, manifest_digest="0" * 64)
    arguments = (
        {"query": "bad\nquery", "max_results": 2}
        if invalid == "arguments"
        else {"query": "gateway test", "max_results": 2}
    )
    called = []

    async def search(*_args):
        called.append(True)
        return _observation(ref)

    monkeypatch.setitem(TOOL_HANDLER_OVERRIDES, "brave_web_search", search)
    gateway = ToolGateway(SessionLocal)

    with pytest.raises(HTTPException):
        await gateway.execute_tool(
            claim=claim,
            context=context,
            logical_call_id="manual:0",
            ref=ref,
            arguments=arguments,
            control=InvocationControl(),
        )

    assert called == []
    assert db.query(ToolOperation).filter(ToolOperation.run_id == run.id).count() == 0
    assert (
        db.query(ToolAttempt)
        .join(ToolOperation)
        .filter(ToolOperation.run_id == run.id)
        .count()
        == 0
    )
    assert db.query(ExecutionSlot).filter(ExecutionSlot.run_id == run.id).count() == 0
    db.close()


@pytest.mark.asyncio
async def test_missing_credential_fails_before_attempt_or_provider_dispatch(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(settings, "tool_enabled_ids", "brave_web_search")
    db = SessionLocal()
    _user, _project, _conversation, run, claim, ref, context = _running_tool(db)
    context.artifact_store = LocalArtifactStore(tmp_path / "store", uuid.uuid4())
    context.artifact_store.initialize()
    context.credential_resolver = lambda _name: None
    called = []

    async def search(*_args):
        called.append(True)
        return _observation(ref)

    monkeypatch.setitem(TOOL_HANDLER_OVERRIDES, "brave_web_search", search)

    result = await ToolGateway(SessionLocal).execute_tool(
        claim=claim,
        context=context,
        logical_call_id="manual:0",
        ref=ref,
        arguments={"query": "gateway test", "max_results": 2},
        control=InvocationControl(),
    )

    assert result.status == "failed"
    assert result.error.code == "missing_credentials"
    assert called == []
    assert (
        db.query(ToolAttempt)
        .join(ToolOperation)
        .filter(ToolOperation.run_id == run.id)
        .count()
        == 0
    )
    db.close()


@pytest.mark.asyncio
async def test_capacity_wait_is_not_a_provider_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "tool_enabled_ids", "brave_web_search")
    monkeypatch.setattr(settings, "tool_concurrency", 1)
    db = SessionLocal()
    db.query(ExecutionSlot).delete(synchronize_session=False)
    db.commit()
    _user_a, _project_a, _conversation_a, _run_a, claim_a, ref_a, context_a = (
        _running_tool(db)
    )
    _user, _project, _conversation, run, claim, ref, context = _running_tool(
        db, worker_id="gateway-busy"
    )
    # A separate running operation owns the only shared slot.
    blocker = admit_operation(
        db,
        claim_a,
        context_a.authorization,
        "blocker",
        ref_a,
        {"query": "holding slot", "max_results": 1},
        (),
    )
    slot = acquire_execution_slot(db, claim_a, blocker.id)
    assert slot is not None
    db.commit()
    context.artifact_store = LocalArtifactStore(tmp_path / "store", uuid.uuid4())
    context.artifact_store.initialize()
    called = []

    async def search(*_args):
        called.append(True)
        return _observation(ref)

    monkeypatch.setitem(TOOL_HANDLER_OVERRIDES, "brave_web_search", search)

    result = await ToolGateway(SessionLocal, capacity_poll_interval=0.005).execute_tool(
        claim=claim,
        context=context,
        logical_call_id="manual:0",
        ref=ref,
        arguments={"query": "gateway test", "max_results": 2},
        control=InvocationControl(deadline=time.monotonic() + 0.03),
    )

    assert result.status == "failed"
    assert result.error.code == "capacity_timeout"
    assert called == []
    operation = db.query(ToolOperation).filter(ToolOperation.run_id == run.id).one()
    assert operation.status == "failed"
    assert (
        db.query(ToolAttempt).filter(ToolAttempt.operation_id == operation.id).count()
        == 0
    )
    assert (
        db.query(ExecutionSlot).filter(ExecutionSlot.id == slot.id).one().operation_id
        == blocker.id
    )
    assert release_execution_slot(db, claim_a, slot.id)
    db.commit()
    db.close()


@pytest.mark.asyncio
async def test_capacity_wait_retries_after_shared_slot_is_released(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(settings, "tool_enabled_ids", "brave_web_search")
    monkeypatch.setattr(settings, "tool_concurrency", 1)
    db = SessionLocal()
    db.query(ExecutionSlot).delete(synchronize_session=False)
    db.commit()
    _user_a, _project_a, _conversation_a, _run_a, claim_a, ref_a, context_a = (
        _running_tool(db)
    )
    _user, _project, _conversation, run, claim, ref, context = _running_tool(
        db, worker_id="gateway-waiter"
    )
    blocker = admit_operation(
        db,
        claim_a,
        context_a.authorization,
        "blocker",
        ref_a,
        {"query": "holding slot", "max_results": 1},
        (),
    )
    slot = acquire_execution_slot(db, claim_a, blocker.id)
    assert slot is not None
    db.commit()
    context.artifact_store = LocalArtifactStore(tmp_path / "store", uuid.uuid4())
    context.artifact_store.initialize()
    called = []

    async def search(arguments, _invocation, _control):
        called.append(arguments.query)
        return _observation(ref, arguments.query)

    async def release_then_yield(_delay):
        release_db = SessionLocal()
        try:
            assert release_execution_slot(release_db, claim_a, slot.id)
            release_db.commit()
        finally:
            release_db.close()

    monkeypatch.setitem(TOOL_HANDLER_OVERRIDES, "brave_web_search", search)
    result = await ToolGateway(
        SessionLocal, capacity_poll_interval=0.005, sleep=release_then_yield
    ).execute_tool(
        claim=claim,
        context=context,
        logical_call_id="manual:0",
        ref=ref,
        arguments={"query": "gateway test", "max_results": 2},
        # The retry margin is wall-clock sensitive: the slot release lands
        # through a DB commit and the waiter re-polls at 5 ms, so a lane run
        # under heavy 8-way shard contention needs more than the original 1 s
        # to observe the release deterministically. The tested property is
        # retry-after-release -> success, not the deadline magnitude.
        control=InvocationControl(deadline=time.monotonic() + 3),
    )

    assert result.status == "succeeded"
    assert called == ["gateway test"]
    operation = db.query(ToolOperation).filter(ToolOperation.run_id == run.id).one()
    assert operation.status == "succeeded"
    db.close()


@pytest.mark.asyncio
async def test_chat_run_cannot_admit_a_model_free_tool_call(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "tool_enabled_ids", "brave_web_search")
    db = SessionLocal()
    _user, _project, _conversation, run, claim, ref, context = _running_tool(db)
    run.kind = "chat"
    db.commit()
    context.artifact_store = LocalArtifactStore(tmp_path / "store", uuid.uuid4())
    context.artifact_store.initialize()
    called = []

    async def search(*_args):
        called.append(True)
        return _observation(ref)

    monkeypatch.setitem(TOOL_HANDLER_OVERRIDES, "brave_web_search", search)

    with pytest.raises(HTTPException):
        await ToolGateway(SessionLocal).execute_tool(
            claim=claim,
            context=context,
            logical_call_id="manual:0",
            ref=ref,
            arguments={"query": "gateway test", "max_results": 2},
            control=InvocationControl(),
        )

    assert called == []
    assert db.query(ToolOperation).filter(ToolOperation.run_id == run.id).count() == 0
    db.close()


@pytest.mark.asyncio
async def test_pinned_non_tool_graph_is_rejected_before_operation_or_attempt(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(settings, "tool_enabled_ids", "brave_web_search")
    db = SessionLocal()
    _user, _project, _conversation, run, claim, ref, context = _running_tool(db)
    mismatched = context.execution.model_copy(update={"graph_kind": "chat"})
    run.execution_configuration = mismatched.model_dump_json()
    db.commit()
    context.artifact_store = LocalArtifactStore(tmp_path / "store", uuid.uuid4())
    context.artifact_store.initialize()
    called = []

    async def search(*_args):
        called.append(True)
        return _observation(ref)

    monkeypatch.setitem(TOOL_HANDLER_OVERRIDES, "brave_web_search", search)

    with pytest.raises(HTTPException) as refused:
        await ToolGateway(SessionLocal).execute_tool(
            claim=claim,
            context=context,
            logical_call_id="manual:0",
            ref=ref,
            arguments={"query": "gateway test", "max_results": 2},
            control=InvocationControl(),
        )

    assert refused.value.status_code == 403
    assert called == []
    assert db.query(ToolOperation).filter(ToolOperation.run_id == run.id).count() == 0
    db.close()


def test_completed_legacy_metadata_result_remains_renderable_after_direct_v2():
    db = SessionLocal()
    artifact = ArtifactRef(
        id=uuid.uuid4(),
        sha256="a" * 64,
        size_bytes=32,
        media_type="application/json",
    )
    legacy_result = {
        "operation_id": str(uuid.uuid4()),
        "resource_id": str(uuid.uuid4()),
        "resource_binding_id": str(uuid.uuid4()),
        "binding_revision": 2,
        "account_id": "123456789012",
        "region": "us-east-1",
        "bucket_name": "legacy-demo-bucket",
        "versioning_status": "enabled",
        "mfa_delete_status": "disabled",
        "request_count": 4,
        "retrieved_at": datetime.now(UTC).isoformat(),
        "artifact": artifact.model_dump(mode="json"),
    }
    operation = SimpleNamespace(
        id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        conversation_id=uuid.uuid4(),
        principal_id=uuid.uuid4(),
        logical_call_id="manual:legacy-metadata",
        capability_id="aws_s3_bucket_metadata",
        capability_version="1.0.0",
        manifest_digest="b" * 64,
        status="succeeded",
        error_code=None,
        result_json=json.dumps(legacy_result),
        output_artifact_ids="[]",
        arguments_json=json.dumps({"resource_binding_id": str(uuid.uuid4())}),
        created_at=None,
        updated_at=None,
        finished_at=None,
    )

    try:
        projection = project_operation(db, operation)
        assert projection.status == "succeeded"
        assert projection.result["resource_id"] == legacy_result["resource_id"]
        assert projection.result["resource_binding_id"] == legacy_result[
            "resource_binding_id"
        ]
        assert projection.result["artifact"] == legacy_result["artifact"]
    finally:
        db.close()


@pytest.mark.asyncio
async def test_gateway_dispatches_mutating_local_tool_with_verified_workspace_store(
    monkeypatch, tmp_path
):
    manifest = _registry_manifest(
        effect="mutating_local",
        enablement_requirements=("conversation_workspace",),
    )
    object_id = uuid.uuid4()
    seen_workspace_stores = []

    async def handler(arguments, invocation, _control):
        seen_workspace_stores.append(invocation.workspace_store)
        return RegistryHandlerResult(
            private_label=f"mutated-{arguments.count}", object_id=object_id
        )

    entry = ToolDefinitionEntry(
        manifest=manifest,
        description="Return a safe summary for one bounded count.",
        argument_model=RegistryArguments,
        result_model=RegistryPublicResult,
        handler=handler,
        handler_result_model=RegistryHandlerResult,
        implementation_files=("tests/execution/test_gateway.py",),
        result_projector=lambda value: {
            "label": value["private_label"],
            "result_id": value["object_id"],
        },
    )
    register_tool_definition(entry)
    monkeypatch.setattr(settings, "tool_enabled_ids", manifest.id)
    workspace_root = tmp_path / "workspaces"
    workspace_root.mkdir()
    workspace_store = ConversationWorkspaceStore(workspace_root)
    db = SessionLocal()
    try:
        _user, _project, _conversation, _run, claim, ref, context = _running_tool(
            db, tool_id=manifest.id
        )
        context.workspace_store = workspace_store
        context.credential_resolver = lambda _name: pytest.fail(
            "mutating_local workspace tools must not resolve provider credentials"
        )

        result = await ToolGateway(SessionLocal).execute_tool(
            claim=claim,
            context=context,
            logical_call_id="model:0:mutating-local",
            ref=ref,
            arguments={"count": 1},
            control=InvocationControl(),
        )

        assert result.status == "succeeded", result.error
        assert result.artifacts == ()
        assert result.result == {"label": "mutated-1", "result_id": str(object_id)}
        assert seen_workspace_stores == [workspace_store]
    finally:
        db.close()
        unregister_tool_definition(manifest.id)


def _instrument_publication_paths(monkeypatch):
    """Record which gateway publication path serves a call."""
    local_calls: list[dict] = []
    python_failure_calls: list[tuple] = []
    real_local = ToolGateway._publish_local
    real_python_failure = ToolGateway._publish_python_failure

    def _local(self, **kwargs):
        local_calls.append(kwargs)
        return real_local(self, **kwargs)

    def _python_failure(self, *args, **kwargs):
        python_failure_calls.append((args, kwargs))
        return real_python_failure(self, *args, **kwargs)

    monkeypatch.setattr(ToolGateway, "_publish_local", _local)
    monkeypatch.setattr(ToolGateway, "_publish_python_failure", _python_failure)
    return local_calls, python_failure_calls


def _python_failure_entry(manifest, failures):
    from src.openship.sandboxes.reports import (
        DiagnosticSummaryV1,
        PythonExecutionReportV1,
        PythonProcessObservationV1,
        PythonToolFailure,
    )

    async def handler(_arguments, _invocation, _control):
        failures.append(True)
        raise PythonToolFailure(
            report=PythonExecutionReportV1(
                operation_id=uuid.uuid4(),
                run_id=uuid.uuid4(),
                source_artifact_id=uuid.uuid4(),
                source_digest="b" * 64,
                outcome="python_exception",
                completion_observed=True,
                exit_code=1,
                diagnostics=DiagnosticSummaryV1(
                    stderr="ValueError: bad column",
                    exception_type="ValueError",
                    exception_message="bad column",
                ),
            ),
            observation=PythonProcessObservationV1(
                completion_observed=True,
                dispatch_possible=True,
                exit_code=1,
                stderr="ValueError: bad column",
            ),
        )

    return ToolDefinitionEntry(
        manifest=manifest,
        description=manifest.description,
        argument_model=RegistryArguments,
        result_model=RegistryPublicResult,
        handler=handler,
        handler_result_model=RegistryHandlerResult,
        implementation_files=("tests/execution/test_gateway.py",),
        profile_requirement=ProfileRequirement(required=True),
    )


@pytest.mark.asyncio
async def test_gateway_serves_local_effect_profile_backed_capability_on_the_dispatch_branch(
    monkeypatch, tmp_path
):
    """Review C4 / plan Task 21: ``effect`` no longer selects the serving branch.

    A capability that declares ``effect="mutating_local"`` AND needs a sandbox
    profile is served by the dispatch branch, which owns the ``PythonToolFailure``
    -> typed Python report mapping (the ``PythonObservation`` publication path).
    Keyed on the effect label, the same call fell into the in-process local
    branch, whose generic ``map_error`` escape has no python report mapping.
    """
    manifest = _registry_manifest(effect="mutating_local")
    failures: list[bool] = []
    entry = _python_failure_entry(manifest, failures)
    register_tool_definition(entry)
    local_calls, python_failure_calls = _instrument_publication_paths(monkeypatch)
    assert entry.dispatch_surface == "dispatch"
    monkeypatch.setattr(settings, "tool_enabled_ids", manifest.id)
    context_store = LocalArtifactStore(tmp_path / "store", uuid.uuid4())
    context_store.initialize()
    db = SessionLocal()
    try:
        _user, _project, _conversation, _run, claim, ref, context = _running_tool(
            db, tool_id=manifest.id
        )
        context.artifact_store = context_store
        result = await ToolGateway(SessionLocal).execute_tool(
            claim=claim,
            context=context,
            logical_call_id="model:0:sandboxed-local-effect",
            ref=ref,
            arguments={"count": 1},
            control=InvocationControl(),
        )
        assert failures == [True]
        assert len(python_failure_calls) == 1, (
            "the dispatch branch's PythonToolFailure mapping must serve the call"
        )
        assert local_calls == [], "the in-process local path must not serve it"
        assert result.status == "failed"
    finally:
        db.close()
        unregister_tool_definition(manifest.id)


@pytest.mark.asyncio
async def test_gateway_serves_local_effect_capability_without_profile_on_the_local_path(
    monkeypatch, tmp_path
):
    """Review C4 / plan Task 21: the surface, not the label, decides the branch.

    The workspace family's shape - ``effect="mutating_local"`` with no sandbox
    profile requirement - keeps the in-process local publication path:
    ``_publish_local`` serves it, no artifact is published, and the dispatch
    branch's python mapping is never reached.
    """
    manifest = _registry_manifest(
        effect="mutating_local",
        enablement_requirements=("conversation_workspace",),
    )
    object_id = uuid.uuid4()

    async def handler(arguments, _invocation, _control):
        return RegistryHandlerResult(
            private_label=f"local-{arguments.count}", object_id=object_id
        )

    entry = ToolDefinitionEntry(
        manifest=manifest,
        description=manifest.description,
        argument_model=RegistryArguments,
        result_model=RegistryPublicResult,
        handler=handler,
        handler_result_model=RegistryHandlerResult,
        implementation_files=("tests/execution/test_gateway.py",),
        result_projector=lambda value: {
            "label": value["private_label"],
            "result_id": value["object_id"],
        },
    )
    register_tool_definition(entry)
    local_calls, python_failure_calls = _instrument_publication_paths(monkeypatch)
    assert entry.dispatch_surface == "local"
    monkeypatch.setattr(settings, "tool_enabled_ids", manifest.id)
    workspace_root = tmp_path / "workspaces"
    workspace_root.mkdir()
    db = SessionLocal()
    try:
        _user, _project, _conversation, _run, claim, ref, context = _running_tool(
            db, tool_id=manifest.id
        )
        context.workspace_store = ConversationWorkspaceStore(workspace_root)
        result = await ToolGateway(SessionLocal).execute_tool(
            claim=claim,
            context=context,
            logical_call_id="model:0:local-surface",
            ref=ref,
            arguments={"count": 1},
            control=InvocationControl(),
        )
        assert result.status == "succeeded", result.error
        assert len(local_calls) == 1, "the local publication path must serve it"
        assert python_failure_calls == []
        assert result.artifacts == ()
        assert result.result == {"label": "local-1", "result_id": str(object_id)}
    finally:
        db.close()
        unregister_tool_definition(manifest.id)


@pytest.mark.asyncio
async def test_gateway_fails_before_dispatch_when_workspace_store_unverified(
    monkeypatch, tmp_path
):
    manifest = _registry_manifest(
        effect="mutating_local",
        enablement_requirements=("conversation_workspace",),
    )
    called = []

    async def handler(_arguments, _invocation, _control):
        called.append(True)
        return RegistryHandlerResult(private_label="unused", object_id=uuid.uuid4())

    entry = ToolDefinitionEntry(
        manifest=manifest,
        description="Return a safe summary for one bounded count.",
        argument_model=RegistryArguments,
        result_model=RegistryPublicResult,
        handler=handler,
        handler_result_model=RegistryHandlerResult,
        implementation_files=("tests/execution/test_gateway.py",),
        result_projector=lambda value: {
            "label": value["private_label"],
            "result_id": value["object_id"],
        },
    )
    register_tool_definition(entry)
    monkeypatch.setattr(settings, "tool_enabled_ids", manifest.id)
    db = SessionLocal()
    try:
        _user, _project, _conversation, run, claim, ref, context = _running_tool(
            db, tool_id=manifest.id
        )
        context.workspace_store = ConversationWorkspaceStore(
            tmp_path / "missing-workspace-root"
        )

        result = await ToolGateway(SessionLocal).execute_tool(
            claim=claim,
            context=context,
            logical_call_id="model:0:missing-ws",
            ref=ref,
            arguments={"count": 1},
            control=InvocationControl(),
        )

        assert result.status == "failed"
        assert result.error.code == "workspace_unavailable"
        assert called == []
        assert (
            db.query(ToolAttempt)
            .join(ToolOperation)
            .filter(ToolOperation.run_id == run.id)
            .count()
            == 0
        )
    finally:
        db.close()
        unregister_tool_definition(manifest.id)


@pytest.mark.asyncio
async def test_gateway_skips_workspace_store_verification_when_not_required(
    monkeypatch, tmp_path
):
    manifest = _registry_manifest(effect="mutating_local", enablement_requirements=())
    object_id = uuid.uuid4()

    async def handler(arguments, _invocation, _control):
        return RegistryHandlerResult(
            private_label=f"local-{arguments.count}", object_id=object_id
        )

    entry = ToolDefinitionEntry(
        manifest=manifest,
        description="Return a safe summary for one bounded count.",
        argument_model=RegistryArguments,
        result_model=RegistryPublicResult,
        handler=handler,
        handler_result_model=RegistryHandlerResult,
        implementation_files=("tests/execution/test_gateway.py",),
        result_projector=lambda value: {
            "label": value["private_label"],
            "result_id": value["object_id"],
        },
    )
    register_tool_definition(entry)
    monkeypatch.setattr(settings, "tool_enabled_ids", manifest.id)
    db = SessionLocal()
    try:
        _user, _project, _conversation, _run, claim, ref, context = _running_tool(
            db, tool_id=manifest.id
        )
        context.workspace_store = ConversationWorkspaceStore(
            tmp_path / "unneeded-workspace-root"
        )

        result = await ToolGateway(SessionLocal).execute_tool(
            claim=claim,
            context=context,
            logical_call_id="model:0:no-ws-req",
            ref=ref,
            arguments={"count": 3},
            control=InvocationControl(),
        )

        assert result.status == "succeeded", result.error
        assert result.result == {"label": "local-3", "result_id": str(object_id)}
    finally:
        db.close()
        unregister_tool_definition(manifest.id)


def test_worker_tool_context_injects_verified_workspace_store(monkeypatch, tmp_path):
    workspace_root = tmp_path / "worker-workspaces"
    workspace_root.mkdir()
    monkeypatch.setattr(settings, "workspace_root", workspace_root)
    monkeypatch.setattr(settings, "workspace_max_bytes", 12345)
    monkeypatch.setattr(settings, "workspace_max_files", 67)
    monkeypatch.setattr(settings, "workspace_max_file_bytes", 890)
    monkeypatch.setattr(settings, "workspace_grep_max_files", 45)
    monkeypatch.setattr(settings, "workspace_grep_max_bytes", 6789)
    monkeypatch.setattr(settings, "workspace_grep_timeout_seconds", 1.5)

    worker_stub = SimpleNamespace(Session=SessionLocal)
    conversation = SimpleNamespace(id=uuid.uuid4(), user_id=uuid.uuid4())
    run = SimpleNamespace(id=uuid.uuid4(), project_id=uuid.uuid4())
    execution = ExecutionConfig(graph_kind="chat", graph_version=2)

    ctx = Worker._tool_context(worker_stub, None, run, conversation, execution)
    assert isinstance(ctx.workspace_store, ConversationWorkspaceStore)
    assert ctx.workspace_store.root == workspace_root
    assert ctx.workspace_store.max_bytes == 12345
    assert ctx.workspace_store.max_files == 67
    assert ctx.workspace_store.max_file_bytes == 890
    assert ctx.workspace_store.grep_max_files == 45
    assert ctx.workspace_store.grep_max_bytes == 6789
    assert ctx.workspace_store.grep_timeout_seconds == 1.5

    monkeypatch.setattr(settings, "workspace_root", tmp_path / "missing-workspaces")
    missing_ctx = Worker._tool_context(worker_stub, None, run, conversation, execution)
    assert missing_ctx.workspace_store is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_code",
    ["project_archived", "conversation_archived", "invalid_arguments"],
)
async def test_gateway_preserves_workspace_tool_error_codes(
    monkeypatch, tmp_path, error_code
):
    from src.openship.execution.gateway import _PRE_DISPATCH_MESSAGES
    from src.openship.execution.publication import _ERROR_MESSAGES
    from src.openship.workspace.tools import WorkspaceToolError

    assert set(WorkspaceToolError._MESSAGES) <= set(_PRE_DISPATCH_MESSAGES)
    assert set(WorkspaceToolError._MESSAGES) <= set(_ERROR_MESSAGES)

    manifest = _registry_manifest(
        effect="mutating_local",
        enablement_requirements=("conversation_workspace",),
    )

    async def handler(_arguments, _invocation, _control):
        raise WorkspaceToolError(error_code)

    entry = ToolDefinitionEntry(
        manifest=manifest,
        description="Return a safe summary for one bounded count.",
        argument_model=RegistryArguments,
        result_model=RegistryPublicResult,
        handler=handler,
        handler_result_model=RegistryHandlerResult,
        implementation_files=("tests/execution/test_gateway.py",),
        result_projector=lambda value: {
            "label": value["private_label"],
            "result_id": value["object_id"],
        },
        error_mapper=lambda error: (
            error.code if isinstance(error, WorkspaceToolError) else None
        ),
    )
    register_tool_definition(entry)
    monkeypatch.setattr(settings, "tool_enabled_ids", manifest.id)
    workspace_root = tmp_path / "workspaces"
    workspace_root.mkdir()
    db = SessionLocal()
    try:
        _user, _project, _conversation, _run, claim, ref, context = _running_tool(
            db, tool_id=manifest.id
        )
        context.workspace_store = ConversationWorkspaceStore(workspace_root)

        result = await ToolGateway(SessionLocal).execute_tool(
            claim=claim,
            context=context,
            logical_call_id=f"model:0:ws-err:{error_code}",
            ref=ref,
            arguments={"count": 1},
            control=InvocationControl(),
        )

        assert result.status == "failed"
        assert result.error is not None
        assert result.error.code == error_code
        assert result.error.message == _ERROR_MESSAGES[error_code]
    finally:
        db.close()
        unregister_tool_definition(manifest.id)


@pytest.mark.asyncio
async def test_publish_python_failure_settles_operation_on_precommit_validation_error(
    monkeypatch, tmp_path
):
    from src.openship.execution import gateway as gateway_module

    manifest = _registry_manifest(effect="mutating_local")
    failures: list[bool] = []
    entry = _python_failure_entry(manifest, failures)
    register_tool_definition(entry)
    monkeypatch.setattr(settings, "tool_enabled_ids", manifest.id)

    def broken_publish(*_args, **_kwargs):
        raise ValueError("synthetic pre-commit validation error")

    monkeypatch.setattr(gateway_module, "publish_python_report", broken_publish)
    context_store = LocalArtifactStore(tmp_path / "store", uuid.uuid4())
    context_store.initialize()
    db = SessionLocal()
    try:
        _user, _project, _conversation, _run, claim, ref, context = _running_tool(
            db, tool_id=manifest.id
        )
        context.artifact_store = context_store
        result = await ToolGateway(SessionLocal).execute_tool(
            claim=claim,
            context=context,
            logical_call_id="model:0:python-precommit-val",
            ref=ref,
            arguments={"count": 1},
            control=InvocationControl(),
        )
        assert result.status == "failed"
        assert result.error is not None
        assert result.error.code == "invalid_tool_output"

        db.expire_all()
        operation = db.get(ToolOperation, result.operation_id)
        assert operation.status == "failed"
        assert operation.error_code == "invalid_tool_output"
    finally:
        db.close()
        unregister_tool_definition(manifest.id)
