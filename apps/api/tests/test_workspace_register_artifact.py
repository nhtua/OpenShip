"""A2 contract tests: workspace file -> immutable artifact registration.

Covers the service (``register_workspace_file_as_artifact``), the API route
(POST /api/conversations/{id}/workspace/files/register), the agent tool
(``workspace_register_artifact``) and the A3 guarantee that artifact quotas
stay separate from workspace filesystem caps. Every assertion checks real
bytes on disk, real DB rows or real HTTP status codes.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.openship.artifacts.filesystem import LocalArtifactStore
from src.openship.artifacts.models import Artifact, ArtifactQuota
from src.openship.auth.models import User
from src.openship.auth.routes import require_jwt
from src.openship.capabilities.catalog import list_capability_manifests
from src.openship.capabilities.contracts import (
    AuthorizationContext,
    CapabilityRef,
    ExecutionConfig,
    ToolInvocationContext,
)
from src.openship.chat.models import Conversation
from src.openship.config import settings
from src.openship.database.session import get_db
from src.openship.execution.gateway import ToolGateway
from src.openship.execution.models import ToolOperation
from src.openship.providers.control import InvocationControl
from src.openship.runs.models import Event, Run, RunJob
from src.openship.runs.queue import Claim
from src.openship.workspace.models import Project
from src.openship.workspace.registration import (
    WorkspaceRegistrationError,
    register_workspace_file_as_artifact,
)
from src.openship.workspace.routes import router as workspace_router
from src.openship.workspace.schemas import WorkspaceRegisterArtifactArguments
from src.openship.workspace.store import ConversationWorkspaceStore
from src.openship.workspace.tools import WorkspaceToolError, workspace_register_artifact
from tests.conftest import TestSessionLocal

_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


def _conversation(db):
    suffix = uuid.uuid4().hex
    user = User(
        username=f"reg_{suffix[:10]}",
        email=f"reg_{suffix}@example.test",
        password_hash="fixture-hash",
    )
    db.add(user)
    db.flush()
    project = Project(owner_user_id=user.id, name="Registration fixture")
    db.add(project)
    db.flush()
    conversation = Conversation(
        user_id=user.id, project_id=project.id, title="Registration fixture"
    )
    db.add(conversation)
    db.flush()
    return user, project, conversation


def _unified(monkeypatch, tmp_path):
    """Point settings at one unified root and build both real stores against it."""
    storage_id = uuid.uuid4()
    root = tmp_path / "storage"
    artifact_store = LocalArtifactStore(
        root / "artifacts", storage_id, anchor_root=root
    )
    artifact_store.initialize()
    monkeypatch.setattr(settings, "workspace_root", root)
    monkeypatch.setattr(settings, "artifact_root", None)
    monkeypatch.setattr(settings, "artifact_storage_id", storage_id)
    workspace_store = ConversationWorkspaceStore(root)
    return root, artifact_store, workspace_store


def _client(db, user=None):
    app = FastAPI()
    app.include_router(workspace_router)
    app.dependency_overrides[get_db] = lambda: db
    if user is not None:
        app.dependency_overrides[require_jwt] = lambda: user
    return TestClient(app)


def _register_url(conversation_id):
    return f"/api/conversations/{conversation_id}/workspace/files/register"


def _stored_bytes(root, artifact):
    stored = root / "artifacts" / artifact.relative_storage_key
    assert stored.read_bytes() is not None  # existence + readability
    return stored


def _assert_private_regular_file(path, content):
    assert path.read_bytes() == content
    info = os.lstat(path)
    assert stat.S_ISREG(info.st_mode)
    assert not stat.S_ISLNK(info.st_mode)
    assert info.st_nlink == 1


# --- Service level ---


def test_service_snapshots_workspace_file_into_artifact_storage(monkeypatch, tmp_path):
    root, artifact_store, workspace_store = _unified(monkeypatch, tmp_path)
    content = b"snapshot me\n"
    with TestSessionLocal() as db:
        user, _project, conversation = _conversation(db)
        db.commit()
        workspace_store.write_file(conversation.id, "notes/report.txt", "snapshot me\n")

        artifact = register_workspace_file_as_artifact(
            db,
            user_id=user.id,
            conversation_id=conversation.id,
            relative_path="notes/report.txt",
            workspace_store=workspace_store,
            artifact_store=artifact_store,
            request_key=str(uuid.uuid4()),
        )
        db.commit()

        assert artifact.status == "ready"
        assert artifact.kind == "analysis_output"
        assert artifact.source == "user"
        assert artifact.mutability == "immutable"
        assert artifact.sha256 == hashlib.sha256(content).hexdigest()
        assert artifact.size_bytes == len(content)
        assert artifact.media_type == "text/plain"

        # The snapshot is a real independent copy under artifacts/.
        stored = root / "artifacts" / artifact.relative_storage_key
        _assert_private_regular_file(stored, content)

        # Later mutation/deletion of the workspace file cannot change the artifact.
        workspace_store.write_file(conversation.id, "notes/report.txt", "tampered\n")
        assert stored.read_bytes() == content
        workspace_store.delete(conversation.id, "notes/report.txt")
        assert stored.read_bytes() == content

        # The Artifact row is persisted and ready.
        row = db.query(Artifact).filter_by(id=artifact.id).one()
        assert row.status == "ready"
        assert row.relative_storage_key == artifact.relative_storage_key

        # Exactly one artifact.created event was appended for this conversation.
        events = (
            db.query(Event)
            .filter(
                Event.conversation_id == conversation.id,
                Event.type == "artifact.created",
            )
            .all()
        )
        assert len(events) == 1
        payload = json.loads(events[0].payload)
        assert payload["artifact_id"] == str(artifact.id)
        assert payload["sha256"] == hashlib.sha256(content).hexdigest()


def test_service_uses_configured_unified_stores_by_default(monkeypatch, tmp_path):
    """Without explicit stores, registration resolves the configured unified root."""
    root, _artifact_store, workspace_store = _unified(monkeypatch, tmp_path)
    content = b"defaults\n"
    with TestSessionLocal() as db:
        user, _project, conversation = _conversation(db)
        db.commit()
        workspace_store.write_file(conversation.id, "default.txt", "defaults\n")

        artifact = register_workspace_file_as_artifact(
            db,
            user_id=user.id,
            conversation_id=conversation.id,
            relative_path="default.txt",
            request_key=str(uuid.uuid4()),
        )
        db.commit()
        stored = root / "artifacts" / artifact.relative_storage_key
        _assert_private_regular_file(stored, content)


def test_service_persists_the_workspace_path_of_the_registered_file(monkeypatch, tmp_path):
    """The registration door remembers WHICH workspace file it snapshotted.

    The Files panel re-links an artifact to its path from the durable files
    list after a reload, so the row carries the normalized relative path the
    door validated - the exact joined segments, never a basename and never
    prompt-derived text.
    """
    _root, artifact_store, workspace_store = _unified(monkeypatch, tmp_path)
    with TestSessionLocal() as db:
        user, _project, conversation = _conversation(db)
        db.commit()
        workspace_store.write_file(conversation.id, "notes/report.txt", "path me\n")
        workspace_store.write_file(conversation.id, "top.txt", "root leaf\n")

        nested = register_workspace_file_as_artifact(
            db,
            user_id=user.id,
            conversation_id=conversation.id,
            relative_path="notes/report.txt",
            workspace_store=workspace_store,
            artifact_store=artifact_store,
            request_key=str(uuid.uuid4()),
        )
        root_leaf = register_workspace_file_as_artifact(
            db,
            user_id=user.id,
            conversation_id=conversation.id,
            relative_path="top.txt",
            workspace_store=workspace_store,
            artifact_store=artifact_store,
            request_key=str(uuid.uuid4()),
        )
        db.commit()

        assert nested.workspace_path == "notes/report.txt"
        assert root_leaf.workspace_path == "top.txt"
        row = db.query(Artifact).filter_by(id=nested.id).one()
        assert row.workspace_path == "notes/report.txt"


@pytest.mark.parametrize(
    "leaf,content,media_type,code,status",
    [
        # PNG is tool-only for user registrations.
        ("chart.png", _PNG, None, "unsupported_artifact_type", 415),
        # Explicitly unsupported media type.
        ("note.txt", b"hello\n", "image/gif", "unsupported_artifact_type", 415),
        # Invalid JSON content under a .json leaf.
        ("broken.json", b"{not json", None, "unsupported_artifact_type", 415),
        # NUL bytes are refused for text media.
        ("bad.txt", b"has\x00nul", None, "unsupported_artifact_type", 415),
        # Traversal paths are refused before any storage access.
        ("../escape.txt", b"x\n", None, "invalid_path", 422),
        # Missing files are 404s.
        ("ghost.txt", None, None, "path_not_found", 404),
    ],
)
def test_service_refuses_unsupported_or_invalid_registrations(
    monkeypatch, tmp_path, leaf, content, media_type, code, status
):
    root, artifact_store, workspace_store = _unified(monkeypatch, tmp_path)
    with TestSessionLocal() as db:
        user, _project, conversation = _conversation(db)
        db.commit()
        if content is not None:
            conv_dir = workspace_store.conversation_dir(conversation.id)
            conv_dir.mkdir(parents=True, exist_ok=True)
            (conv_dir / leaf).write_bytes(content)

        with pytest.raises(WorkspaceRegistrationError) as caught:
            register_workspace_file_as_artifact(
                db,
                user_id=user.id,
                conversation_id=conversation.id,
                relative_path=leaf,
                media_type=media_type,
                workspace_store=workspace_store,
                artifact_store=artifact_store,
                request_key=str(uuid.uuid4()),
            )
        assert caught.value.code == code
        assert caught.value.status_code == status
        db.rollback()
        # No artifact row and no stored bytes were created for a refusal.
        assert (
            db.query(Artifact).filter_by(conversation_id=conversation.id).count() == 0
        )
        assert not (root / "artifacts" / "projects").exists() or not any(
            (root / "artifacts" / "projects").rglob("content")
        )


def test_service_refuses_archived_conversation(monkeypatch, tmp_path):
    _root, artifact_store, workspace_store = _unified(monkeypatch, tmp_path)
    with TestSessionLocal() as db:
        user, _project, conversation = _conversation(db)
        db.commit()
        workspace_store.write_file(conversation.id, "archived.txt", "old\n")
        db.get(Conversation, conversation.id).archived_at = datetime.now(UTC)
        db.commit()

        with pytest.raises(WorkspaceRegistrationError) as caught:
            register_workspace_file_as_artifact(
                db,
                user_id=user.id,
                conversation_id=conversation.id,
                relative_path="archived.txt",
                workspace_store=workspace_store,
                artifact_store=artifact_store,
                request_key=str(uuid.uuid4()),
            )
        assert caught.value.code == "conversation_archived"
        assert caught.value.status_code == 409
        db.rollback()


def test_service_cannot_register_another_users_conversation_file(monkeypatch, tmp_path):
    _root, artifact_store, workspace_store = _unified(monkeypatch, tmp_path)
    with TestSessionLocal() as db:
        _owner, _owner_project, conversation = _conversation(db)
        intruder, _intruder_project, _intruder_conversation = _conversation(db)
        db.commit()
        workspace_store.write_file(conversation.id, "private.txt", "secret\n")

        with pytest.raises(WorkspaceRegistrationError) as caught:
            register_workspace_file_as_artifact(
                db,
                user_id=intruder.id,
                conversation_id=conversation.id,
                relative_path="private.txt",
                workspace_store=workspace_store,
                artifact_store=artifact_store,
                request_key=str(uuid.uuid4()),
            )
        assert caught.value.code == "conversation_not_found"
        assert caught.value.status_code == 404
        db.rollback()
        assert db.query(Artifact).filter_by(conversation_id=conversation.id).count() == 0


def test_service_replay_is_idempotent_and_conflicts_on_divergent_content(
    monkeypatch, tmp_path
):
    root, artifact_store, workspace_store = _unified(monkeypatch, tmp_path)
    key = str(uuid.uuid4())
    with TestSessionLocal() as db:
        user, _project, conversation = _conversation(db)
        db.commit()
        workspace_store.write_file(conversation.id, "replay.txt", "first\n")

        first = register_workspace_file_as_artifact(
            db,
            user_id=user.id,
            conversation_id=conversation.id,
            relative_path="replay.txt",
            workspace_store=workspace_store,
            artifact_store=artifact_store,
            request_key=key,
        )
        db.commit()

        # Same key + same content: the existing ready artifact is returned, no duplicate.
        second = register_workspace_file_as_artifact(
            db,
            user_id=user.id,
            conversation_id=conversation.id,
            relative_path="replay.txt",
            workspace_store=workspace_store,
            artifact_store=artifact_store,
            request_key=key,
        )
        db.commit()
        assert second.id == first.id
        # The replayed row keeps the path the original registration persisted.
        assert second.workspace_path == "replay.txt"
        assert (
            db.query(Artifact).filter_by(conversation_id=conversation.id).count() == 1
        )

        # Same key + different content: 409 conflict, original artifact untouched.
        workspace_store.write_file(conversation.id, "replay.txt", "different\n")
        with pytest.raises(WorkspaceRegistrationError) as caught:
            register_workspace_file_as_artifact(
                db,
                user_id=user.id,
                conversation_id=conversation.id,
                relative_path="replay.txt",
                workspace_store=workspace_store,
                artifact_store=artifact_store,
                request_key=key,
            )
        assert caught.value.code == "artifact_request_conflict"
        assert caught.value.status_code == 409
        db.rollback()

        stored = root / "artifacts" / first.relative_storage_key
        assert stored.read_bytes() == b"first\n"


# --- Route level ---


def test_register_route_snapshots_file_and_returns_201(monkeypatch, tmp_path):
    root, _artifact_store, workspace_store = _unified(monkeypatch, tmp_path)
    content = b"route payload\n"
    with TestSessionLocal() as db:
        user, project, conversation = _conversation(db)
        db.commit()
        workspace_store.write_file(conversation.id, "notes.txt", "route payload\n")
        client = _client(db, user)

        response = client.post(_register_url(conversation.id), json={"path": "notes.txt"})
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["sha256"] == hashlib.sha256(content).hexdigest()
        assert body["size_bytes"] == len(content)
        assert body["media_type"] == "text/plain"
        assert body["status"] == "ready"
        assert body["source"] == "user"
        assert body["mutability"] == "immutable"
        assert body["name"] == "notes.txt"
        # The durable path the Files panel re-reads after a reload.
        assert body["workspace_path"] == "notes.txt"

        artifact_id = uuid.UUID(body["id"])
        stored = (
            root
            / "artifacts"
            / f"projects/{project.id}/conversations/{conversation.id}/artifacts/{artifact_id}/content"
        )
        _assert_private_regular_file(stored, content)
        row = db.query(Artifact).filter_by(id=artifact_id).one()
        assert row.status == "ready"


def test_files_list_reports_the_durable_workspace_path(monkeypatch, tmp_path):
    """The durable files list carries the registered path so a reload re-links.

    This is the read the Files panel rebuilds its artifact id -> path map
    from after a page reload: an explorer register leaves no operation
    record, so the artifact row itself must name the path.
    """
    from src.openship.workspace.service import ensure_workspace

    _root, artifact_store, workspace_store = _unified(monkeypatch, tmp_path)
    with TestSessionLocal() as db:
        user, _project, conversation = _conversation(db)
        db.commit()
        # The GET door reads the workspace binding; it never creates one.
        ensure_workspace(db, user.id, conversation.id, artifact_store)
        db.commit()
        workspace_store.write_file(conversation.id, "deep/nested.txt", "listed\n")
        client = _client(db, user)

        registered = client.post(
            _register_url(conversation.id), json={"path": "deep/nested.txt"}
        )
        assert registered.status_code == 201, registered.text

        listing = client.get(f"/api/conversations/{conversation.id}/workspace")
        assert listing.status_code == 200, listing.text
        items = listing.json()["files"]["items"]
        entry = next(
            item for item in items if item["id"] == registered.json()["id"]
        )
        assert entry["workspace_path"] == "deep/nested.txt"


def test_register_route_404s_unknown_conversation_and_missing_file(monkeypatch, tmp_path):
    _root, _artifact_store, workspace_store = _unified(monkeypatch, tmp_path)
    with TestSessionLocal() as db:
        user, _project, conversation = _conversation(db)
        db.commit()
        workspace_store.write_file(conversation.id, "exists.txt", "here\n")
        client = _client(db, user)

        # Unknown (but well-formed) conversation id.
        missing_conv = client.post(
            _register_url(uuid.uuid4()), json={"path": "exists.txt"}
        )
        assert missing_conv.status_code == 404
        assert missing_conv.json()["detail"]["error"]["code"] == "conversation_not_found"

        # Known conversation, missing workspace file.
        missing_file = client.post(
            _register_url(conversation.id), json={"path": "ghost.txt"}
        )
        assert missing_file.status_code == 404
        assert missing_file.json()["detail"]["error"]["code"] == "path_not_found"


def test_register_route_invalid_payloads_get_their_documented_4xx(monkeypatch, tmp_path):
    _root, _artifact_store, workspace_store = _unified(monkeypatch, tmp_path)
    with TestSessionLocal() as db:
        user, _project, conversation = _conversation(db)
        db.commit()
        workspace_store.write_file(conversation.id, "note.txt", "text\n")
        conv_dir = workspace_store.conversation_dir(conversation.id)
        (conv_dir / "chart.png").write_bytes(_PNG)
        client = _client(db, user)

        # Malformed conversation UUID in the path.
        bad_uuid = client.post(_register_url("not-a-uuid"), json={"path": "note.txt"})
        assert bad_uuid.status_code == 422
        assert bad_uuid.json()["detail"]["error"]["code"] == "invalid_conversation_id"

        # Pydantic body validation failures (strict, extra=forbid).
        for bad_body in (
            {},
            {"path": ""},
            {"path": "note.txt", "unexpected": True},
            {"path": 5},
        ):
            bad = client.post(_register_url(conversation.id), json=bad_body)
            assert bad.status_code == 422, bad_body

        # Traversal path is refused as invalid_path.
        traversal = client.post(
            _register_url(conversation.id), json={"path": "../escape.txt"}
        )
        assert traversal.status_code == 422
        assert traversal.json()["detail"]["error"]["code"] == "invalid_path"

        # Unsupported media type: explicit gif, and PNG via the user source.
        gif = client.post(
            _register_url(conversation.id),
            json={"path": "note.txt", "media_type": "image/gif"},
        )
        assert gif.status_code == 415
        assert gif.json()["detail"]["error"]["code"] == "unsupported_artifact_type"

        png = client.post(_register_url(conversation.id), json={"path": "chart.png"})
        assert png.status_code == 415
        assert png.json()["detail"]["error"]["code"] == "unsupported_artifact_type"

        # Non-UUID request_key without a :alias is refused by the reserve contract.
        bad_key = client.post(
            _register_url(conversation.id),
            json={"path": "note.txt", "request_key": "not-a-uuid"},
        )
        assert bad_key.status_code == 422
        assert bad_key.json()["detail"]["error"]["code"] == "invalid_idempotency_key"


def test_register_route_replay_is_idempotent_under_the_same_key(monkeypatch, tmp_path):
    _root, _artifact_store, workspace_store = _unified(monkeypatch, tmp_path)
    key = str(uuid.uuid4())
    with TestSessionLocal() as db:
        user, _project, conversation = _conversation(db)
        db.commit()
        workspace_store.write_file(conversation.id, "replay.txt", "same\n")
        client = _client(db, user)

        first = client.post(
            _register_url(conversation.id),
            json={"path": "replay.txt"},
            headers={"Idempotency-Key": key},
        )
        assert first.status_code == 201, first.text
        second = client.post(
            _register_url(conversation.id),
            json={"path": "replay.txt"},
            headers={"Idempotency-Key": key},
        )
        assert second.status_code == 201, second.text
        assert second.json()["id"] == first.json()["id"]
        assert (
            db.query(Artifact).filter_by(conversation_id=conversation.id).count() == 1
        )

        # body.request_key is honored the same way.
        body_key = str(uuid.uuid4())
        via_body = client.post(
            _register_url(conversation.id),
            json={"path": "replay.txt", "request_key": body_key},
        )
        assert via_body.status_code == 201
        replay_body = client.post(
            _register_url(conversation.id),
            json={"path": "replay.txt", "request_key": body_key},
        )
        assert replay_body.status_code == 201
        assert replay_body.json()["id"] == via_body.json()["id"]
        assert (
            db.query(Artifact).filter_by(conversation_id=conversation.id).count() == 2
        )

        # Divergent content under the same key is a 409 conflict.
        workspace_store.write_file(conversation.id, "replay.txt", "changed\n")
        conflict = client.post(
            _register_url(conversation.id),
            json={"path": "replay.txt"},
            headers={"Idempotency-Key": key},
        )
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["error"]["code"] == "artifact_request_conflict"


def test_register_route_enforces_ownership_and_authentication(monkeypatch, tmp_path):
    _root, _artifact_store, workspace_store = _unified(monkeypatch, tmp_path)
    with TestSessionLocal() as db:
        _owner, _owner_project, conversation = _conversation(db)
        intruder, _intruder_project, _intruder_conversation = _conversation(db)
        db.commit()
        workspace_store.write_file(conversation.id, "private.txt", "secret\n")

        # Another authenticated user gets a 404, never another user's workspace.
        intruder_response = _client(db, intruder).post(
            _register_url(conversation.id), json={"path": "private.txt"}
        )
        assert intruder_response.status_code == 404
        assert (
            intruder_response.json()["detail"]["error"]["code"]
            == "conversation_not_found"
        )

        # Unauthenticated callers are rejected outright.
        unauthenticated = _client(db).post(
            _register_url(conversation.id), json={"path": "private.txt"}
        )
        assert unauthenticated.status_code in (401, 403)
        assert db.query(Artifact).filter_by(conversation_id=conversation.id).count() == 0


def test_register_route_refuses_archived_conversations(monkeypatch, tmp_path):
    _root, _artifact_store, workspace_store = _unified(monkeypatch, tmp_path)
    with TestSessionLocal() as db:
        user, _project, conversation = _conversation(db)
        db.commit()
        workspace_store.write_file(conversation.id, "old.txt", "old\n")
        db.get(Conversation, conversation.id).archived_at = datetime.now(UTC)
        db.commit()

        response = _client(db, user).post(
            _register_url(conversation.id), json={"path": "old.txt"}
        )
        assert response.status_code == 409
        assert response.json()["detail"]["error"]["code"] == "conversation_archived"


def test_register_route_enforces_artifact_quota_and_keeps_workspace_quota_separate(
    monkeypatch, tmp_path
):
    """A3: DB ArtifactQuota is enforced and separate from workspace filesystem caps."""
    root, _artifact_store, workspace_store = _unified(monkeypatch, tmp_path)
    monkeypatch.setattr(settings, "artifact_conversation_quota_count", 1)
    with TestSessionLocal() as db:
        user, _project, conversation = _conversation(db)
        db.commit()
        workspace_store.write_file(conversation.id, "first.txt", "first\n")
        workspace_store.write_file(conversation.id, "second.txt", "second\n")
        client = _client(db, user)

        first = client.post(_register_url(conversation.id), json={"path": "first.txt"})
        assert first.status_code == 201, first.text

        second = client.post(_register_url(conversation.id), json={"path": "second.txt"})
        assert second.status_code == 413
        assert second.json()["detail"]["error"]["code"] == "artifact_quota_exceeded"

        # The DB quota row reflects exactly one committed artifact.
        quota = (
            db.query(ArtifactQuota)
            .filter(
                ArtifactQuota.conversation_id == conversation.id,
                ArtifactQuota.scope == "conversation",
            )
            .one()
        )
        assert quota.committed_count == 1
        assert quota.committed_bytes == len(b"first\n")

        # Workspace filesystem quota is a separate budget: writes still succeed.
        workspace_store.write_file(conversation.id, "after-quota.txt", "still fine\n")
        assert (
            root / "workspaces" / str(conversation.id) / "after-quota.txt"
        ).read_text() == "still fine\n"


# --- Tool level ---


def _tool_context(user, project, conversation, workspace_store, artifact_store, operation_id):
    return ToolInvocationContext(
        authorization=AuthorizationContext(
            principal_id=user.id,
            project_id=project.id,
            conversation_id=conversation.id,
            action="execute_tool",
            target_id=str(uuid.uuid4()),
        ),
        execution=ExecutionConfig(graph_kind="chat", graph_version=2),
        credential_resolver=lambda _name: None,
        artifact_store=artifact_store,
        session_factory=TestSessionLocal,
        operation_id=operation_id,
        workspace_store=workspace_store,
    )


@pytest.mark.asyncio
async def test_workspace_register_artifact_tool_snapshots_file_end_to_end(
    monkeypatch, tmp_path
):
    root, artifact_store, workspace_store = _unified(monkeypatch, tmp_path)
    operation_id = uuid.uuid4()
    content = b"tool output\n"
    with TestSessionLocal() as db:
        user, project, conversation = _conversation(db)
        db.commit()
        workspace_store.write_file(conversation.id, "outputs/summary.txt", "tool output\n")
        context = _tool_context(user, project, conversation, workspace_store, artifact_store, operation_id)

        result = await workspace_register_artifact(
            WorkspaceRegisterArtifactArguments(path="outputs/summary.txt"),
            context,
            InvocationControl(),
        )
        assert result.path == "outputs/summary.txt"
        assert result.kind == "analysis_output"
        assert result.source == "tool"
        assert result.status == "ready"
        assert result.media_type == "text/plain"
        assert result.sha256 == hashlib.sha256(content).hexdigest()
        assert result.size_bytes == len(content)

        with TestSessionLocal() as observer:
            row = observer.query(Artifact).filter_by(id=result.artifact_id).one()
            # The tool's request_key contract: "<operation-uuid>:<display-name>"
            # satisfies reserve_artifact's "<uuid>[:alias]" format (it would
            # otherwise 422). With no explicit display_name the workspace leaf
            # names the artifact, so the alias is the leaf too.
            assert row.request_key == f"{operation_id}:summary.txt"
            assert row.originating_operation_id == operation_id
            # The tool surface persists the same durable path as the REST door.
            assert row.workspace_path == "outputs/summary.txt"
            stored = root / "artifacts" / row.relative_storage_key
            _assert_private_regular_file(stored, content)

        # Replaying the same operation is idempotent: same artifact, no duplicate row.
        again = await workspace_register_artifact(
            WorkspaceRegisterArtifactArguments(path="outputs/summary.txt"),
            context,
            InvocationControl(),
        )
        assert again.artifact_id == result.artifact_id
        with TestSessionLocal() as observer:
            assert (
                observer.query(Artifact)
                .filter_by(conversation_id=conversation.id)
                .count()
                == 1
            )


@pytest.mark.asyncio
async def test_workspace_register_artifact_tool_refuses_foreign_conversation(
    monkeypatch, tmp_path
):
    _root, _artifact_store, workspace_store = _unified(monkeypatch, tmp_path)
    with TestSessionLocal() as db:
        _owner, owner_project, conversation = _conversation(db)
        intruder, _intruder_project, _intruder_conversation = _conversation(db)
        db.commit()
        workspace_store.write_file(conversation.id, "private.txt", "secret\n")

        # Principal does not own the conversation -> tool refuses before any write.
        mismatched = _tool_context(
            intruder, owner_project, conversation, workspace_store, _artifact_store, uuid.uuid4()
        )
        with pytest.raises(WorkspaceToolError) as caught:
            await workspace_register_artifact(
                WorkspaceRegisterArtifactArguments(path="private.txt"),
                mismatched,
                InvocationControl(),
            )
        assert caught.value.code == "workspace_unavailable"
        assert db.query(Artifact).filter_by(conversation_id=conversation.id).count() == 0


@pytest.mark.asyncio
async def test_register_keys_the_artifact_by_the_declared_alias(monkeypatch, tmp_path):
    """Review C5: a gateway tool run keys the artifact by its declared alias.

    The real capability dispatches end to end through the gateway: the
    operation records the registered artifact in ``output_artifact_ids``, and
    the artifact's ``request_key`` is the alias scope
    ``f"{operation_id}:{display_name}"`` that ``reserve_artifact`` validates
    for analysis outputs - not the fixed ``ws-tool`` sentinel.
    """
    root, artifact_store, workspace_store = _unified(monkeypatch, tmp_path)
    with TestSessionLocal() as db:
        user, project, conversation = _conversation(db)
        db.commit()
        content = b"a,b\n1,2\n"
        workspace_store.write_file(conversation.id, "out/report.csv", content.decode())
        manifest = next(
            item
            for item in list_capability_manifests()
            if item.id == "workspace_register_artifact"
        )
        ref = CapabilityRef(
            id=manifest.id,
            version=manifest.version,
            manifest_digest=manifest.manifest_digest,
        )
        execution = ExecutionConfig(
            graph_kind="chat",
            graph_version=2,
            allowed_capabilities=(ref,),
        )
        run = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            client_request_id=str(uuid.uuid4()),
            status="running",
            kind="chat",
            graph_version=2,
            fence=1,
            execution_configuration=execution.model_dump_json(),
        )
        db.add(run)
        db.flush()
        job = RunJob(
            run_id=run.id,
            fence=1,
            owner_id="register-worker",
            lease_until=datetime.now(UTC) + timedelta(minutes=5),
        )
        db.add(job)
        db.commit()
        claim = Claim(
            run_id=run.id,
            fence=1,
            lease_until=job.lease_until,
            worker_id="register-worker",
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
            credential_resolver=lambda _name: None,
            artifact_store=artifact_store,
            session_factory=TestSessionLocal,
            claim=claim,
            workspace_store=workspace_store,
        )

        result = await ToolGateway(TestSessionLocal).execute_tool(
            claim=claim,
            context=context,
            logical_call_id="model:0:register-alias",
            ref=ref,
            arguments={"path": "out/report.csv", "display_name": "report.csv"},
            control=InvocationControl(),
        )

        assert result.status == "succeeded", result.error
        operation = db.query(ToolOperation).filter_by(run_id=run.id).one()
        artifact_ids = json.loads(operation.output_artifact_ids)
        assert len(artifact_ids) == 1
        artifact = db.query(Artifact).filter_by(id=uuid.UUID(artifact_ids[0])).one()
        assert artifact.display_name == "report.csv"
        assert artifact.request_key == f"{operation.id}:report.csv"
        stored = root / "artifacts" / artifact.relative_storage_key
        _assert_private_regular_file(stored, content)


def test_tool_request_key_matches_reserve_uuid_alias_contract(monkeypatch, tmp_path):
    """The f"{operation_id}:ws-tool" shape is exactly what reserve_artifact accepts."""
    _root, artifact_store, workspace_store = _unified(monkeypatch, tmp_path)
    with TestSessionLocal() as db:
        user, _project, conversation = _conversation(db)
        db.commit()
        workspace_store.write_file(conversation.id, "contract.txt", "contract\n")

        for bad_key in ("not-a-uuid", "abc:ws-tool", f"{uuid.uuid4()}:a:b"):
            with pytest.raises(WorkspaceRegistrationError) as caught:
                register_workspace_file_as_artifact(
                    db,
                    user_id=user.id,
                    conversation_id=conversation.id,
                    relative_path="contract.txt",
                    request_key=bad_key,
                    workspace_store=workspace_store,
                    artifact_store=artifact_store,
                )
            assert caught.value.code == "invalid_idempotency_key", bad_key
            assert caught.value.status_code == 422, bad_key
            db.rollback()

        good_key = f"{uuid.uuid4()}:ws-tool"
        artifact = register_workspace_file_as_artifact(
            db,
            user_id=user.id,
            conversation_id=conversation.id,
            relative_path="contract.txt",
            request_key=good_key,
            workspace_store=workspace_store,
            artifact_store=artifact_store,
        )
        db.commit()
        assert artifact.request_key == good_key
        assert artifact.status == "ready"


def test_workspace_register_artifact_is_classified_mutating_local():
    manifests = list_capability_manifests()
    manifest = next(
        item for item in manifests if item.id == "workspace_register_artifact"
    )
    assert manifest.effect == "mutating_local"


def test_workspace_register_artifact_schema_exposes_closed_media_enum():
    from src.openship.capabilities.definitions import get_tool_definition

    schema = WorkspaceRegisterArtifactArguments.model_json_schema()
    media_schema = schema["properties"]["media_type"]
    expected = ["text/plain", "text/csv", "application/json", "image/png", "image/jpeg"]
    assert any(branch.get("enum") == expected for branch in media_schema.get("anyOf", ()))

    manifest = next(
        item for item in list_capability_manifests() if item.id == "workspace_register_artifact"
    )
    entry = get_tool_definition(manifest)
    summary_lower = entry.summary.lower()
    assert "script" in summary_lower
    assert "text/plain" in summary_lower
