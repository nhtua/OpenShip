"""Runtime workspace-store construction binds the unified-root storage identity.

The unified root is the `.storage-id` anchor shared with artifact storage, so a
store built from `settings` must carry the configured identity: a `WORKSPACE_ROOT`
repointed at another installation's tree then fails `verify()` on every door that
builds it (HTTP, registration, the sync consumer, the worker, sandbox create)
instead of being listed, written, or purged. Under the `ARTIFACT_ROOT` override the
anchor moves with the artifact store, so the workspace tree stays unbound - the
layout the override documents.
"""

from __future__ import annotations

import uuid

import pytest

from src.openship.artifacts.filesystem import LocalArtifactStore
from src.openship.config import settings
from src.openship.messaging.workspace_sync_consumer import default_workspace_store
from src.openship.workspace import registration
from src.openship.workspace.factory import build_workspace_store
from src.openship.workspace.routes import configured_workspace_store
from src.openship.workspace.store import WorkspaceStoreError


def _unified_root(tmp_path, monkeypatch, *, override=False):
    """Anchor a storage root and wire it into `settings`; return its identity."""
    identity = uuid.uuid4()
    root = tmp_path / "storage"
    root.mkdir(parents=True, exist_ok=True)
    if override:
        artifact_root = tmp_path / "override-artifacts"
        artifact_store = LocalArtifactStore(artifact_root, identity)
    else:
        artifact_root = root / "artifacts"
        artifact_store = LocalArtifactStore(artifact_root, identity, anchor_root=root)
    artifact_store.initialize()
    monkeypatch.setattr(settings, "workspace_root", root)
    monkeypatch.setattr(settings, "artifact_root", artifact_root if override else None)
    monkeypatch.setattr(settings, "artifact_storage_id", identity)
    return identity, root


def test_configured_store_carries_the_configured_identity(tmp_path, monkeypatch):
    identity, _root = _unified_root(tmp_path, monkeypatch)

    store = configured_workspace_store()

    assert store.storage_id == identity
    store.verify()


def test_configured_store_refuses_a_workspace_root_from_another_installation(
    tmp_path, monkeypatch
):
    _identity, _root = _unified_root(tmp_path, monkeypatch)
    foreign = tmp_path / "foreign-install"
    foreign.mkdir()
    (foreign / ".storage-id").write_text(f"{uuid.uuid4()}\n", encoding="ascii")
    (foreign / "workspaces").mkdir()
    monkeypatch.setattr(settings, "workspace_root", foreign)

    store = configured_workspace_store()

    with pytest.raises(WorkspaceStoreError) as exc_info:
        store.verify()
    assert exc_info.value.code == "workspace_unavailable"


def test_runtime_factories_bind_the_same_identity(tmp_path, monkeypatch):
    identity, _root = _unified_root(tmp_path, monkeypatch)

    assert configured_workspace_store().storage_id == identity
    assert registration._default_workspace_store().storage_id == identity
    assert default_workspace_store().storage_id == identity


def test_artifact_root_override_leaves_the_workspace_tree_unbound(tmp_path, monkeypatch):
    _identity, _root = _unified_root(tmp_path, monkeypatch, override=True)

    store = configured_workspace_store()

    assert store.storage_id is None
    store.verify()


def test_build_workspace_store_is_shared_within_the_process(tmp_path, monkeypatch):
    _unified_root(tmp_path, monkeypatch)
    assert build_workspace_store() is build_workspace_store()


def test_build_workspace_store_rebuilds_when_the_configuration_changes(tmp_path, monkeypatch):
    _unified_root(tmp_path, monkeypatch)
    first = build_workspace_store()
    monkeypatch.setattr(settings, "workspace_max_bytes", settings.workspace_max_bytes + 1)
    assert build_workspace_store() is not first
