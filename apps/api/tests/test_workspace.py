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


def test_list_dir_reports_hidden_entries(tmp_path):
    """Entries the reserved filters skip are counted, not silently dropped (review E7).

    A crashed write leaves a `.openship-tmp-*` file that keeps eating quota, and
    the lock file and any symlink are invisible for the same reason: the model
    sees a tree with free space it cannot list. The count is what the walk's
    filters skipped, so a listing that says "2 entries, 3 hidden" is a complete
    statement about the directory.
    """
    import os

    from src.openship.workspace.posix import _LOCK_NAME, _TMP_PREFIX
    from src.openship.workspace.store import ConversationWorkspaceStore

    root = tmp_path / "workspaces"
    root.mkdir(mode=0o700)
    store = ConversationWorkspaceStore(root)
    conversation_id = uuid.uuid4()
    store.write_file(conversation_id, "notes/a.md", "hello\n")

    conv_dir = store.conversation_dir(conversation_id)
    os.symlink("notes", conv_dir / "notes_link")
    (conv_dir / f"{_TMP_PREFIX}crashed-write").write_text("leftover", encoding="utf-8")
    assert (conv_dir / _LOCK_NAME).is_file()

    listed = store.list_dir(conversation_id, ".", depth=2, limit=100)

    assert listed["hidden_entries"] == 3
    listed_paths = [entry["path"] for entry in listed["entries"]]
    assert listed_paths == ["notes", "notes/a.md"]
    assert _LOCK_NAME not in listed_paths
    assert not any(name.startswith(_TMP_PREFIX) for name in listed_paths)
    assert "notes_link" not in listed_paths


def test_workspace_summary_reports_fs_usage(monkeypatch, tmp_path):
    """The summary reports the tree's bytes and files beside the quota counters.

    Quota counters are what the artifact door reserved; they say nothing about
    the working tree the model writes. `fs_bytes`/`fs_files` are
    `store.conversation_usage`, so the numbers the panel shows are the numbers a
    write is checked against, from one walk per summary build.
    """
    from src.openship.artifacts.filesystem import LocalArtifactStore
    from src.openship.auth.models import User
    from src.openship.chat.models import Conversation
    from src.openship.config import settings
    from src.openship.workspace.models import Project
    from src.openship.workspace.service import ensure_workspace, read_workspace
    from src.openship.workspace.store import ConversationWorkspaceStore
    from tests.conftest import TestSessionLocal

    workspace_root = tmp_path / "workspaces"
    workspace_root.mkdir(mode=0o700)
    monkeypatch.setattr(settings, "workspace_root", workspace_root)
    workspace_store = ConversationWorkspaceStore(workspace_root)

    artifact_root = tmp_path / "artifacts"
    storage_id = uuid.uuid4()
    LocalArtifactStore(artifact_root, storage_id).initialize()
    monkeypatch.setattr(settings, "artifact_root", artifact_root)
    monkeypatch.setattr(settings, "artifact_storage_id", storage_id)

    with TestSessionLocal() as db:
        suffix = uuid.uuid4().hex
        user = User(
            username=f"fs_usage_{suffix[:10]}",
            email=f"fs_usage_{suffix}@example.test",
            password_hash="fixture-hash",
        )
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name="FS usage fixture")
        db.add(project)
        db.flush()
        conversation = Conversation(
            user_id=user.id, project_id=project.id, title="FS usage conversation"
        )
        db.add(conversation)
        db.commit()

        workspace_store.write_file(conversation.id, "notes/a.md", "hello\n")
        workspace_store.write_file(conversation.id, "notes/b.md", "world!\n")
        expected = workspace_store.conversation_usage(conversation.id)
        assert expected == (len(b"hello\n") + len(b"world!\n"), 2)

        artifact_store = LocalArtifactStore(artifact_root, storage_id)
        summary = ensure_workspace(db, user.id, conversation.id, artifact_store)
        db.commit()

        assert (summary.fs_bytes, summary.fs_files) == expected
        # The quota counters keep their meaning: the artifact door's ledger.
        assert summary.quota.max_bytes == settings.artifact_conversation_quota_bytes
        assert summary.quota.committed_bytes == 0

        payload = read_workspace(db, user.id, conversation.id, artifact_store)
        assert payload["fs_bytes"] == expected[0]
        assert payload["fs_files"] == expected[1]


def test_workspace_summary_survives_an_unreadable_tree(monkeypatch, tmp_path):
    """A missing workspace root reports zero usage instead of failing the summary.

    The GET door has to stay a read that answers: an unmounted volume is a zero
    usage report next to a status that says what is wrong, not a 500.
    """
    from src.openship.artifacts.filesystem import LocalArtifactStore
    from src.openship.auth.models import User
    from src.openship.chat.models import Conversation
    from src.openship.config import settings
    from src.openship.workspace.models import Project
    from src.openship.workspace.service import ensure_workspace
    from tests.conftest import TestSessionLocal

    monkeypatch.setattr(settings, "workspace_root", tmp_path / "unmounted")
    artifact_root = tmp_path / "artifacts"
    storage_id = uuid.uuid4()
    LocalArtifactStore(artifact_root, storage_id).initialize()
    monkeypatch.setattr(settings, "artifact_root", artifact_root)
    monkeypatch.setattr(settings, "artifact_storage_id", storage_id)

    with TestSessionLocal() as db:
        suffix = uuid.uuid4().hex
        user = User(
            username=f"fs_zero_{suffix[:10]}",
            email=f"fs_zero_{suffix}@example.test",
            password_hash="fixture-hash",
        )
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name="Zero usage fixture")
        db.add(project)
        db.flush()
        conversation = Conversation(
            user_id=user.id, project_id=project.id, title="Zero usage conversation"
        )
        db.add(conversation)
        db.commit()

        summary = ensure_workspace(
            db, user.id, conversation.id, LocalArtifactStore(artifact_root, storage_id)
        )

        assert (summary.fs_bytes, summary.fs_files) == (0, 0)
        assert summary.status == "available"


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


def test_artifact_workspace_path_column_is_durable_and_nullable():
    """The registration door's path lives in its own nullable column.

    `Artifact.provenance` is prompt-derived text (the execution publication
    fills it) and must never ride a list payload, so the workspace path
    cannot share that column: it gets a dedicated nullable column that only
    `register_workspace_file_as_artifact` fills, and `ArtifactSummary`
    exposes it as `workspace_path` - null for every other artifact.
    """
    from src.openship.artifacts.contracts import ArtifactSummary
    from src.openship.artifacts.models import Artifact

    columns = Artifact.__table__.columns
    assert "workspace_path" in columns
    assert columns["workspace_path"].nullable is True
    assert "workspace_path" in ArtifactSummary.model_fields
    assert ArtifactSummary.model_fields["workspace_path"].default is None


def test_alembic_chain_has_a_single_head_at_planning051():
    """The workspace-path addition is the single linear chain head."""
    from pathlib import Path

    from alembic.script import ScriptDirectory

    api_root = Path(__file__).parents[1]
    scripts = ScriptDirectory(str(api_root / "alembic"))
    assert scripts.get_heads() == ["planning051"]
    assert len(list((api_root / "alembic" / "versions").glob("[0-9]*.py"))) == 51
