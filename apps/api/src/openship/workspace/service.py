"""Lazily and idempotently associate owned conversations with unified storage."""

from __future__ import annotations

import logging
import os
import posixpath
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
    _new_tmp_name,
    _parse_rel_path,
    _reject_reserved_parts,
    _validate_conversation_id,
)

logger = logging.getLogger(__name__)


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


def _restore_staged_copy(parent_fd: int, staged: str, leaf: str) -> None:
    """Land the staged inode on `leaf` only when that name is free: a no-clobber undo.

    `os.rename` replaces the destination, and the destination is a name the
    sandbox's bind-mount writer is free to occupy at any moment: it writes into
    this tree without the conversation flock, so between our move and this undo
    it can create its own file at `leaf`. Replacing that file would destroy an
    inode this door never hashed and never owned, so the undo uses the atomic
    no-clobber move into a free name: `os.link` (linkat, `follow_symlinks=False`)
    lands the staged inode on `leaf` and fails with `EEXIST` when the name is
    occupied, then the staged name is unlinked, leaving one name on one inode.

    A blocked link leaves the staged name exactly where it is: the copy stays
    recoverable under the store's reserved pattern, and `prune_stale_tmp` reaps
    it once it passes the sweep's age bound. Every failure is logged at debug
    and reported as no removal. The undo never raises: it runs on the exit path
    of a delete whose outcome the caller has already been told about.
    """
    try:
        os.link(
            staged, leaf, src_dir_fd=parent_fd, dst_dir_fd=parent_fd, follow_symlinks=False
        )
    except OSError as exc:
        logger.debug(
            "workspace_copy_release_restore_blocked leaf=%s staged=%s error=%s",
            leaf,
            staged,
            exc,
        )
        return
    try:
        os.unlink(staged, dir_fd=parent_fd)
    except OSError as exc:
        logger.debug(
            "workspace_copy_release_restore_incomplete leaf=%s staged=%s error=%s",
            leaf,
            staged,
            exc,
        )


def _remove_staged_copy(
    store: ConversationWorkspaceStore,
    parent_fd: int,
    leaf: str,
    staged: str,
    sha256: str,
    hashed: os.stat_result,
) -> bool:
    """Unlink the staged name only when the inode behind it is the inode that was hashed.

    The staged name is store-reserved and freshly generated, so no other writer
    can land bytes on it: what sits behind it is exactly what the `leaf` name
    held at the moment of the rename. An out-of-band replacement that landed on
    `leaf` after the hash is therefore visible here as an inode that is not the
    one whose bytes matched, and it is restored to its own name rather than
    deleted. Every exit that does not unlink runs the restore, and the restore
    is a no-clobber link: the door deletes only the inode it hashed, and it
    never overwrites a name the out-of-band writer has occupied in the meantime.
    When `leaf` is occupied, the staged name stays in the tree and the sweep
    reaps it once it passes the age bound.
    """
    removed = False
    try:
        staged_fd, _st = store._open_regular_file(parent_fd, staged)
        try:
            moved_st = os.fstat(staged_fd)
            if (moved_st.st_dev, moved_st.st_ino) != (hashed.st_dev, hashed.st_ino):
                return False
            if store._hash_fd(staged_fd) != sha256:
                return False
        finally:
            os.close(staged_fd)
        try:
            os.unlink(staged, dir_fd=parent_fd)
        except OSError as exc:
            raise _map_open_error(exc, f"failed to remove {leaf}") from exc
        removed = True
        return True
    finally:
        if not removed:
            _restore_staged_copy(parent_fd, staged, leaf)


def _remove_matching_copy(
    store: ConversationWorkspaceStore, conv_id: uuid.UUID, parts: tuple[str, ...], sha256: str
) -> bool:
    """Hash `parts`, move it onto a staging name, then delete only the moved inode.

    Descriptor-relative throughout, under the conversation's write lock. That
    lock serializes the store's writers and the API; the sandbox's bind-mount
    writer does not take it, which is why this is a move-verify-unlink and never
    a check-then-unlink on the leaf name: a name is a name, and the out-of-band
    writer can put any inode behind it between the check and the delete.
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
                    hashed = os.fstat(file_fd)
                finally:
                    os.close(file_fd)
                staged = _new_tmp_name()
                try:
                    os.rename(leaf, staged, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                except FileNotFoundError:
                    # The leaf is gone: there is nothing left to remove.
                    return False
                except OSError as exc:
                    raise _map_open_error(exc, f"failed to move {leaf}") from exc
                return _remove_staged_copy(store, parent_fd, leaf, staged, sha256, hashed)
            finally:
                os.close(parent_fd)
        finally:
            os.close(conv_fd)
    finally:
        os.close(root_fd)


def _synced_copy_candidates(artifact: Artifact) -> list[tuple[str, ...]]:
    """Every leaf the sync consumer can have written this artifact's bytes to.

    The consumer authors the primary leaf with its own sanitizer, and its
    collision fallback splits that same sanitized name with `posixpath.splitext`
    and appends `artifact.id.hex[:8]`. Mirroring those two lines is what keeps
    the release door naming the leaves the writer names: a copy that landed on
    the fallback leaf is still this artifact's copy, and a delete that only
    looked at the primary leaf left it behind.
    """
    # Imported here, not at module scope: the consumer's sanitizer authored the
    # leaf names, and a module-level import would close the import cycle
    # artifacts.service -> workspace.service -> the sync consumer ->
    # artifacts.maintenance -> artifacts.service.
    from ..messaging.workspace_sync_consumer import _sanitize_upload_filename

    safe_name = _sanitize_upload_filename(artifact.display_name, artifact.id)
    stem, ext = posixpath.splitext(safe_name)
    candidates: list[tuple[str, ...]] = []
    for rel_path in dict.fromkeys(
        (f"uploads/{safe_name}", f"uploads/{stem}-{artifact.id.hex[:8]}{ext}")
    ):
        parts = _parse_rel_path(rel_path, allow_root=False)
        _reject_reserved_parts(parts)
        candidates.append(parts)
    return candidates


def remove_synced_copy(store: ConversationWorkspaceStore, artifact: Artifact) -> bool:
    """Delete the workspace leaves that mirror this artifact's bytes, on exact match only.

    Review E3: the sync consumer writes `uploads/<sanitized display_name>` for
    this artifact's conversation, and this is that copy's matching release door.
    Every candidate leaf is resolved with the consumer's own sanitizer (primary
    first, then the collision fallback `uploads/<stem>-<artifact.id.hex[:8]>[ext]`),
    and released only when the digest on disk equals the artifact's recorded
    sha256 on the very inode that was hashed. The artifact's recorded sha256 is
    the whole rule, exactly as it is the sync's idempotency key.

    What the lock does and does not buy: `_conversation_write_lock` serializes
    the store's writers and the API explorer. It does NOT serialize the sandbox,
    which writes into the same tree through the bind mount without taking it.
    That is why a release is a move and not a check: the door hashes the leaf,
    renames that NAME onto a store-reserved staging name in the same directory,
    opens the staged name, and unlinks only when the inode behind it is the
    inode whose bytes matched. The door deletes only the inode it hashed, and
    the undo that puts a non-matching inode back on its own name is a
    no-clobber `os.link`: it lands on `leaf` only when that name is free,
    because the out-of-band writer can occupy `leaf` in the window the move
    opens. A staged inode it cannot prove, and a staged name whose undo finds
    `leaf` occupied, stay under the store's reserved `.openship-tmp-*` pattern,
    invisible to listings, quota, glob and grep; `prune_stale_tmp` is the sweep
    that reaps abandoned entries of that pattern, walking nested directories to
    its depth cap, so a staged name inside `uploads/` is reclaimed by the sweep
    and not only by the conversation's purge.

    A target that is not provably this artifact's copy is left alone and
    reported as no removal: an absent conversation dir, `uploads/` dir, or leaf
    (`path_not_found`), a leaf with more than one name (`not_regular_file`), a
    digest that differs, a leaf the sandbox replaced after the hash, and a
    staged inode that is not the inode that was hashed. The conversation dir is
    probed read-side first, so a conversation that never had a copy pays nothing
    here: no dir, no lock file. Hostile or unavailable state
    (`symlink_not_allowed`, an unreadable root, a move or unlink that fails)
    keeps raising: this door reports what it found, and the caller decides what
    a workspace failure means.
    """
    conv_id = _validate_conversation_id(artifact.conversation_id)
    candidates = _synced_copy_candidates(artifact)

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

    removed = False
    with store._conversation_write_lock(conv_id):
        for parts in candidates:
            # An absent candidate leaf is the normal case (the collision fallback
            # exists only when the primary was held by foreign bytes), so a
            # no-removal code retires that candidate and the loop moves on.
            try:
                removed = _remove_matching_copy(store, conv_id, parts, artifact.sha256) or removed
            except WorkspaceStoreError as exc:
                if exc.code in _NO_REMOVAL_CODES:
                    continue
                raise
        return removed
