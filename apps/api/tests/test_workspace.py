import uuid


def test_get_workspace(client, auth_token, request):
    """GET /api/workspace returns user's workspace info."""
    import hashlib
    test_name = request.node.name
    short_id = hashlib.md5(test_name.encode()).hexdigest()[:8]
    username = f"tuser_{short_id}"

    response = client.get("/api/workspace", headers={"Authorization": f"Bearer {auth_token}"})
    assert response.status_code == 200

    data = response.json()
    assert data["user"]["username"] == username
    assert data["workspace"]["name"] == f"{username}'s workspace"


def test_get_workspace_requires_auth(client):
    """GET /api/workspace requires authentication."""
    response = client.get("/api/workspace")
    assert response.status_code == 401


def test_list_conversations_via_workspace(client, auth_token):
    """GET /api/workspace/conversations returns user's conversations."""
    headers = {"Authorization": f"Bearer {auth_token}"}

    # Phase 2: must create conversation explicitly (no auto-creation)
    conv_resp = client.post("/api/conversations", json={"title": "New Conversation"}, headers=headers)
    assert conv_resp.status_code == 201
    conv_id = conv_resp.json()["id"]

    resp = client.post(
        f"/api/runs/{conv_id}/turns",
        json={"content": "Test message", "client_request_id": str(uuid.uuid4())},
        headers=headers,
    )
    assert resp.status_code == 202

    # Now list conversations via workspace endpoint
    response = client.get("/api/workspace/conversations", headers=headers)
    assert response.status_code == 200
    data = response.json()
    assert len(data) >= 1
    listed = {row["id"]: row for row in data}
    assert conv_id in listed, "the conversation the turn belongs to is listed"
    assert listed[conv_id]["message_count"] >= 1, "the turn's own message is counted"


def test_list_conversations_via_workspace_empty(client, auth_token):
    """GET /api/workspace/conversations returns empty list if no conversations."""
    response = client.get("/api/workspace/conversations", headers={"Authorization": f"Bearer {auth_token}"})
    assert response.status_code == 200
    assert response.json() == []


def test_list_conversations_via_workspace_requires_auth(client):
    """GET /api/workspace/conversations requires authentication."""
    response = client.get("/api/workspace/conversations")
    assert response.status_code == 401


def test_conversation_workspace_get_creates_no_row_and_commits_nothing(monkeypatch, tmp_path):
    """The workspace summary GET is a pure read (review E4).

    Before this door changed, a missing `ConversationWorkspace` row was created
    by the GET, which made every browser read a write transaction that took the
    conversation row for update. A missing row is now a 503, and the row is
    created by `create_conversation` (plus the maintenance backfill).
    """
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.openship.artifacts.filesystem import LocalArtifactStore
    from src.openship.auth.models import User
    from src.openship.auth.routes import require_jwt
    from src.openship.chat.models import Conversation
    from src.openship.config import settings
    from src.openship.database.session import get_db
    from src.openship.workspace import routes as workspace_routes
    from src.openship.workspace.models import ConversationWorkspace, Project
    from src.openship.workspace.routes import router as workspace_router
    from tests.conftest import TestSessionLocal

    with TestSessionLocal() as db:
        suffix = uuid.uuid4().hex
        user = User(
            username=f"read_only_{suffix[:10]}",
            email=f"read_only_{suffix}@example.test",
            password_hash="fixture-hash",
        )
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name="Read-only fixture")
        db.add(project)
        db.flush()
        conversation = Conversation(
            user_id=user.id, project_id=project.id, title="Read-only conversation"
        )
        db.add(conversation)
        db.commit()

        # A healthy, configured storage root: the only reason for the GET to
        # refuse is the absent row, not a broken volume.
        storage_id = uuid.uuid4()
        artifact_root = tmp_path / "read-only-artifacts"
        LocalArtifactStore(artifact_root, storage_id).initialize()
        monkeypatch.setattr(settings, "artifact_root", artifact_root)
        monkeypatch.setattr(settings, "artifact_storage_id", storage_id)

        ensure_calls: list = []
        commit_calls: list = []
        real_ensure = getattr(workspace_routes, "ensure_workspace", None)

        def ensure_spy(*args, **kwargs):
            ensure_calls.append(args)
            return real_ensure(*args, **kwargs)

        # `raising=False`: the read-only GET has no reason to import the write
        # door at all, so the spy stays inert once the route stops using it.
        monkeypatch.setattr(
            workspace_routes, "ensure_workspace", ensure_spy, raising=False
        )
        monkeypatch.setattr(db, "commit", lambda *args, **kwargs: commit_calls.append(args))

        app = FastAPI()
        app.include_router(workspace_router)
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[require_jwt] = lambda: user
        client = TestClient(app)

        response = client.get(f"/api/conversations/{conversation.id}/workspace")

        assert response.status_code == 503, response.text
        assert response.json()["detail"]["error"]["code"] == "workspace_unavailable"
        assert ensure_calls == [], "the GET must not run the creating door"
        assert commit_calls == [], "the GET must not commit"
        assert (
            db.query(ConversationWorkspace)
            .filter_by(conversation_id=conversation.id)
            .first()
            is None
        )


def test_file_routes_run_the_store_calls_off_the_event_loop(monkeypatch, tmp_path):
    """The slice read and the download's verified open run in a worker thread."""
    import threading

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.openship.auth.models import User
    from src.openship.auth.routes import require_jwt
    from src.openship.chat.models import Conversation
    from src.openship.config import settings
    from src.openship.database.session import get_db
    from src.openship.workspace import routes as workspace_routes
    from src.openship.workspace.models import Project
    from src.openship.workspace.routes import router as workspace_router
    from src.openship.workspace.store import ConversationWorkspaceStore
    from tests.conftest import TestSessionLocal

    with TestSessionLocal() as db:
        suffix = uuid.uuid4().hex
        user = User(
            username=f"offload_{suffix[:10]}",
            email=f"offload_{suffix}@example.test",
            password_hash="fixture-hash",
        )
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name="Offload fixture")
        db.add(project)
        db.flush()
        conversation = Conversation(
            user_id=user.id, project_id=project.id, title="Offload conversation"
        )
        db.add(conversation)
        db.commit()

        workspace_root = tmp_path / "workspaces"
        workspace_root.mkdir()
        monkeypatch.setattr(settings, "workspace_root", workspace_root)
        store = ConversationWorkspaceStore(workspace_root)
        store.write_file(conversation.id, "notes/a.md", "hello\nworld\n")

        app = FastAPI()
        app.include_router(workspace_router)
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[require_jwt] = lambda: user
        client = TestClient(app)

        route_threads: list[str] = []
        read_threads: list[str] = []
        open_threads: list[str] = []

        real_require = workspace_routes._require_owned_conversation
        real_read = ConversationWorkspaceStore.read_file
        real_open = workspace_routes._open_verified_download

        def require_spy(*args, **kwargs):
            route_threads.append(threading.current_thread().name)
            return real_require(*args, **kwargs)

        def read_spy(self, *args, **kwargs):
            read_threads.append(threading.current_thread().name)
            return real_read(self, *args, **kwargs)

        def open_spy(*args, **kwargs):
            open_threads.append(threading.current_thread().name)
            return real_open(*args, **kwargs)

        monkeypatch.setattr(
            workspace_routes, "_require_owned_conversation", require_spy
        )
        monkeypatch.setattr(ConversationWorkspaceStore, "read_file", read_spy)
        monkeypatch.setattr(workspace_routes, "_open_verified_download", open_spy)

        slice_resp = client.get(
            f"/api/conversations/{conversation.id}/workspace/file",
            params={"path": "notes/a.md"},
        )
        assert slice_resp.status_code == 200, slice_resp.text
        assert slice_resp.json()["content"] == "1: hello\n2: world"

        download_resp = client.get(
            f"/api/conversations/{conversation.id}/workspace/download",
            params={"path": "notes/a.md"},
        )
        assert download_resp.status_code == 200, download_resp.text
        assert download_resp.content == b"hello\nworld\n"

        # `_require_owned_conversation` runs inside the async route body, on the
        # event loop; the store calls must have run elsewhere (the to_thread pool).
        assert route_threads
        assert read_threads and set(read_threads).isdisjoint(route_threads)
        assert open_threads and set(open_threads).isdisjoint(route_threads)
        assert all("asyncio" in name for name in read_threads + open_threads)


def test_workspace_has_no_relative_root_layout():
    """The stored `relative_root` layout is dead (review E1).

    One conversation has one tree, `<workspace_root>/<conversation-id>`, and every
    door resolves it through `store.conversation_dir`. The stored path string was a
    second identity for the same tree, and the only code that read it was the branch
    that rebuilt a conversation whose stored root no longer matched — a rebuild the
    tree layout can no longer express. Alembic `planning050` drops the column.
    """
    from src.openship.workspace.models import ConversationWorkspace
    from src.openship.workspace.schemas import WorkspaceSummary

    assert "relative_root" not in ConversationWorkspace.__table__.columns
    assert "relative_root" not in WorkspaceSummary.model_fields
