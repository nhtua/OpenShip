"""Safe snapshot registration of workspace files as immutable conversation artifacts."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import uuid
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from ..artifacts.contracts import ArtifactRef, StagedArtifact
from ..artifacts.filesystem import ArtifactStorageError, LocalArtifactStore
from ..artifacts.models import Artifact
from ..artifacts.routes import configured_store
from ..artifacts.service import (
    mark_artifact_ready,
    release_artifact_reservation,
    reserve_artifact,
)
from ..chat.lifecycle import ConversationLifecycleError, get_owned_conversation_scope
from ..config import settings
from ..events.service import append_event
from .lifecycle import ArchiveStateError, assert_active_conversation
from .store import ConversationWorkspaceStore, WorkspaceStoreError, _parse_rel_path

_TEXT_MEDIA_TYPES = frozenset({"text/plain", "application/json", "text/csv"})
_USER_MEDIA_TYPES = frozenset({"text/plain", "application/json"})
_TOOL_MEDIA_TYPES = frozenset(
    {"text/plain", "application/json", "text/csv", "image/jpeg", "image/png"}
)
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"

_STORE_ERROR_MAP: dict[str, tuple[str, int]] = {
    "invalid_conversation_id": ("invalid_conversation_id", 422),
    "invalid_path": ("invalid_path", 422),
    "symlink_not_allowed": ("symlink_not_allowed", 422),
    "not_regular_file": ("not_regular_file", 422),
    "is_a_directory": ("is_a_directory", 422),
    "not_a_directory": ("invalid_path", 422),
    "path_not_found": ("path_not_found", 404),
    "file_too_large": ("artifact_too_large", 413),
    "workspace_unavailable": ("artifact_storage_unavailable", 503),
    "workspace_io_error": ("artifact_storage_unavailable", 503),
}


class WorkspaceRegistrationError(RuntimeError):
    """Structured error raised when registering a workspace file as an artifact fails."""

    def __init__(self, code: str, status_code: int, message: str) -> None:
        self.code = code
        self.status_code = status_code
        self.message = message
        super().__init__(message)


def _map_workspace_store_error(exc: WorkspaceStoreError) -> WorkspaceRegistrationError:
    code, status_code = _STORE_ERROR_MAP.get(
        exc.code, ("artifact_storage_unavailable", 503)
    )
    message = (
        "Artifact storage is unavailable"
        if status_code == 503
        else str(exc)
    )
    return WorkspaceRegistrationError(code, status_code, message)


def _http_exc_to_registration_error(exc: HTTPException) -> WorkspaceRegistrationError:
    detail = exc.detail if isinstance(exc.detail, dict) else {}
    err = detail.get("error") if isinstance(detail.get("error"), dict) else {}
    code = str(err.get("code") or "artifact_request_conflict")
    message = str(err.get("message") or "Artifact registration failed")
    return WorkspaceRegistrationError(code, exc.status_code, message)


def _default_workspace_store() -> ConversationWorkspaceStore:
    return ConversationWorkspaceStore(
        settings.workspace_root,
        max_bytes=settings.workspace_max_bytes,
        max_files=settings.workspace_max_files,
        max_file_bytes=settings.workspace_max_file_bytes,
        grep_max_files=settings.workspace_grep_max_files,
        grep_max_bytes=settings.workspace_grep_max_bytes,
        grep_timeout_seconds=settings.workspace_grep_timeout_seconds,
    )


def _resolve_media_type(
    leaf: str, media_type: str | None, *, source: str
) -> str:
    allowed = _TOOL_MEDIA_TYPES if source == "tool" else _USER_MEDIA_TYPES
    if media_type is not None:
        normalized = media_type.split(";", 1)[0].strip().lower()
        if normalized not in allowed:
            raise WorkspaceRegistrationError(
                "unsupported_artifact_type",
                415,
                f"Unsupported artifact media type: {normalized}",
            )
        return normalized

    suffix = Path(leaf).suffix.lower()
    if suffix == ".json":
        return "application/json"
    if suffix == ".csv":
        return "text/csv" if source == "tool" else "text/plain"
    if suffix == ".png":
        if source != "tool":
            raise WorkspaceRegistrationError(
                "unsupported_artifact_type",
                415,
                "PNG artifacts are only supported for tool outputs",
            )
        return "image/png"
    if suffix in (".jpg", ".jpeg"):
        if source != "tool":
            raise WorkspaceRegistrationError(
                "unsupported_artifact_type",
                415,
                "JPEG artifacts are only supported for tool outputs",
            )
        return "image/jpeg"
    return "text/plain"


def _strict_object_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _reject_constant(_value: str) -> None:
    raise ValueError("non-finite JSON number")


def _validate_json_depth(value: object) -> None:
    stack: list[tuple[object, int]] = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, (dict, list)):
            depth += 1
            if depth > 32:
                raise ValueError("JSON nesting exceeds the supported depth")
            children = item.values() if isinstance(item, dict) else item
            stack.extend((child, depth) for child in children)


def _validate_content_bytes(raw: bytes, media_type: str) -> None:
    if media_type in _TEXT_MEDIA_TYPES:
        if b"\x00" in raw:
            raise WorkspaceRegistrationError(
                "unsupported_artifact_type",
                415,
                "Binary files with NUL bytes are not supported",
            )
        try:
            text = raw.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise WorkspaceRegistrationError(
                "unsupported_artifact_type",
                415,
                "Text artifacts must be valid UTF-8",
            ) from exc
        if media_type == "application/json":
            try:
                parsed = json.loads(
                    text,
                    object_pairs_hook=_strict_object_pairs,
                    parse_constant=_reject_constant,
                )
                _validate_json_depth(parsed)
            except (json.JSONDecodeError, ValueError, RecursionError) as exc:
                raise WorkspaceRegistrationError(
                    "unsupported_artifact_type",
                    415,
                    "JSON artifact content is invalid",
                ) from exc
        return

    if media_type == "image/png":
        if not raw.startswith(_PNG_MAGIC):
            raise WorkspaceRegistrationError(
                "unsupported_artifact_type",
                415,
                "File content is not a valid PNG image",
            )
        return

    if media_type == "image/jpeg":
        if not raw.startswith(_JPEG_MAGIC):
            raise WorkspaceRegistrationError(
                "unsupported_artifact_type",
                415,
                "File content is not a valid JPEG image",
            )
        return

    raise WorkspaceRegistrationError(
        "unsupported_artifact_type",
        415,
        f"Unsupported artifact media type: {media_type}",
    )


def _read_workspace_file_bytes(
    workspace_store: ConversationWorkspaceStore,
    conversation_id: uuid.UUID,
    parts: tuple[str, ...],
    *,
    max_bytes: int,
) -> bytes:
    try:
        with workspace_store._conversation_lock(conversation_id):
            root_fd = workspace_store._open_root()
            try:
                conv_fd, _ = workspace_store._open_conv_dir(
                    root_fd, conversation_id, create=False
                )
                try:
                    parent_fd = workspace_store._open_dir_rel(
                        conv_fd, parts[:-1], create=False
                    )
                    try:
                        file_fd, st = workspace_store._open_regular_file(
                            parent_fd, parts[-1]
                        )
                        try:
                            if st.st_size > max_bytes:
                                raise WorkspaceRegistrationError(
                                    "artifact_too_large",
                                    413,
                                    f"File size {st.st_size} exceeds maximum artifact size {max_bytes}",
                                )
                            chunks: list[bytes] = []
                            total = 0
                            while True:
                                chunk = os.read(file_fd, 65536)
                                if not chunk:
                                    break
                                total += len(chunk)
                                if total > max_bytes:
                                    raise WorkspaceRegistrationError(
                                        "artifact_too_large",
                                        413,
                                        f"File exceeds maximum artifact size {max_bytes}",
                                    )
                                chunks.append(chunk)
                            after = os.fstat(file_fd)
                            if (
                                not stat.S_ISREG(after.st_mode)
                                or after.st_nlink != 1
                                or (st.st_dev, st.st_ino) != (after.st_dev, after.st_ino)
                            ):
                                raise WorkspaceRegistrationError(
                                    "not_regular_file",
                                    422,
                                    "Workspace file changed or is not a safe regular file",
                                )
                            return b"".join(chunks)
                        finally:
                            os.close(file_fd)
                    finally:
                        os.close(parent_fd)
                finally:
                    os.close(conv_fd)
            finally:
                os.close(root_fd)
    except WorkspaceStoreError as exc:
        raise _map_workspace_store_error(exc) from exc


def register_workspace_file_as_artifact(
    db: Session,
    *,
    user_id: uuid.UUID,
    conversation_id: uuid.UUID,
    relative_path: str,
    display_name: str | None = None,
    media_type: str | None = None,
    kind: str = "analysis_output",
    source: str = "user",
    request_key: str | None = None,
    originating_run_id: uuid.UUID | None = None,
    originating_operation_id: uuid.UUID | None = None,
    workspace_store: ConversationWorkspaceStore | None = None,
    artifact_store: LocalArtifactStore | None = None,
) -> Artifact:
    """Snapshot a regular workspace file into immutable artifact storage.

    Operates inside the caller's DB transaction without committing so routes
    and tool handlers control transaction boundaries.
    """
    try:
        conv_uuid = (
            conversation_id
            if isinstance(conversation_id, uuid.UUID)
            else uuid.UUID(str(conversation_id))
        )
    except (TypeError, ValueError) as exc:
        raise WorkspaceRegistrationError(
            "invalid_conversation_id", 422, "Invalid conversation ID format"
        ) from exc

    try:
        conversation, project = get_owned_conversation_scope(
            db,
            owner_id=user_id,
            conversation_id=conv_uuid,
            for_update=True,
        )
    except ConversationLifecycleError as exc:
        raise WorkspaceRegistrationError(
            "conversation_not_found", 404, "Conversation not found"
        ) from exc

    try:
        assert_active_conversation(conversation, project)
    except ArchiveStateError as exc:
        message = (
            "Restore this project before making changes."
            if exc.code == "project_archived"
            else "Restore this conversation before continuing."
        )
        raise WorkspaceRegistrationError(exc.code, 409, message) from exc

    try:
        parts = _parse_rel_path(relative_path, allow_root=False)
    except WorkspaceStoreError as exc:
        raise _map_workspace_store_error(exc) from exc

    ws_store = workspace_store or _default_workspace_store()
    try:
        art_store = artifact_store or configured_store()
        art_store.verify()
    except ArtifactStorageError as exc:
        raise WorkspaceRegistrationError(
            "artifact_storage_unavailable", 503, "Artifact storage is unavailable"
        ) from exc

    max_size = (
        settings.artifact_upload_max_bytes
        if source == "user"
        else min(settings.workspace_max_file_bytes, settings.artifact_upload_max_bytes)
    )
    raw = _read_workspace_file_bytes(
        ws_store, conversation.id, parts, max_bytes=max_size
    )

    resolved_media_type = _resolve_media_type(parts[-1], media_type, source=source)
    _validate_content_bytes(raw, resolved_media_type)

    digest = hashlib.sha256(raw).hexdigest()
    size_bytes = len(raw)
    safe_name = display_name if display_name is not None else parts[-1]
    effective_request_key = request_key or str(uuid.uuid4())

    try:
        artifact = reserve_artifact(
            db,
            conversation.id,
            conversation.project_id,
            size_bytes,
            kind,
            effective_request_key,
            expected_sha256=digest,
            display_name=safe_name,
            media_type=resolved_media_type,
            source=source,
            originating_run_id=originating_run_id,
            originating_operation_id=originating_operation_id,
        )
    except HTTPException as exc:
        raise _http_exc_to_registration_error(exc) from exc

    if artifact.status == "ready":
        if artifact.size_bytes != size_bytes or artifact.sha256 != digest:
            raise WorkspaceRegistrationError(
                "artifact_request_conflict",
                409,
                "Idempotency-Key already has different content",
            )
        return artifact

    observed = ArtifactRef(
        id=artifact.id,
        sha256=digest,
        size_bytes=size_bytes,
        media_type=resolved_media_type,
    )
    staged: StagedArtifact | None = None
    published = False
    try:
        staged = art_store.stage(
            artifact.id,
            (raw,),
            observed,
            project_id=conversation.project_id,
            conversation_id=conversation.id,
        )
        art_store.publish_file(staged, artifact.relative_storage_key)
        published = True
        ready = mark_artifact_ready(db, artifact.id, observed)
        append_event(
            db=db,
            conversation_id=conversation.id,
            run_id=originating_run_id,
            event_type="artifact.created",
            payload={
                "schema_version": 1,
                "artifact_id": str(ready.id),
                "sha256": ready.sha256,
                "size_bytes": ready.size_bytes,
                "media_type": ready.media_type,
                "name": ready.display_name,
                "source": ready.source,
                "status": ready.status,
            },
            actor_id=user_id,
        )
        return ready
    except Exception as exc:
        try:
            art_store.remove_staging(
                artifact.id, conversation.project_id, conversation.id
            )
        except ArtifactStorageError:
            pass
        if published:
            try:
                art_store.remove_unpublished(
                    artifact.relative_storage_key,
                    expected_size=size_bytes,
                    expected_sha256=digest,
                )
            except ArtifactStorageError:
                pass
        try:
            release_artifact_reservation(db, artifact.id)
        except (HTTPException, SQLAlchemyError):
            pass
        if isinstance(exc, WorkspaceRegistrationError):
            raise
        if isinstance(exc, HTTPException):
            raise _http_exc_to_registration_error(exc) from exc
        if isinstance(exc, ArtifactStorageError):
            raise WorkspaceRegistrationError(
                "artifact_storage_unavailable", 503, "Artifact storage is unavailable"
            ) from exc
        raise
