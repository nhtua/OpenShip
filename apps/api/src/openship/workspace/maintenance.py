"""Explicit workspace purge and storage restore verification."""

from __future__ import annotations

import logging
import os
import stat
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import and_, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from src.openship import config
from src.openship.artifacts.filesystem import ArtifactStorageError, LocalArtifactStore
from src.openship.artifacts.models import Artifact
from src.openship.artifacts.service import (
    _lock_scopes,
    begin_artifact_delete,
    finish_artifact_delete,
    require_artifact_not_pinned,
)
from src.openship.chat.models import Conversation
from src.openship.events.service import append_event
from src.openship.runs.models import ACTIVE_RUN_STATUSES, Run
from src.openship.runs.tasks.models import TaskInputBinding, TaskRecord, TaskStepAttempt
from src.openship.sandboxes.models import WorkflowSandbox
from src.openship.sandboxes.sessions import _REQUEST_LIFETIME
from src.openship.sandboxes.source_versions import SourceVersion

from .factory import configured_workspace_identity
from .models import ConversationWorkspace
from .posix import (
    _DIRECTORY_FLAGS,
    _NOFOLLOW,
    _TMP_PREFIX,
    PosixStorageError,
    is_reserved_name,
    open_dir_rel,
)
from .service import WorkspaceServiceError, ensure_workspace
from .store import ConversationWorkspaceStore, WorkspaceStoreError

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PurgeItem:
    artifact_id: str
    expected_status: str
    sha256: str
    size_bytes: int
    relative_storage_key: str


@dataclass(frozen=True, slots=True)
class PurgePlan:
    workspace_id: str
    conversation_id: str
    project_id: str
    storage_id: str
    items: tuple[PurgeItem, ...]


@dataclass(frozen=True, slots=True)
class PurgeReport:
    workspace_id: str
    examined: int
    deleted: int
    skipped: int
    failed: int
    dry_run: bool
    items: tuple[PurgeItem, ...]


@dataclass(frozen=True, slots=True)
class RestoreReport:
    storage_id: str
    storage_available: bool
    examined: int
    verified: int
    recovered: int
    unavailable: int
    workspaces_available: int
    workspaces_unavailable: int
    failed: int


def _not_found() -> HTTPException:
    return HTTPException(
        status_code=404,
        detail={"error": {"code": "workspace_not_found", "message": "Workspace not found"}},
    )


def _purge_conflict(code: str, message: str) -> HTTPException:
    return HTTPException(status_code=409, detail={"error": {"code": code, "message": message}})


def _session_lineage_artifact():
    """Predicate: the artifact is bound to live session lineage.

    Either it is the diagnostic snapshot of a v6 task attempt (the session's
    task evidence), a task input binding carries the session authority, or a
    ready python source version references it (its RESTRICT foreign key
    outlives every purge) - routine maintenance must never touch those bytes.
    """
    v6_diagnostic = (
        select(TaskStepAttempt.id)
        .where(
            TaskStepAttempt.diagnostic_artifact_id == Artifact.id,
            select(TaskRecord.id)
            .where(
                TaskRecord.id == TaskStepAttempt.task_id,
                TaskRecord.graph_version == 6,
            )
            .exists(),
        )
        .exists()
    )
    session_authority = (
        select(TaskInputBinding.id)
        .where(
            TaskInputBinding.artifact_id == Artifact.id,
            TaskInputBinding.session_id.is_not(None),
        )
        .exists()
    )
    source_snapshot = (
        select(SourceVersion.id)
        .where(SourceVersion.artifact_id == Artifact.id)
        .exists()
    )
    return or_(v6_diagnostic, session_authority, source_snapshot)


def _session_lineage_artifact_bound(db: Session, artifact: Artifact) -> bool:
    """True when this exact artifact carries session lineage (see above)."""
    diagnostic_hits = (
        db.query(TaskStepAttempt)
        .join(TaskRecord, TaskRecord.id == TaskStepAttempt.task_id)
        .filter(
            TaskStepAttempt.diagnostic_artifact_id == artifact.id,
            TaskRecord.graph_version == 6,
        )
        .count()
    )
    binding_hits = (
        db.query(TaskInputBinding)
        .filter(
            TaskInputBinding.artifact_id == artifact.id,
            TaskInputBinding.session_id.is_not(None),
        )
        .count()
    )
    source_hits = (
        db.query(SourceVersion).filter(SourceVersion.artifact_id == artifact.id).count()
    )
    return diagnostic_hits > 0 or binding_hits > 0 or source_hits > 0


def _item(artifact: Artifact) -> PurgeItem:
    return PurgeItem(
        artifact_id=str(artifact.id),
        expected_status=artifact.status,
        sha256=artifact.sha256,
        size_bytes=artifact.size_bytes,
        relative_storage_key=artifact.relative_storage_key,
    )


def _canonical_artifact_key(project_id: uuid.UUID, conversation_id: uuid.UUID, artifact_id: uuid.UUID) -> str:
    return (
        f"projects/{project_id}/conversations/{conversation_id}/"
        f"artifacts/{artifact_id}/content"
    )


#: How far below a conversation directory the temp sweep walks. The conversation
#: directory is depth 1: `uploads/` is 2, and the release door's staged name is
#: inside it. The cap is what keeps one sweep of a deep tree a bounded walk.
_PRUNE_MAX_DEPTH = 4


def _prune_tmp_in_dir(dir_fd: int, cutoff: float, depth: int) -> int:
    """Sweep aged `.openship-tmp-*` files in `dir_fd`, recursing to the depth cap.

    Descriptor-relative throughout, and it creates nothing: subdirectories are
    opened with `O_NOFOLLOW` on their own name, so a symlinked directory is never
    entered, and a missing subtree simply is not there. Only an aged single-named
    regular file on the temp pattern is unlinked; the store's other reserved name
    (`.workspace-lock`) is never a sweep target, symlinks are never removed, and
    directories are walked and never removed. The cap bounds the recursion so one
    sweep of a hostile deep tree stays a bounded walk.
    """
    with os.scandir(dir_fd) as entries:
        rows = []
        for entry in entries:
            try:
                st = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            rows.append((entry.name, st))

    swept = 0
    for name, st in rows:
        if not is_reserved_name(name) or not name.startswith(_TMP_PREFIX):
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            continue
        if st.st_mtime > cutoff:
            continue
        try:
            os.unlink(name, dir_fd=dir_fd)
        except FileNotFoundError:
            continue
        swept += 1

    if depth >= _PRUNE_MAX_DEPTH:
        return swept
    for name, st in rows:
        if not stat.S_ISDIR(st.st_mode):
            continue
        try:
            sub_fd = os.open(name, _DIRECTORY_FLAGS | _NOFOLLOW, dir_fd=dir_fd)
        except OSError:
            continue
        try:
            swept += _prune_tmp_in_dir(sub_fd, cutoff, depth + 1)
        finally:
            os.close(sub_fd)
    return swept


def prune_stale_tmp(store: ConversationWorkspaceStore, *, max_age_seconds: int) -> int:
    """Delete abandoned `.openship-tmp-*` entries under every conversation dir.

    An interrupted atomic write leaves its temp file behind, and the verified
    release door stages the synced copy inside `uploads/` before it unlinks, so
    the sweep walks each conversation's nested directories, not only its top
    level. Only entries older than `max_age_seconds` are removed so an in-flight
    write is never disturbed, and each conversation is pruned under its own write
    lock. The return value is the number of swept entries.
    """
    if max_age_seconds < 0:
        raise ValueError("max_age_seconds must be >= 0")
    cutoff = time.time() - max_age_seconds

    root_fd = store._open_root()
    try:
        base_fd = open_dir_rel(
            root_fd, store._subdir_parts, create=False, missing_ok=True
        )
        if base_fd is None:
            return 0
        try:
            names = [entry.name for entry in os.scandir(base_fd)]
        finally:
            os.close(base_fd)
    finally:
        os.close(root_fd)

    pruned = 0
    for name in names:
        try:
            conversation_id = uuid.UUID(name)
        except ValueError:
            continue
        try:
            with store._conversation_write_lock(conversation_id):
                root_fd = store._open_root()
                try:
                    try:
                        conv_fd, _created = store._open_conv_dir(
                            root_fd, conversation_id, create=False
                        )
                    except WorkspaceStoreError as exc:
                        if exc.code == "path_not_found":
                            continue
                        raise
                    try:
                        pruned += _prune_tmp_in_dir(conv_fd, cutoff, 1)
                    finally:
                        os.close(conv_fd)
                finally:
                    os.close(root_fd)
        except WorkspaceStoreError:
            logger.warning("workspace_prune_tmp_skipped conversation=%s", name)
    return pruned


def ensure_workspace_rows(db: Session, store: LocalArtifactStore) -> int:
    """Backfill a workspace row for every conversation that has none.

    The workspace GET used to create the missing row on the first read; it is a
    pure read now (review E4), so conversations created before `create_conversation`
    started binding the row (review E5) need one explicit binding. Rows are
    committed one conversation at a time, so a broken volume or one bad
    conversation cannot stop the sweep. A `deleted` purge tombstone already has a
    row, so the sweep never touches it.
    """
    unbound = (
        db.query(Conversation)
        .filter(
            ~select(ConversationWorkspace.id)
            .where(ConversationWorkspace.conversation_id == Conversation.id)
            .correlate(Conversation)
            .exists()
        )
        .order_by(Conversation.id)
        .all()
    )
    created = 0
    for conversation in unbound:
        try:
            ensure_workspace(db, conversation.user_id, conversation.id, store)
        except (
            ArtifactStorageError,
            SQLAlchemyError,
            WorkspaceServiceError,
            WorkspaceStoreError,
        ):
            logger.warning(
                "workspace_backfill_skipped conversation=%s", conversation.id
            )
            db.rollback()
            continue
        db.commit()
        created += 1
    return created


def plan_workspace_purge(db: Session, workspace_id: uuid.UUID | str) -> PurgePlan:
    """Create an exact, read-only purge snapshot and refuse active input pins."""
    try:
        parsed_workspace_id = uuid.UUID(str(workspace_id))
    except (TypeError, ValueError) as exc:
        raise _not_found() from exc
    workspace = (
        db.query(ConversationWorkspace)
        .filter(ConversationWorkspace.id == parsed_workspace_id)
        .with_for_update()
        .first()
    )
    if workspace is None:
        raise _not_found()
    conversation = (
        db.query(Conversation)
        .filter(
            Conversation.id == workspace.conversation_id,
            Conversation.project_id == workspace.project_id,
        )
        .with_for_update()
        .first()
    )
    if conversation is None:
        raise _not_found()

    rows = (
        db.query(Artifact)
        .filter(
            Artifact.conversation_id == workspace.conversation_id,
            Artifact.project_id == workspace.project_id,
            Artifact.status.in_(("ready", "unavailable", "deleting")),
            ~_session_lineage_artifact(),
        )
        .order_by(Artifact.created_at, Artifact.id)
        .all()
    )
    publishing = (
        db.query(Artifact.id)
        .filter(
            Artifact.conversation_id == workspace.conversation_id,
            Artifact.project_id == workspace.project_id,
            Artifact.status == "staging",
        )
        .first()
    )
    if publishing is not None:
        raise _purge_conflict(
            "workspace_artifact_publishing",
            "Workspace cannot be purged while an artifact is being published",
        )
    for artifact in rows:
        if artifact.relative_storage_key != _canonical_artifact_key(
            workspace.project_id, workspace.conversation_id, artifact.id
        ):
            raise _purge_conflict(
                "workspace_artifact_scope_invalid",
                "Workspace contains an artifact with an invalid storage association",
            )
        require_artifact_not_pinned(db, artifact)

    return PurgePlan(
        workspace_id=str(workspace.id),
        conversation_id=str(workspace.conversation_id),
        project_id=str(workspace.project_id),
        storage_id=str(workspace.storage_id),
        items=tuple(_item(row) for row in rows),
    )


def _append_deleted_event(db: Session, artifact: Artifact) -> None:
    append_event(
        db=db,
        conversation_id=artifact.conversation_id,
        run_id=None,
        event_type="artifact.deleted",
        payload={
            "schema_version": 1,
            "artifact_id": str(artifact.id),
            "sha256": artifact.sha256,
            "status": "deleted",
        },
    )


def _ensure_workspace_not_in_use(
    db: Session,
    conversation_id: uuid.UUID,
    project_id: uuid.UUID,
) -> None:
    """Refuse purge while an active run or a live sandbox pointer holds the conversation."""
    active_run = (
        db.query(Run.id)
        .filter(
            Run.conversation_id == conversation_id,
            Run.project_id == project_id,
            Run.status.in_(ACTIVE_RUN_STATUSES),
        )
        .first()
    )
    now = datetime.now(UTC)
    live = or_(
        and_(
            WorkflowSandbox.status == "active",
            WorkflowSandbox.expires_at > now,
        ),
        and_(
            WorkflowSandbox.status == "requested",
            WorkflowSandbox.requested_at > now - _REQUEST_LIFETIME,
        ),
    )
    active_sandbox = (
        db.query(WorkflowSandbox.id)
        .filter(
            WorkflowSandbox.conversation_id == conversation_id,
            WorkflowSandbox.project_id == project_id,
            live,
        )
        .first()
    )
    if active_run is not None or active_sandbox is not None:
        raise _purge_conflict(
            "workspace_in_use",
            "Workspace cannot be purged while a run or sandbox is active",
        )


# Uncached by design: the restore and verify paths build stores against an explicit root, so the factory's per-configuration cache cannot serve them.
def _build_workspace_store(
    root: Path,
    *,
    storage_id: uuid.UUID | None = None,
    require_storage_id: bool = False,
) -> ConversationWorkspaceStore:
    ws_settings = config.settings
    return ConversationWorkspaceStore(
        root,
        storage_id=storage_id,
        require_storage_id=require_storage_id,
        max_bytes=ws_settings.workspace_max_bytes,
        max_files=ws_settings.workspace_max_files,
        max_file_bytes=ws_settings.workspace_max_file_bytes,
        grep_max_files=ws_settings.workspace_grep_max_files,
        grep_max_bytes=ws_settings.workspace_grep_max_bytes,
        grep_timeout_seconds=ws_settings.workspace_grep_timeout_seconds,
    )


def _configured_workspace_store(
    workspace_store: ConversationWorkspaceStore | None,
) -> ConversationWorkspaceStore | None:
    """Return a workspace store if the workspace root or its `workspaces/` dir exists."""
    if workspace_store is not None:
        return workspace_store if os.path.lexists(workspace_store.root) else None
    ws_settings = config.settings
    workspaces_dir = ws_settings.workspace_root / "workspaces"
    if not (
        os.path.lexists(workspaces_dir) or os.path.lexists(ws_settings.workspace_root)
    ):
        return None
    return _build_workspace_store(
        ws_settings.workspace_root,
        storage_id=configured_workspace_identity(),
    )


def purge_workspace(
    db: Session,
    store: LocalArtifactStore,
    plan: PurgePlan,
    *,
    dry_run: bool = False,
    workspace_store: ConversationWorkspaceStore | None = None,
) -> PurgeReport:
    """Apply the reviewed plan with the artifact tombstone/unlink protocol."""
    workspace_id = uuid.UUID(plan.workspace_id)
    workspace = (
        db.query(ConversationWorkspace)
        .filter(ConversationWorkspace.id == workspace_id)
        .with_for_update()
        .first()
    )
    if workspace is None:
        raise _not_found()
    if (
        str(workspace.conversation_id) != plan.conversation_id
        or str(workspace.project_id) != plan.project_id
        or str(workspace.storage_id) != plan.storage_id
        or store.storage_id != workspace.storage_id
    ):
        raise ArtifactStorageError("purge plan does not match the bound workspace storage")
    store.verify()
    active_workspace_store = _configured_workspace_store(workspace_store)
    if (
        active_workspace_store is None
        and workspace_store is None
        and store.anchor_root != store.root
        and (
            os.path.lexists(store.anchor_root / "workspaces")
            or os.path.lexists(store.anchor_root)
        )
    ):
        active_workspace_store = _build_workspace_store(
            store.anchor_root,
            storage_id=store.storage_id,
            require_storage_id=True,
        )
    if active_workspace_store is not None:
        active_workspace_store.verify()

    conversation = (
        db.query(Conversation)
        .filter(
            Conversation.id == uuid.UUID(plan.conversation_id),
            Conversation.project_id == uuid.UUID(plan.project_id),
        )
        .with_for_update()
        .first()
    )
    if conversation is None:
        raise _not_found()
    conversation_id = conversation.id
    _ensure_workspace_not_in_use(db, conversation_id, conversation.project_id)

    # Revalidate the entire reviewed set under the conversation lock before any
    # state changes. Mark every artifact deleting in one transaction so new run
    # admissions cannot pin a subset after purge has begun.
    artifacts: list[Artifact] = []
    skipped = failed = 0
    for expected in plan.items:
        artifact_id = uuid.UUID(expected.artifact_id)
        artifact = (
            db.query(Artifact)
            .filter(Artifact.id == artifact_id)
            .with_for_update()
            .first()
        )
        if artifact is None or artifact.status == "deleted":
            skipped += 1
            continue
        if _session_lineage_artifact_bound(db, artifact):
            skipped += 1
            continue
        if (
            str(artifact.conversation_id) != plan.conversation_id
            or str(artifact.project_id) != plan.project_id
            or artifact.status != expected.expected_status
            or artifact.sha256 != expected.sha256
            or artifact.size_bytes != expected.size_bytes
            or artifact.relative_storage_key != expected.relative_storage_key
            or artifact.relative_storage_key
            != _canonical_artifact_key(artifact.project_id, artifact.conversation_id, artifact.id)
        ):
            failed += 1
            continue
        try:
            require_artifact_not_pinned(db, artifact)
            artifacts.append(artifact)
        except HTTPException:
            failed += 1

    if failed:
        db.rollback()
        return PurgeReport(
            workspace_id=plan.workspace_id,
            examined=len(plan.items),
            deleted=0,
            skipped=skipped,
            failed=failed,
            dry_run=dry_run,
            items=plan.items,
        )

    if dry_run:
        db.rollback()
        return PurgeReport(
            workspace_id=plan.workspace_id,
            examined=len(plan.items),
            deleted=0,
            skipped=skipped,
            failed=0,
            dry_run=True,
            items=plan.items,
        )

    try:
        for artifact in artifacts:
            begin_artifact_delete(db, conversation.user_id, artifact.id)
        workspace.status = "deleted"
        # This is the durable purge intent. The existing reconciler can finish
        # each committed tombstone after an unlink or process interruption.
        db.commit()
    except (HTTPException, SQLAlchemyError, ValueError):
        db.rollback()
        return PurgeReport(
            workspace_id=plan.workspace_id,
            examined=len(plan.items),
            deleted=0,
            skipped=skipped,
            failed=1,
            dry_run=False,
            items=plan.items,
        )

    deleted = 0
    for expected in plan.items:
        try:
            artifact_id = uuid.UUID(expected.artifact_id)
            artifact = db.query(Artifact).filter(Artifact.id == artifact_id).first()
            if artifact is None or artifact.status == "deleted":
                skipped += 1
                continue
            if artifact.status != "deleting":
                failed += 1
                continue
            store.remove(artifact)
            deleted_artifact = finish_artifact_delete(db, artifact_id)
            _append_deleted_event(db, deleted_artifact)
            db.commit()
            deleted += 1
        except (HTTPException, ArtifactStorageError, SQLAlchemyError, ValueError):
            db.rollback()
            failed += 1

    if active_workspace_store is not None:
        # The artifact tombstones are already committed at this point, so a
        # workspace-dir refusal is reported as a failed unit: the operator gets
        # the purge report instead of a traceback over a half-applied plan, and
        # re-running the plan resumes from the same rows.
        # Invariant: bytes are deleted under the conversation lock, then the conversation subdir follows; the tombstone above shuts every tool door.
        try:
            active_workspace_store.purge_conversation_dir(conversation_id)
        except WorkspaceStoreError as exc:
            logger.warning("workspace_purge_dir_failed code=%s", exc.code)
            failed += 1

    return PurgeReport(
        workspace_id=plan.workspace_id,
        examined=len(plan.items),
        deleted=deleted,
        skipped=skipped,
        failed=failed,
        dry_run=dry_run,
        items=plan.items,
    )


def _verify_restored_workspace_store(
    store: LocalArtifactStore,
    workspace_store: ConversationWorkspaceStore | None,
) -> tuple[ConversationWorkspaceStore | None, bool]:
    """Verify workspace root and `workspaces/` subdir availability on restore."""
    unified = store.anchor_root != store.root
    if workspace_store is not None:
        ws_store: ConversationWorkspaceStore | None = workspace_store
        require_subdir = unified and bool(workspace_store._subdir_parts)
    elif unified:
        ws_store = _build_workspace_store(
            store.anchor_root,
            storage_id=store.storage_id,
            require_storage_id=True,
        )
        require_subdir = True
    else:
        ws_store = _configured_workspace_store(None)
        require_subdir = False

    if ws_store is None:
        return None, True

    try:
        ws_store.verify()
        if require_subdir:
            root_fd = ws_store._open_root()
            try:
                ws_fd = ws_store._open_workspaces_dir(root_fd, create=False)
                os.close(ws_fd)
            finally:
                os.close(root_fd)
    except WorkspaceStoreError:
        return ws_store, False
    return ws_store, True


def _conversation_dir_healthy(
    ws_store: ConversationWorkspaceStore,
    conversation_id: uuid.UUID,
) -> bool:
    """True when the conversation directory is absent or a safe real directory."""
    try:
        root_fd = ws_store._open_root()
    except WorkspaceStoreError:
        return False
    try:
        conv_fd = open_dir_rel(
            root_fd,
            (*ws_store._subdir_parts, str(conversation_id)),
            create=False,
            missing_ok=True,
        )
        if conv_fd is not None:
            os.close(conv_fd)
        return True
    except PosixStorageError:
        return False
    finally:
        os.close(root_fd)


def verify_restored_artifacts(
    db: Session,
    store: LocalArtifactStore,
    *,
    workspace_store: ConversationWorkspaceStore | None = None,
) -> RestoreReport:
    """Reconcile metadata against a restored volume without creating or rebinding it."""
    try:
        store.verify()
        storage_available = True
    except ArtifactStorageError:
        storage_available = False

    ws_store, workspace_root_available = _verify_restored_workspace_store(
        store, workspace_store
    )
    if not workspace_root_available:
        storage_available = False

    # The workspace GET is read-only, so this maintenance entry is the sweep
    # that gives every existing conversation its workspace row. Running it
    # before the reconciliation below means the rows it creates are reported
    # as verified in this same pass.
    ensure_workspace_rows(db, store)

    workspace_rows = (
        db.query(ConversationWorkspace)
        .filter(ConversationWorkspace.status != "deleted")
        .order_by(ConversationWorkspace.id)
        .all()
    )
    workspace_storage_matches: dict[uuid.UUID, bool] = {}
    workspaces_available = workspaces_unavailable = failed = 0
    for snapshot in workspace_rows:
        try:
            workspace = (
                db.query(ConversationWorkspace)
                .filter(ConversationWorkspace.id == snapshot.id)
                .with_for_update()
                .first()
            )
            conversation = db.query(Conversation).filter(
                Conversation.id == snapshot.conversation_id
            ).first()
            conv_dir_ok = (
                True
                if (not storage_available or ws_store is None)
                else _conversation_dir_healthy(ws_store, snapshot.conversation_id)
            )
            bound = (
                storage_available
                and conv_dir_ok
                and snapshot.storage_id == store.storage_id
                and conversation is not None
                and conversation.project_id == snapshot.project_id
            )
            workspace_storage_matches[snapshot.conversation_id] = bound
            if workspace is not None:
                workspace.status = "available" if bound else "unavailable"
            db.commit()
            if bound:
                workspaces_available += 1
            else:
                workspaces_unavailable += 1
        except SQLAlchemyError:
            db.rollback()
            failed += 1
            workspace_storage_matches[snapshot.conversation_id] = False

    candidates = (
        db.query(Artifact)
        .filter(Artifact.status.in_(("ready", "unavailable")))
        .order_by(Artifact.created_at, Artifact.id)
        .all()
    )
    verified = recovered = unavailable = examined = 0
    for snapshot in candidates:
        try:
            _lock_scopes(db, snapshot.conversation_id, snapshot.project_id)
            artifact = (
                db.query(Artifact)
                .filter(Artifact.id == snapshot.id)
                .with_for_update()
                .first()
            )
            if artifact is None or artifact.status not in ("ready", "unavailable"):
                db.rollback()
                continue
            examined += 1
            workspace_match = workspace_storage_matches.get(artifact.conversation_id, True)
            valid = False
            if storage_available and workspace_match:
                try:
                    expected_key = _canonical_artifact_key(
                        artifact.project_id, artifact.conversation_id, artifact.id
                    )
                    if artifact.relative_storage_key == expected_key:
                        stream = store.open_verified(artifact)
                        stream.close()
                        valid = True
                except ArtifactStorageError:
                    valid = False
            previous_status = artifact.status
            if valid:
                artifact.status = "ready"
                verified += 1
                if previous_status == "unavailable":
                    recovered += 1
            else:
                artifact.status = "unavailable"
                unavailable += 1
            db.commit()
        except (HTTPException, SQLAlchemyError):
            db.rollback()
            failed += 1

    return RestoreReport(
        storage_id=str(store.storage_id),
        storage_available=storage_available,
        examined=examined,
        verified=verified,
        recovered=recovered,
        unavailable=unavailable,
        workspaces_available=workspaces_available,
        workspaces_unavailable=workspaces_unavailable,
        failed=failed,
    )
