"""Lazily and idempotently associate owned conversations with unified storage."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from src.openship.artifacts.filesystem import ArtifactStorageError, LocalArtifactStore
from src.openship.artifacts.models import ArtifactQuota
from src.openship.chat.models import Conversation
from src.openship.config import settings

from .factory import build_workspace_store
from .models import ConversationWorkspace
from .schemas import WorkspaceQuotaSummary, WorkspaceSummary
from .store import WorkspaceStoreError


@dataclass(frozen=True, slots=True)
class WorkspaceServiceError(Exception):
    code: str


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
