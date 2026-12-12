"""Unit tests for OpenSandbox /workspace mounting, cwd/env, quota, and tool wiring."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.artifacts.filesystem import LocalArtifactStore
from src.openship.artifacts.service import mark_artifact_ready, reserve_artifact
from src.openship.auth.models import User
from src.openship.capabilities.contracts import (
    AuthorizationContext,
    ToolInvocationContext,
)
from src.openship.chat.models import Conversation
from src.openship.config import settings
from src.openship.database.models import Base
from src.openship.execution.models import ToolOperation
from src.openship.providers.control import InvocationControl
from src.openship.runs.models import Run, RunJob
from src.openship.runs.queue import Claim
from src.openship.sandboxes import models as sandbox_models
from src.openship.sandboxes import python_tool, sessions
from src.openship.sandboxes import tool as sandbox_tool
from src.openship.sandboxes.client import OpenSandboxClient, SandboxUnavailable
from src.openship.sandboxes.contracts import (
    ExecutionRequest,
    PreparedFiles,
    RuntimeRequirements,
    SandboxHandle,
)
from src.openship.sandboxes.python_tool import PythonArguments
from src.openship.sandboxes.tool import (
    AnalysisArguments,
    sandbox_client_factory,
    workspace_conversation_id_for_invocation,
)
from src.openship.workspace.models import Project
from src.openship.workspace.store import ConversationWorkspaceStore, WorkspaceStoreError


def _future_expiry() -> datetime:
    return datetime.now(UTC) + timedelta(minutes=30)


def _artifact_ref(data: bytes) -> ArtifactRef:
    return ArtifactRef(
        id=uuid4(),
        sha256=hashlib.sha256(data).hexdigest(),
        size_bytes=len(data),
        media_type="text/plain",
    )


def _requirements(*, workspace_conversation_id=None) -> RuntimeRequirements:
    return RuntimeRequirements(
        provider_id="local",
        profile_id="python311",
        image="python:test",
        dependency_identity="stdlib",
        cpu="1",
        memory="512Mi",
        workspace_conversation_id=workspace_conversation_id,
    )


def _sqlite_session_factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'mount.db'}")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _seed_run(factory):
    now = datetime.now(UTC)
    user_id, project_id, conversation_id, run_id = (uuid4() for _ in range(4))
    with factory() as db:
        db.add(
            User(
                id=user_id,
                username=f"u-{run_id.hex}",
                email=f"ws-{run_id.hex}@example.test",
                password_hash="test-only",
            )
        )
        db.add(Project(id=project_id, owner_user_id=user_id, name="workspace mount"))
        db.add(
            Conversation(
                id=conversation_id,
                user_id=user_id,
                project_id=project_id,
                title="workspace mount",
            )
        )
        db.add(
            Run(
                id=run_id,
                conversation_id=conversation_id,
                project_id=project_id,
                status="running",
                fence=1,
            )
        )
        db.add(
            RunJob(
                run_id=run_id,
                fence=1,
                owner_id="worker-1",
                lease_until=now + timedelta(seconds=300),
                available_at=now,
            )
        )
        db.commit()
    claim = Claim(
        run_id=run_id,
        fence=1,
        lease_until=now + timedelta(seconds=300),
        worker_id="worker-1",
        user_id=user_id,
    )
    return run_id, claim, project_id, conversation_id


class _FakeSessionClient:
    def __init__(self, *, inspect_state="absent"):
        self.created = 0
        self.inspected = 0
        self.inspect_state = inspect_state
        self.last_requirements: RuntimeRequirements | None = None

    async def create(self, requirements: RuntimeRequirements) -> SandboxHandle:
        self.created += 1
        self.last_requirements = requirements
        return SandboxHandle(
            provider_id=requirements.provider_id,
            sandbox_id=f"sbx-{self.created}",
            requirements_key=requirements.key,
            expires_at=_future_expiry(),
        )

    async def inspect(self, handle: SandboxHandle) -> SandboxHandle | None:
        self.inspected += 1
        if self.inspect_state == "running":
            return handle.model_copy(update={"expires_at": _future_expiry()})
        return None


def test_runtime_requirements_key_changes_with_workspace_conversation_id():
    conv_a = uuid4()
    conv_b = uuid4()
    req_none = _requirements()
    req_a1 = _requirements(workspace_conversation_id=conv_a)
    req_a2 = _requirements(workspace_conversation_id=conv_a)
    req_b = _requirements(workspace_conversation_id=conv_b)

    assert req_none.workspace_conversation_id is None
    assert req_a1.key == req_a2.key
    assert req_none.key != req_a1.key
    assert req_a1.key != req_b.key


def test_the_mounted_python_capability_declares_its_workspace_contract():
    """Review C4: the planner-facing description states the /workspace contract.

    The bind mount gives the sandbox the conversation's mutable tree, so the
    description the planner reads must say so: declared outputs go to
    OPENSHIP_OUTPUT_DIR and become artifacts, and writing /workspace is a
    local mutation, not an output channel.
    """
    from src.openship.capabilities.catalog import list_capability_manifests
    from src.openship.capabilities.definitions import get_tool_definition

    manifest = next(
        item for item in list_capability_manifests() if item.id == "python_execute"
    )
    description = get_tool_definition(manifest).description

    assert "OPENSHIP_OUTPUT_DIR" in description
    assert "/workspace" in description
    assert "local mutation" in description
    assert "not an output channel" in description


@pytest.mark.asyncio
async def test_client_create_attaches_workspace_volume_when_configured(monkeypatch):
    conv_id = uuid4()
    monkeypatch.setattr(settings, "workspace_host_root", "/srv/openship/workspaces")
    captured_bodies = []

    def handler(req: httpx.Request) -> httpx.Response:
        captured_bodies.append(json.loads(req.content))
        return httpx.Response(
            202,
            json={
                "id": "sbx-ws-1",
                "status": {"state": "Running"},
                "expiresAt": _future_expiry().isoformat(),
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = OpenSandboxClient("http://sandbox.test", "test-key", http=http)
        handle = await client.create(_requirements(workspace_conversation_id=conv_id))

    assert handle.sandbox_id == "sbx-ws-1"
    volumes = captured_bodies[0]["volumes"]
    assert len(volumes) == 1  # exactly one workspace volume is attached
    assert volumes == [
        {
            "name": "workspace",
            # Unified storage root: the container WORKSPACE_ROOT is bind-mounted
            # from <WORKSPACE_HOST_ROOT>/workspaces (the mutable working tree).
            "host": {"path": "/srv/openship/workspaces/workspaces"},
            "subPath": str(conv_id),
            "mountPath": "/workspace",
            "readOnly": False,
        }
    ]
    # No path may escape the configured workspace root: the host path stays
    # under it and the subPath is a bare conversation UUID.
    assert volumes[0]["host"]["path"].startswith("/srv/openship/workspaces")
    assert "/" not in volumes[0]["subPath"] and ".." not in volumes[0]["subPath"]


@pytest.mark.asyncio
async def test_client_create_omits_volumes_without_host_root_or_conversation(monkeypatch):
    captured_bodies = []

    def handler(req: httpx.Request) -> httpx.Response:
        captured_bodies.append(json.loads(req.content))
        return httpx.Response(
            202,
            json={
                "id": "sbx-plain",
                "status": {"state": "Running"},
                "expiresAt": _future_expiry().isoformat(),
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = OpenSandboxClient("http://sandbox.test", "test-key", http=http)
        monkeypatch.setattr(settings, "workspace_host_root", "")
        await client.create(_requirements(workspace_conversation_id=uuid4()))

        monkeypatch.setattr(settings, "workspace_host_root", "/srv/openship/workspaces")
        await client.create(_requirements(workspace_conversation_id=None))

        # Whitespace-only counts as unset (the client strips the value).
        monkeypatch.setattr(settings, "workspace_host_root", "   ")
        await client.create(_requirements(workspace_conversation_id=uuid4()))

    assert "volumes" not in captured_bodies[0]
    assert "volumes" not in captured_bodies[1]
    assert "volumes" not in captured_bodies[2]


@pytest.mark.asyncio
@pytest.mark.parametrize("with_workspace", [True, False])
async def test_client_execute_sets_workspace_env_and_cwd_only_when_mounted(with_workspace):
    conv_id = uuid4() if with_workspace else None
    req = _requirements(workspace_conversation_id=conv_id)
    source_bytes = b"print('hi')"
    exec_request = ExecutionRequest(
        root_run_id=uuid4(),
        operation_id=uuid4(),
        requirements=req,
        source=_artifact_ref(source_bytes),
        inputs=(),
        parameters={},
        outputs=(),
    )
    handle = SandboxHandle(
        provider_id=req.provider_id,
        sandbox_id="sbx-exec",
        requirements_key=req.key,
        expires_at=_future_expiry(),
    )
    command_bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/ping"):
            return httpx.Response(200)
        if path.endswith(("/directories", "/files/upload")):
            return httpx.Response(200, json={})
        if path.endswith("/command"):
            command_bodies.append(json.loads(request.content))
            frame = json.dumps({"type": "execution_complete", "exit_code": 0}).encode() + b"\n"
            return httpx.Response(200, content=frame, headers={"content-encoding": "identity"})
        if path.endswith("/directories/list"):
            return httpx.Response(200, json=[], headers={"content-encoding": "identity"})
        raise AssertionError(f"unexpected path {path}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = OpenSandboxClient("http://sandbox.test", "test-key", http=http)
        result = await client.execute(
            handle,
            exec_request,
            PreparedFiles(source=source_bytes, inputs={}),
            InvocationControl(),
        )

    assert result.exit_code == 0
    body = command_bodies[0]
    if with_workspace:
        assert body["cwd"] == "/workspace"
        assert body["envs"]["OPENSHIP_WORKSPACE_DIR"] == "/workspace"
    else:
        assert body["cwd"].startswith("/outputs/")
        assert "OPENSHIP_WORKSPACE_DIR" not in body["envs"]


@pytest.mark.asyncio
async def test_sessions_ensures_dir_and_enforces_soft_quota_before_create(tmp_path):
    ws_root = tmp_path / "workspaces"
    ws_root.mkdir()
    store = ConversationWorkspaceStore(ws_root, max_bytes=32, max_files=2)
    factory = _sqlite_session_factory(tmp_path)
    run_id, claim, _, conversation_id = _seed_run(factory)
    reqs = _requirements(workspace_conversation_id=conversation_id)
    client = _FakeSessionClient()

    handle = await sessions.get_or_create_sandbox(
        factory,
        client,
        claim=claim,
        root_run_id=run_id,
        requirements=reqs,
        workspace_store=store,
    )
    assert handle.sandbox_id == "sbx-1"
    assert client.created == 1
    # The store nests conversation trees under <root>/<subdir>/<conv_id> with
    # the default subdir="workspaces" (unified storage root layout), not the
    # old flat <root>/<conv_id>.
    assert (ws_root / "workspaces" / str(conversation_id)).is_dir()
    assert not (ws_root / str(conversation_id)).exists()

    # Fill to byte quota; next create after sandbox absence must fail before create.
    store.write_file(conversation_id, "big.txt", "x" * 32)
    with factory() as db:
        row = db.query(sandbox_models.WorkflowSandbox).filter_by(root_run_id=run_id).one()
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        db.commit()

    client2 = _FakeSessionClient(inspect_state="absent")
    with pytest.raises(WorkspaceStoreError) as exc_info:
        await sessions.get_or_create_sandbox(
            factory,
            client2,
            claim=claim,
            root_run_id=run_id,
            requirements=reqs,
            workspace_store=store,
        )
    assert exc_info.value.code == "quota_exceeded"
    assert client2.created == 0
    with factory() as db:
        row = db.query(sandbox_models.WorkflowSandbox).filter_by(root_run_id=run_id).one()
        assert row.status == "active"


@pytest.mark.asyncio
async def test_sessions_soft_quota_blocks_first_create_without_leaving_requested_row(
    tmp_path, monkeypatch
):
    ws_root = tmp_path / "workspaces"
    ws_root.mkdir()
    monkeypatch.setattr(settings, "workspace_root", ws_root)
    monkeypatch.setattr(settings, "workspace_max_bytes", 1024)
    monkeypatch.setattr(settings, "workspace_max_files", 1)

    factory = _sqlite_session_factory(tmp_path)
    run_id, claim, _, conversation_id = _seed_run(factory)
    store = ConversationWorkspaceStore(ws_root, max_bytes=1024, max_files=1)
    store.write_file(conversation_id, "one.txt", "hello")

    client = _FakeSessionClient()
    with pytest.raises(WorkspaceStoreError) as exc_info:
        await sessions.get_or_create_sandbox(
            factory,
            client,
            claim=claim,
            root_run_id=run_id,
            requirements=_requirements(workspace_conversation_id=conversation_id),
        )
    assert exc_info.value.code == "quota_exceeded"
    assert client.created == 0
    with factory() as db:
        assert db.query(sandbox_models.WorkflowSandbox).count() == 0


def _seed_tool_operation(
    tmp_path,
    *,
    capability_id: str,
    arguments_json: str,
    source_bytes: bytes | None = None,
):
    factory = _sqlite_session_factory(tmp_path)
    run_id, claim, project_id, conversation_id = _seed_run(factory)
    artifact_store = LocalArtifactStore(tmp_path / "artifacts", uuid4())
    artifact_store.initialize()
    operation_id = uuid4()
    source_id = None
    with factory() as db:
        if source_bytes is not None:
            row = reserve_artifact(
                db,
                conversation_id=conversation_id,
                project_id=project_id,
                max_bytes=len(source_bytes),
                kind="upload",
                request_key=str(uuid4()),
                display_name="script.py",
                media_type="text/plain",
                source="upload",
                originating_run_id=run_id,
                originating_operation_id=operation_id,
            )
            source_id = row.id
            digest = hashlib.sha256(source_bytes).hexdigest()
            ref = ArtifactRef(
                id=source_id,
                sha256=digest,
                size_bytes=len(source_bytes),
                media_type="text/plain",
            )
            staged = artifact_store.stage(
                source_id,
                (source_bytes,),
                ref,
                project_id=project_id,
                conversation_id=conversation_id,
            )
            artifact_store.publish_file(staged, row.relative_storage_key)
            mark_artifact_ready(db, source_id, ref)
        db.add(
            ToolOperation(
                id=operation_id,
                run_id=run_id,
                project_id=project_id,
                conversation_id=conversation_id,
                principal_id=claim.user_id,
                logical_call_id=f"call-{operation_id}",
                capability_id=capability_id,
                capability_version="1",
                manifest_digest="a" * 64,
                arguments_json=arguments_json if source_id is None else arguments_json.replace("__SOURCE_ID__", str(source_id)),
                arguments_digest="b" * 64,
                request_digest="c" * 64,
                input_artifact_refs="[]",
                configuration_revision="rev-1",
                execution_bundle_digest="d" * 64,
                status="running",
            )
        )
        db.commit()
    return factory, claim, project_id, conversation_id, operation_id, artifact_store, source_id


def _configure_sandbox_settings(monkeypatch, tmp_path, *, host_root: str):
    key_file = tmp_path / "sandbox.key"
    key_file.write_text("test-key\n", encoding="utf-8")
    monkeypatch.setattr(settings, "sandbox_enabled", True)
    monkeypatch.setattr(settings, "sandbox_endpoint", "http://sandbox.test")
    monkeypatch.setattr(settings, "sandbox_image", "python:test")
    monkeypatch.setattr(settings, "sandbox_profile_id", "python311")
    monkeypatch.setattr(settings, "sandbox_dependency_identity", "stdlib")
    monkeypatch.setattr(settings, "sandbox_key_file", key_file)
    monkeypatch.setattr(settings, "workspace_host_root", host_root)


@pytest.mark.asyncio
@pytest.mark.parametrize("host_root", ["/host/workspaces", ""])
async def test_python_execute_passes_workspace_conversation_id_when_configured(
    tmp_path, monkeypatch, host_root
):
    _configure_sandbox_settings(monkeypatch, tmp_path, host_root=host_root)
    ws_store = ConversationWorkspaceStore(tmp_path / "workspaces")
    (tmp_path / "workspaces").mkdir()

    args = PythonArguments(source="print('ok')")
    from src.openship.capabilities.contracts import canonical_digest

    factory, claim, project_id, conversation_id, operation_id, artifact_store, _ = _seed_tool_operation(
        tmp_path,
        capability_id="python_execute",
        arguments_json=args.model_dump_json(),
    )
    with factory() as db:
        op = db.query(ToolOperation).filter_by(id=operation_id).one()
        op.arguments_digest = canonical_digest(args.model_dump(mode="json"))
        db.commit()

    recorded = {}

    class StubClient:
        command_uncertain = False

        async def aclose(self):
            return None

        async def create(self, requirements):
            recorded["create_requirements"] = requirements
            return SandboxHandle(
                provider_id=requirements.provider_id,
                sandbox_id="sbx-py",
                requirements_key=requirements.key,
                expires_at=_future_expiry(),
            )

        async def execute(self, handle, request, files, control, *, diagnostics_mode="legacy"):
            recorded["request"] = request
            return SimpleNamespace(
                exit_code=0,
                stdout="ok\n",
                stderr="",
                outputs={},
                infrastructure_error=None,
                output_findings=(),
                completion_observed=True,
                execution_report=None,
            )

    real_get_or_create = sessions.get_or_create_sandbox

    async def spy_get_or_create(session_factory, client, *, claim, root_run_id, requirements, workspace_store=None):
        recorded["requirements"] = requirements
        recorded["workspace_store"] = workspace_store
        return await real_get_or_create(
            session_factory,
            client,
            claim=claim,
            root_run_id=root_run_id,
            requirements=requirements,
            workspace_store=workspace_store,
        )

    monkeypatch.setattr(sandbox_tool, "sandbox_client_factory", lambda: StubClient())
    monkeypatch.setattr(sessions, "get_or_create_sandbox", spy_get_or_create)

    invocation = ToolInvocationContext(
        authorization=AuthorizationContext(
            principal_id=claim.user_id,
            project_id=project_id,
            conversation_id=conversation_id,
            action="execute_tool",
            target_id=str(claim.run_id),
        ),
        execution=SimpleNamespace(schema_version=4),
        credential_resolver=lambda _binding: None,
        artifact_store=artifact_store,
        session_factory=factory,
        operation_id=operation_id,
        claim=claim,
        workspace_store=ws_store,
    )
    obs = await python_tool.python_execute(args, invocation, InvocationControl())
    assert obs.exit_code == 0
    expected_conv = conversation_id if host_root else None
    assert recorded["requirements"].workspace_conversation_id == expected_conv
    assert recorded["request"].requirements.workspace_conversation_id == expected_conv
    assert recorded["workspace_store"] is ws_store


@pytest.mark.asyncio
@pytest.mark.parametrize("host_root", ["/host/workspaces", ""])
async def test_analysis_execute_passes_workspace_conversation_id_when_configured(
    tmp_path, monkeypatch, host_root
):
    _configure_sandbox_settings(monkeypatch, tmp_path, host_root=host_root)
    ws_store = ConversationWorkspaceStore(tmp_path / "workspaces")
    (tmp_path / "workspaces").mkdir()

    source_bytes = b"print('analysis')"
    factory, claim, project_id, conversation_id, operation_id, artifact_store, source_id = _seed_tool_operation(
        tmp_path,
        capability_id="sandbox_analysis",
        arguments_json=json.dumps(
            {
                "source_id": "__SOURCE_ID__",
                "output_media": {"out.txt": "text/plain"},
            }
        ),
        source_bytes=source_bytes,
    )
    args = AnalysisArguments(source_id=source_id, output_media={"out.txt": "text/plain"})
    recorded = {}

    class StubClient:
        command_uncertain = False

        async def aclose(self):
            return None

        async def create(self, requirements):
            recorded["create_requirements"] = requirements
            return SandboxHandle(
                provider_id=requirements.provider_id,
                sandbox_id="sbx-an",
                requirements_key=requirements.key,
                expires_at=_future_expiry(),
            )

        async def execute(self, handle, request, files, control, *, diagnostics_mode="legacy"):
            recorded["request"] = request
            return SimpleNamespace(
                exit_code=0,
                stdout="",
                stderr="",
                outputs={"out.txt": b"done"},
                infrastructure_error=None,
                output_findings=(),
            )

    real_get_or_create = sessions.get_or_create_sandbox

    async def spy_get_or_create(session_factory, client, *, claim, root_run_id, requirements, workspace_store=None):
        recorded["requirements"] = requirements
        recorded["workspace_store"] = workspace_store
        return await real_get_or_create(
            session_factory,
            client,
            claim=claim,
            root_run_id=root_run_id,
            requirements=requirements,
            workspace_store=workspace_store,
        )

    monkeypatch.setattr(sandbox_tool, "sandbox_client_factory", lambda: StubClient())
    monkeypatch.setattr(sandbox_tool, "get_or_create_sandbox", spy_get_or_create)

    invocation = ToolInvocationContext(
        authorization=AuthorizationContext(
            principal_id=claim.user_id,
            project_id=project_id,
            conversation_id=conversation_id,
            action="execute_tool",
            target_id=str(claim.run_id),
        ),
        execution=SimpleNamespace(schema_version=4),
        credential_resolver=lambda _binding: None,
        artifact_store=artifact_store,
        session_factory=factory,
        operation_id=operation_id,
        claim=claim,
        workspace_store=ws_store,
    )
    obs = await sandbox_tool.analysis_execute(args, invocation, InvocationControl())
    assert obs.outputs == {"out.txt": b"done"}
    expected_conv = conversation_id if host_root else None
    assert recorded["requirements"].workspace_conversation_id == expected_conv
    assert recorded["request"].requirements.workspace_conversation_id == expected_conv
    assert recorded["workspace_store"] is ws_store


def test_sandbox_client_factory_refuses_an_empty_host_root(monkeypatch):
    monkeypatch.setattr(settings, "sandbox_enabled", True)
    monkeypatch.setattr(settings, "sandbox_endpoint", "http://127.0.0.1:8080")
    monkeypatch.setattr(settings, "workspace_host_root", "")
    with pytest.raises(SandboxUnavailable, match="host root"):
        sandbox_client_factory()


def test_a_workspace_bound_invocation_requires_the_host_root(monkeypatch, tmp_path):
    # empty root -> workspace_conversation_id_for_invocation returns None and
    # the create path raises SandboxUnavailable rather than creating unmounted
    key_file = tmp_path / "sandbox.key"
    key_file.write_text("test-key\n", encoding="utf-8")
    monkeypatch.setattr(settings, "sandbox_enabled", True)
    monkeypatch.setattr(settings, "sandbox_endpoint", "http://127.0.0.1:8080")
    monkeypatch.setattr(settings, "sandbox_key_file", key_file)
    monkeypatch.setattr(settings, "workspace_host_root", "")
    invocation = SimpleNamespace(authorization=SimpleNamespace(conversation_id=uuid4()))
    assert workspace_conversation_id_for_invocation(invocation) is None
    # A valid credential must not matter: the host-root gate is the factory's
    # first check, before the credential file is read.
    with pytest.raises(SandboxUnavailable, match="host root"):
        sandbox_client_factory()
