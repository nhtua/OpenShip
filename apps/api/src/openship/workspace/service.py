"""Lazily and idempotently associate owned conversations with unified storage."""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from src.openship.artifacts.filesystem import ArtifactStorageError, LocalArtifactStore
from src.openship.artifacts.models import Artifact, ArtifactQuota
from src.openship.chat.models import Conversation
from src.openship.config import settings

from .factory import build_workspace_store
from .models import ConversationWorkspace
from .schemas import WorkspaceQuotaSummary, WorkspaceSummary
from .store import (
    ConversationWorkspaceStore,
    WorkspaceStoreError,
    _map_open_error,
    _parse_rel_path,
    _reject_reserved_parts,
    _validate_conversation_id,
)


@dataclass(frozen=True, slots=True)
class WorkspaceServiceError(Exception):
    code: str


#: Store codes that mean "there is no copy of this artifact to release": the
#: target is absent, or it is not a single-named regular file. `remove_synced_copy`
#: answers "nothing removed" for them; hostile state keeps raising.
_NO_REMOVAL_CODES = frozenset({"path_not_found", "not_regular_file"})


def _fs_usage(conversation_id: uuid.UUID) -> tuple[int, int]:
    """`(bytes, files)` of the conversation's tree, from one walk per summary.

    The source is `store.conversation_usage`, the same walk a writer's quota check
    uses, so the counters the panel shows are the ones a write is measured against.
    An unreadable tree reports zero: the summary is a read that must answer even
    when the volume is down, and `status` already says what is wrong.
    """
    try:
        return build_workspace_store().conversation_usage(conversation_id)
    except WorkspaceStoreError:
        return (0, 0)


def _workspace_summary(db: Session, workspace: ConversationWorkspace) -> WorkspaceSummary:
    quota = (
        db.query(ArtifactQuota)
        .filter(
            ArtifactQuota.project_id == workspace.project_id,
            ArtifactQuota.conversation_id == workspace.conversation_id,
            ArtifactQuota.scope == "conversation",
        )
        .first()
    )
    fs_bytes, fs_files = _fs_usage(workspace.conversation_id)
    return WorkspaceSummary(
        id=workspace.id,
        conversation_id=workspace.conversation_id,
        project_id=workspace.project_id,
        schema_version=1,
        storage_id=workspace.storage_id,
        status=workspace.status,
        created_at=workspace.created_at,
        fs_bytes=fs_bytes,
        fs_files=fs_files,
        quota=WorkspaceQuotaSummary(
            committed_bytes=quota.committed_bytes if quota else 0,
            committed_count=quota.committed_count if quota else 0,
            reserved_bytes=quota.reserved_bytes if quota else 0,
            reserved_count=quota.reserved_count if quota else 0,
            max_bytes=settings.artifact_conversation_quota_bytes,
            max_count=settings.artifact_conversation_quota_count,
        ),
    )


def read_workspace(
    db: Session,
    user_id: uuid.UUID,
    conversation_id: uuid.UUID,
    store: LocalArtifactStore,
) -> dict[str, Any]:
    """Read the workspace binding as a plain SELECT. Creates and changes nothing.

    This is the GET door (review E4): a missing row is `workspace_unavailable`,
    not a repair opportunity, so a browser read is no longer a write transaction
    that takes the conversation row for update. `store` is accepted for the same
    signature shape as `ensure_workspace`; a read has no reason to verify the
    artifact volume, and the summary's filesystem counters come from the
    workspace store's own walk (`_fs_usage`), not from that store.
    """
    conversation = (
        db.query(Conversation)
        .filter(Conversation.id == conversation_id, Conversation.user_id == user_id)
        .first()
    )
    if conversation is None:
        raise WorkspaceServiceError("conversation_not_found")

    workspace = (
        db.query(ConversationWorkspace)
        .filter(ConversationWorkspace.conversation_id == conversation.id)
        .first()
    )
    if (
        workspace is None
        or workspace.project_id != conversation.project_id
        or workspace.schema_version != 1
        or workspace.status == "deleted"
    ):
        raise WorkspaceServiceError("workspace_unavailable")
    return _workspace_summary(db, workspace).model_dump(mode="json")


def ensure_workspace(
    db: Session,
    user_id: uuid.UUID,
    conversation_id: uuid.UUID,
    store: LocalArtifactStore,
) -> WorkspaceSummary:
    """Return the stable workspace binding after ownership and storage checks.

    Validates the configured storage store (in unified mode, `<workspace_root>/.storage-id`
    and `<workspace_root>/artifacts/`). The conversation row is the serialization point
    shared with run admission. This operation never creates directories or changes artifact metadata.

    The workspace row is created by two doors only: `create_conversation` calls
    it inside the conversation's own transaction, and `ensure_workspace_rows`
    backfills conversations created before that door existed. The GET routes use
    `read_workspace` and never create anything.
    """
    conversation = (
        db.query(Conversation)
        .filter(Conversation.id == conversation_id, Conversation.user_id == user_id)
        .with_for_update()
        .first()
    )
    if conversation is None:
        raise WorkspaceServiceError("conversation_not_found")

    workspace = (
        db.query(ConversationWorkspace)
        .filter(ConversationWorkspace.conversation_id == conversation.id)
        .with_for_update()
        .first()
    )
    if workspace is None:
        try:
            store.verify()
            status = "available"
        except ArtifactStorageError:
            status = "unavailable"
        workspace = ConversationWorkspace(
            conversation_id=conversation.id,
            project_id=conversation.project_id,
            schema_version=1,
            storage_id=store.storage_id,
            status=status,
        )
        db.add(workspace)
        db.flush()
        db.refresh(workspace, attribute_names=["created_at"])
    else:
        if (
            workspace.project_id != conversation.project_id
            or workspace.schema_version != 1
            or workspace.status == "deleted"
        ):
            raise WorkspaceServiceError("workspace_unavailable")
        try:
            store.verify()
            available = workspace.storage_id == store.storage_id
        except ArtifactStorageError:
            available = False
        workspace.status = "available" if available else "unavailable"
        db.flush()

    return _workspace_summary(db, workspace)


def _unlink_matching_copy(
    store: ConversationWorkspaceStore, conv_id: uuid.UUID, parts: tuple[str, ...], sha256: str
) -> bool:
    """Unlink `parts` under the conversation's write lock when its bytes hash to `sha256`.

    Every step is descriptor-relative, so the leaf that is hashed is the leaf at
    that name: a digest match, the same inode at unlink time, and an
    unlinked-regular single-named file are all required before the unlink.
    """
    leaf = parts[-1]
    root_fd = store._open_root()
    try:
        conv_fd, _ = store._open_conv_dir(root_fd, conv_id, create=False)
        try:
            parent_fd = store._open_dir_rel(conv_fd, parts[:-1], create=False)
            try:
                file_fd, _st = store._open_regular_file(parent_fd, leaf)
                try:
                    if store._hash_fd(file_fd) != sha256:
                        return False
                    try:
                        path_st = os.lstat(leaf, dir_fd=parent_fd)
                    except OSError:
                        # The leaf is gone: there is nothing left to remove.
                        return False
                    hashed_st = os.fstat(file_fd)
                    if (path_st.st_dev, path_st.st_ino) != (
                        hashed_st.st_dev,
                        hashed_st.st_ino,
                    ):
                        # A replacement landed after the hash: the bytes that
                        # matched are not the bytes at this name now.
                        return False
                    try:
                        os.unlink(leaf, dir_fd=parent_fd)
                    except OSError as exc:
                        raise _map_open_error(exc, f"failed to remove {leaf}") from exc
                    return True
                finally:
                    os.close(file_fd)
            finally:
                os.close(parent_fd)
        finally:
            os.close(conv_fd)
    finally:
        os.close(root_fd)


def remove_synced_copy(store: ConversationWorkspaceStore, artifact: Artifact) -> bool:
    """Delete the workspace leaf that mirrors this artifact's bytes, on exact match only.

    Review E3: the sync consumer writes `uploads/<sanitized display_name>` for
    this artifact's conversation, and this is that copy's matching release door.
    The leaf is resolved with the consumer's own sanitizer, opened under the
    conversation write lock (the lock every writer of this conversation takes),
    hashed, and unlinked only when the digest on disk equals the artifact's
    recorded sha256 on the very inode that was hashed. The artifact's recorded
    sha256 is the whole rule, exactly as it is the sync's idempotency key.

    A target that is not provably this artifact's copy is left alone and
    reported as no removal: an absent conversation dir, `uploads/` dir, or leaf
    (`path_not_found`), a leaf with more than one name (`not_regular_file`), a
    digest that differs, or a leaf a foreign writer replaced between the hash
    and the unlink. The conversation dir is probed read-side first, so a
    conversation that never had a copy pays nothing here: no dir, no lock file.
    Hostile or unavailable state (`symlink_not_allowed`, an unreadable root, an
    unlink that fails) keeps raising: this door reports what it found, and the
    caller decides what a workspace failure means.
    """
    # Imported here, not at module scope: the consumer's sanitizer authored the
    # leaf name, and a module-level import would close the import cycle
    # artifacts.service -> workspace.service -> the sync consumer ->
    # artifacts.maintenance -> artifacts.service.
    from ..messaging.workspace_sync_consumer import _sanitize_upload_filename

    conv_id = _validate_conversation_id(artifact.conversation_id)
    parts = _parse_rel_path(
        f"uploads/{_sanitize_upload_filename(artifact.display_name, artifact.id)}",
        allow_root=False,
    )
    _reject_reserved_parts(parts)

    root_fd = store._open_root()
    try:
        probe_fd, _ = store._open_conv_dir(root_fd, conv_id, create=False)
        os.close(probe_fd)
    except WorkspaceStoreError as exc:
        if exc.code in _NO_REMOVAL_CODES:
            return False
        raise
    finally:
        os.close(root_fd)

    with store._conversation_write_lock(conv_id):
        try:
            return _unlink_matching_copy(store, conv_id, parts, artifact.sha256)
        except WorkspaceStoreError as exc:
            if exc.code in _NO_REMOVAL_CODES:
                return False
            raise
