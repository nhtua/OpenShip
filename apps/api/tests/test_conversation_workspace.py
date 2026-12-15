"""Conversation workspaces lazily bind existing immutable snapshots."""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.openship.artifacts.filesystem import LocalArtifactStore
from src.openship.artifacts.models import Artifact
from src.openship.auth.models import User
from src.openship.auth.routes import require_jwt
from src.openship.chat.models import Conversation
from src.openship.config import settings
from src.openship.database.session import get_db
from src.openship.workspace import routes
from src.openship.workspace.models import ConversationWorkspace, Project
from src.openship.workspace.routes import (
    get_conversation_workspace,
    list_conversation_workspace_tree,
)
from src.openship.workspace.routes import router as workspace_router
from src.openship.workspace.service import ensure_workspace
from src.openship.workspace.store import ConversationWorkspaceStore
from tests.conftest import TestSessionLocal


def _conversation(db):
    suffix = uuid.uuid4().hex
    user = User(
        username=f"workspace_{suffix[:10]}",
        email=f"workspace_{suffix}@example.test",
        password_hash="fixture-hash",
    )
    db.add(user)
    db.flush()
    project = Project(owner_user_id=user.id, name="Workspace fixture")
    db.add(project)
    db.flush()
    conversation = Conversation(
        user_id=user.id,
        project_id=project.id,
        title="Existing conversation",
    )
    db.add(conversation)
    db.flush()
    return user, project, conversation


def test_workspace_is_lazy_stable_and_does_not_rewrite_existing_artifacts(tmp_path):
    with TestSessionLocal() as db:
        user, project, conversation = _conversation(db)
        artifact_id = uuid.uuid4()
        storage_key = (
            f"projects/{project.id}/conversations/{conversation.id}/"
            f"artifacts/{artifact_id}/content"
        )
        artifact = Artifact(
            id=artifact_id,
            project_id=project.id,
            conversation_id=conversation.id,
            kind="upload",
            media_type="text/plain",
            display_name="existing.txt",
            size_bytes=3,
            sha256="a" * 64,
            relative_storage_key=storage_key,
            status="ready",
            source="upload",
            mutability="immutable",
        )
        db.add(artifact)
        db.flush()
        store = LocalArtifactStore(tmp_path / "artifacts", uuid.uuid4())
        store.initialize()

        assert db.query(ConversationWorkspace).filter_by(conversation_id=conversation.id).first() is None
        first = ensure_workspace(db, user.id, conversation.id, store)
        first_id = first.id
        db.commit()

        conversation.title = "Retitled after a model change"
        second = ensure_workspace(db, user.id, conversation.id, store)
        db.commit()

        assert second.id == first_id
        assert second.status == "available"
        assert second.created_at is not None
        assert second.storage_id == store.storage_id
        assert second.conversation_id == conversation.id
        # The row stores no tree path, and ensure_workspace creates no directories:
        # the legacy layout directory stays absent under the artifact root.
        assert not (
            store.root / f"projects/{project.id}/conversations/{conversation.id}"
        ).exists()
        retained = db.query(Artifact).filter_by(id=artifact_id).one()
        assert retained.relative_storage_key == storage_key
        assert retained.sha256 == "a" * 64
        assert retained.status == "ready"


def test_create_conversation_creates_the_workspace_row(monkeypatch, tmp_path):
    """`POST /conversations` binds the workspace row in its own transaction (review E5).

    The row used to appear on the first workspace GET. The GET is read-only now,
    so the creation door is the conversation insert itself.
    """
    import asyncio

    from src.openship.chat.routes import ConversationCreateRequest, create_conversation

    with TestSessionLocal() as db:
        user, project, _seeded = _conversation(db)
        db.commit()
        storage_id = uuid.uuid4()
        root = tmp_path / "create-conversation-store"
        LocalArtifactStore(root, storage_id).initialize()
        monkeypatch.setattr(settings, "artifact_root", root)
        monkeypatch.setattr(settings, "artifact_storage_id", storage_id)

        commits: list = []
        real_commit = db.commit
        monkeypatch.setattr(db, "commit", lambda *a, **k: (commits.append(a), real_commit()))

        created = asyncio.run(
            create_conversation(ConversationCreateRequest(title="Bound at creation"), db, user)
        )

        assert len(commits) == 1, "the conversation and its workspace commit together"
        workspace = (
            db.query(ConversationWorkspace)
            .filter_by(conversation_id=uuid.UUID(created.id))
            .one()
        )
        assert workspace.status == "available"
        assert workspace.storage_id == storage_id
        assert workspace.project_id == project.id


def test_missing_storage_is_reported_without_creating_a_replacement(tmp_path):
    with TestSessionLocal() as db:
        user, _project, conversation = _conversation(db)
        root = tmp_path / "missing-artifacts"
        store = LocalArtifactStore(root, uuid.uuid4())

        workspace = ensure_workspace(db, user.id, conversation.id, store)
        db.commit()

        assert workspace.status == "unavailable"
        assert not root.exists()


def test_workspace_is_not_created_for_a_conversation_owned_by_another_user(tmp_path):
    with TestSessionLocal() as db:
        _user, _project, conversation = _conversation(db)
        store = LocalArtifactStore(tmp_path / "artifacts", uuid.uuid4())
        store.initialize()

        import pytest

        from src.openship.workspace.service import WorkspaceServiceError

        with pytest.raises(WorkspaceServiceError) as caught:
            ensure_workspace(db, uuid.uuid4(), conversation.id, store)
        assert caught.value.code == "conversation_not_found"
        assert db.query(ConversationWorkspace).filter_by(conversation_id=conversation.id).first() is None


@pytest.mark.asyncio
async def test_conversation_workspace_route_returns_safe_association_and_file_page(
    monkeypatch, tmp_path
):
    with TestSessionLocal() as db:
        user, project, conversation = _conversation(db)
        storage_id = uuid.uuid4()
        root = tmp_path / "route-artifacts"
        LocalArtifactStore(root, storage_id).initialize()
        monkeypatch.setattr(settings, "artifact_root", root)
        monkeypatch.setattr(settings, "artifact_storage_id", storage_id)
        for artifact_id in (uuid.uuid4(), uuid.uuid4()):
            db.add(
                Artifact(
                    id=artifact_id,
                    project_id=project.id,
                    conversation_id=conversation.id,
                    kind="upload",
                    media_type="text/plain",
                    display_name="duplicate-name.txt",
                    size_bytes=1,
                    sha256="a" * 64,
                    relative_storage_key=(
                        f"projects/{project.id}/conversations/{conversation.id}/"
                        f"artifacts/{artifact_id}/content"
                    ),
                    status="ready",
                    source="upload",
                    mutability="immutable",
                )
            )
        db.commit()

        # The row is created by the conversation door, not by the GET.
        ensure_workspace(db, user.id, conversation.id, LocalArtifactStore(root, storage_id))
        db.commit()

        response = await get_conversation_workspace(
            str(conversation.id), limit=1, cursor=None, db=db, user=user
        )
        next_page = await get_conversation_workspace(
            str(conversation.id),
            limit=1,
            cursor=response["files"]["next_cursor"],
            db=db,
            user=user,
        )

        assert response["workspace"]["conversation_id"] == str(conversation.id)
        assert response["workspace"]["project_id"] == str(project.id)
        assert response["workspace"]["status"] == "available"
        assert str(root) not in str(response)
        assert len(response["files"]["items"]) == 1
        assert response["files"]["next_cursor"]
        assert len(next_page["files"]["items"]) == 1
        assert next_page["files"]["items"][0]["id"] != response["files"]["items"][0]["id"]
        assert response["files"]["items"][0]["name"] == "duplicate-name.txt"


@pytest.mark.asyncio
async def test_archived_conversation_workspace_remains_readable(monkeypatch, tmp_path):
    with TestSessionLocal() as db:
        user, project, conversation = _conversation(db)
        project.archived_at = datetime.now(UTC)
        conversation.archived_at = datetime.now(UTC)
        db.commit()
        storage_id = uuid.uuid4()
        store_root = tmp_path / "archived-workspace"
        LocalArtifactStore(store_root, storage_id).initialize()
        monkeypatch.setattr("src.openship.workspace.routes.configured_store", lambda: LocalArtifactStore(store_root, storage_id))
        ensure_workspace(db, user.id, conversation.id, LocalArtifactStore(store_root, storage_id))
        db.commit()

        response = await get_conversation_workspace(
            str(conversation.id), limit=20, cursor=None, db=db, user=user
        )

        assert response["workspace"]["conversation_id"] == str(conversation.id)
        assert response["workspace"]["project_id"] == str(project.id)
        assert response["workspace"]["status"] == "available"


def _make_workspace_client(db, user=None) -> TestClient:
    app = FastAPI()
    app.include_router(workspace_router)
    app.dependency_overrides[get_db] = lambda: db
    if user is not None:
        app.dependency_overrides[require_jwt] = lambda: user
    return TestClient(app)


def _setup_workspace_store(monkeypatch, tmp_path) -> ConversationWorkspaceStore:
    ws_root = tmp_path / "workspaces"
    ws_root.mkdir()
    monkeypatch.setattr(settings, "workspace_root", ws_root)
    return ConversationWorkspaceStore(ws_root)


def test_workspace_tree_file_and_download_routes(monkeypatch, tmp_path):
    with TestSessionLocal() as db:
        user, _project, conversation = _conversation(db)
        db.commit()
        store = _setup_workspace_store(monkeypatch, tmp_path)
        client = _make_workspace_client(db, user)

        # Empty conversation directory lists cleanly at root.
        empty_resp = client.get(f"/api/conversations/{conversation.id}/workspace/tree")
        assert empty_resp.status_code == 200
        assert empty_resp.json() == {
            "path": ".",
            "entries": [],
            "truncated": False,
            "next_cursor": None,
            "hidden_entries": 0,
        }

        # The lock file the write below materializes is hidden, and counted.
        store.write_file(conversation.id, "README.md", "line1\nline2\nline3\nline4\nline5\n")
        hidden_resp = client.get(f"/api/conversations/{conversation.id}/workspace/tree")
        assert hidden_resp.status_code == 200
        assert hidden_resp.json()["hidden_entries"] == 1
        assert all(
            entry["name"] != ".workspace-lock" for entry in hidden_resp.json()["entries"]
        )
        store.write_file(conversation.id, "src/app.py", "print('hello')\nprint('world')\n")
        # Unified layout: conversation trees live under <root>/<subdir>/<conv_id>
        # with subdir defaulting to "workspaces", not directly under the root.
        bin_dir = store.conversation_dir(conversation.id) / "data"
        bin_dir.mkdir(parents=True, exist_ok=True)
        assert bin_dir.parent == store.root / "workspaces" / str(conversation.id)
        assert not (store.root / str(conversation.id)).exists()
        raw_bytes = b"\x00\x01\xffhello-binary"
        (bin_dir / "blob.bin").write_bytes(raw_bytes)

        # Tree with depth & cursor pagination.
        page1 = client.get(
            f"/api/conversations/{conversation.id}/workspace/tree",
            params={"path": ".", "depth": 2, "limit": 2},
        )
        assert page1.status_code == 200
        body1 = page1.json()
        assert body1["path"] == "."
        assert len(body1["entries"]) == 2
        assert body1["truncated"] is True
        assert body1["next_cursor"] is not None

        page2 = client.get(
            f"/api/conversations/{conversation.id}/workspace/tree",
            params={"path": ".", "depth": 2, "limit": 10, "cursor": body1["next_cursor"]},
        )
        assert page2.status_code == 200
        body2 = page2.json()
        assert body2["truncated"] is False
        assert body2["next_cursor"] is None
        all_paths = [e["path"] for e in body1["entries"] + body2["entries"]]
        assert all_paths == ["README.md", "data", "data/blob.bin", "src", "src/app.py"]

        # File slice (line range + max_bytes + binary refusal).
        file_resp = client.get(
            f"/api/conversations/{conversation.id}/workspace/file",
            params={"path": "README.md", "start_line": 2, "max_lines": 2},
        )
        assert file_resp.status_code == 200
        file_body = file_resp.json()
        assert file_body["path"] == "README.md"
        assert file_body["start_line"] == 2
        assert file_body["end_line"] == 3
        assert file_body["total_lines"] == 5
        assert file_body["truncated"] is True
        assert file_body["content"] == "2: line2\n3: line3"
        assert len(file_body["sha256"]) == 64

        byte_limited = client.get(
            f"/api/conversations/{conversation.id}/workspace/file",
            params={"path": "README.md", "start_line": 1, "max_lines": 10, "max_bytes": 10},
        )
        assert byte_limited.status_code == 200
        assert byte_limited.json()["truncated"] is True
        assert byte_limited.json()["content"] == "1: line1"

        binary_resp = client.get(
            f"/api/conversations/{conversation.id}/workspace/file",
            params={"path": "data/blob.bin"},
        )
        assert binary_resp.status_code == 422
        assert binary_resp.json()["detail"]["error"]["code"] == "binary_file"

        # Download streams exact regular file bytes with security headers.
        dl_resp = client.get(
            f"/api/conversations/{conversation.id}/workspace/download",
            params={"path": "data/blob.bin"},
        )
        assert dl_resp.status_code == 200
        assert dl_resp.content == raw_bytes
        assert dl_resp.headers["content-disposition"].startswith('attachment; filename="blob.bin"')
        assert dl_resp.headers["x-content-type-options"] == "nosniff"
        assert dl_resp.headers["content-length"] == str(len(raw_bytes))


def test_workspace_ro_routes_refuse_traversal_and_symlinks(monkeypatch, tmp_path):
    with TestSessionLocal() as db:
        user, project, conversation = _conversation(db)
        db.commit()
        store = _setup_workspace_store(monkeypatch, tmp_path)
        client = _make_workspace_client(db, user)

        outside_file = tmp_path / "outside.txt"
        outside_file.write_text("top-secret", encoding="utf-8")
        store.write_file(conversation.id, "sub/inside.txt", "safe\n")

        # Plant at the REAL store path (<root>/workspaces/<conv_id>), never the
        # legacy flat path, so the plants land and the ROUTE does the refusing.
        conv_dir = store.ensure_conversation_dir(conversation.id)
        (conv_dir / "escape-file.txt").symlink_to(outside_file)
        (conv_dir / "escape-dir").symlink_to(tmp_path)
        os.link(conv_dir / "sub" / "inside.txt", conv_dir / "hardlink.txt")
        # The plants must really exist, or the refusals below would be vacuous.
        assert (conv_dir / "escape-file.txt").is_symlink()
        assert (conv_dir / "escape-dir").is_symlink()
        assert (conv_dir / "hardlink.txt").is_file()

        # Tree hides symlinks and refuses traversal / symlinked subpaths.
        tree_ok = client.get(
            f"/api/conversations/{conversation.id}/workspace/tree",
            params={"depth": 2},
        )
        assert tree_ok.status_code == 200
        assert [e["path"] for e in tree_ok.json()["entries"]] == ["sub"]

        for bad_path in ("../outside", "/etc/passwd", "sub\\inside.txt", "sub/../sub"):
            for endpoint in ("tree", "file", "download"):
                resp = client.get(
                    f"/api/conversations/{conversation.id}/workspace/{endpoint}",
                    params={"path": bad_path},
                )
                assert resp.status_code == 422
                assert resp.json()["detail"]["error"]["code"] == "invalid_path"

        for endpoint in ("file", "download"):
            dot_resp = client.get(
                f"/api/conversations/{conversation.id}/workspace/{endpoint}",
                params={"path": "."},
            )
            assert dot_resp.status_code == 422
            assert dot_resp.json()["detail"]["error"]["code"] == "invalid_path"

        # Symlink refusals across tree, file, download.
        tree_sym = client.get(
            f"/api/conversations/{conversation.id}/workspace/tree",
            params={"path": "escape-dir"},
        )
        assert tree_sym.status_code == 422
        assert tree_sym.json()["detail"]["error"]["code"] == "symlink_not_allowed"

        for sym_path in ("escape-file.txt", "escape-dir/outside.txt"):
            for endpoint in ("file", "download"):
                resp = client.get(
                    f"/api/conversations/{conversation.id}/workspace/{endpoint}",
                    params={"path": sym_path},
                )
                assert resp.status_code == 422
                assert resp.json()["detail"]["error"]["code"] == "symlink_not_allowed"

        # Hardlink refusal on file and download.
        for endpoint in ("file", "download"):
            hl_resp = client.get(
                f"/api/conversations/{conversation.id}/workspace/{endpoint}",
                params={"path": "hardlink.txt"},
            )
            assert hl_resp.status_code == 422
            assert hl_resp.json()["detail"]["error"]["code"] == "not_regular_file"

        # Directory and missing-file refusals.
        dir_dl = client.get(
            f"/api/conversations/{conversation.id}/workspace/download",
            params={"path": "sub"},
        )
        assert dir_dl.status_code == 422
        assert dir_dl.json()["detail"]["error"]["code"] == "is_a_directory"

        missing_dl = client.get(
            f"/api/conversations/{conversation.id}/workspace/download",
            params={"path": "missing.txt"},
        )
        assert missing_dl.status_code == 404
        assert missing_dl.json()["detail"]["error"]["code"] == "path_not_found"

        # Sibling-conversation isolation: a second conversation owned by the
        # SAME user never leaks into this conversation's routes.
        sibling = Conversation(
            user_id=user.id,
            project_id=project.id,
            title="Sibling conversation",
        )
        db.add(sibling)
        db.commit()
        store.write_file(sibling.id, "sibling-secret.txt", "not yours\n")

        sibling_tree = client.get(f"/api/conversations/{sibling.id}/workspace/tree")
        assert sibling_tree.status_code == 200
        assert [e["path"] for e in sibling_tree.json()["entries"]] == [
            "sibling-secret.txt"
        ]
        leak = client.get(
            f"/api/conversations/{conversation.id}/workspace/download",
            params={"path": "sibling-secret.txt"},
        )
        assert leak.status_code == 404
        assert leak.json()["detail"]["error"]["code"] == "path_not_found"
        own_tree = client.get(
            f"/api/conversations/{conversation.id}/workspace/tree",
            params={"depth": 2},
        )
        assert own_tree.status_code == 200
        assert [e["path"] for e in own_tree.json()["entries"]] == ["sub"]


def test_workspace_ro_routes_enforce_auth_and_cross_user_404(monkeypatch, tmp_path):
    with TestSessionLocal() as db:
        owner, _owner_project, conversation = _conversation(db)
        other_user, _other_project, _other_conv = _conversation(db)
        db.commit()
        store = _setup_workspace_store(monkeypatch, tmp_path)
        store.write_file(conversation.id, "notes.txt", "private owner note\n")

        # Unauthenticated requests are rejected.
        unauth_client = _make_workspace_client(db, user=None)
        for endpoint, params in (
            ("tree", {}),
            ("file", {"path": "notes.txt"}),
            ("download", {"path": "notes.txt"}),
        ):
            unauth_resp = unauth_client.get(
                f"/api/conversations/{conversation.id}/workspace/{endpoint}",
                params=params,
            )
            assert unauth_resp.status_code in (401, 403)

        # Cross-user access returns 404 conversation_not_found.
        other_client = _make_workspace_client(db, user=other_user)
        for endpoint, params in (
            ("tree", {}),
            ("file", {"path": "notes.txt"}),
            ("download", {"path": "notes.txt"}),
        ):
            cross_resp = other_client.get(
                f"/api/conversations/{conversation.id}/workspace/{endpoint}",
                params=params,
            )
            assert cross_resp.status_code == 404
            assert cross_resp.json()["detail"]["error"]["code"] == "conversation_not_found"

        # Owner succeeds; invalid UUID returns 422.
        owner_client = _make_workspace_client(db, user=owner)
        ok_resp = owner_client.get(
            f"/api/conversations/{conversation.id}/workspace/file",
            params={"path": "notes.txt"},
        )
        assert ok_resp.status_code == 200
        assert ok_resp.json()["content"] == "1: private owner note"

        bad_id = owner_client.get("/api/conversations/not-a-uuid/workspace/tree")
        assert bad_id.status_code == 422
        assert bad_id.json()["detail"]["error"]["code"] == "invalid_conversation_id"


@pytest.mark.asyncio
async def test_workspace_tree_route_runs_the_walk_off_the_event_loop(monkeypatch):
    """The tree route answers the browser on every workspace event, so its walk runs in a thread.

    `list_dir` collects the whole tree before applying `limit`; on the event loop
    that walk stalls every other request in the process for its duration.
    """

    def owned(_db, _user_id, conversation_id):
        return SimpleNamespace(id=uuid.UUID(conversation_id))

    class SlowStore:
        def list_dir(self, *_args, **_kwargs):
            time.sleep(0.3)
            return {"path": ".", "entries": [], "truncated": False, "next_cursor": None}

    monkeypatch.setattr(routes, "_require_owned_conversation", owned)
    monkeypatch.setattr(routes, "configured_workspace_store", lambda: SlowStore())

    ticks = 0
    stop = asyncio.Event()

    async def ticker():
        nonlocal ticks
        while not stop.is_set():
            await asyncio.sleep(0.02)
            ticks += 1

    task = asyncio.create_task(ticker())
    result = await list_conversation_workspace_tree(
        str(uuid.uuid4()),
        path=".",
        depth=5,
        limit=500,
        cursor=None,
        db=None,
        user=SimpleNamespace(id=uuid.uuid4()),
    )
    stop.set()
    await task

    assert result["entries"] == []
    assert ticks >= 5, "the tree walk blocked the event loop"
