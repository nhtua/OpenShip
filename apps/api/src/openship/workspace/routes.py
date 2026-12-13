import asyncio
import base64
import json
import os
import uuid
from datetime import datetime
from typing import Literal, NoReturn
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import func, or_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from ..artifacts.contracts import ArtifactSummary
from ..artifacts.filesystem import ArtifactStorageError
from ..artifacts.models import Artifact
from ..artifacts.routes import configured_store
from ..artifacts.service import mark_artifact_unavailable
from ..auth.models import User
from ..auth.routes import require_jwt
from ..chat.lifecycle import list_owned_conversations
from ..chat.models import Conversation, Message
from ..chat.schemas import conversation_response
from ..database.session import get_db
from .factory import build_workspace_store
from .registration import (
    WorkspaceRegistrationError,
    register_workspace_file_as_artifact,
)
from .schemas import WorkspaceRegisterArtifactRequest
from .service import WorkspaceServiceError, read_workspace
from .store import ConversationWorkspaceStore, WorkspaceStoreError, _parse_rel_path

router = APIRouter(prefix="/api", tags=["workspace"])


_WORKSPACE_STORE_HTTP_STATUS = {
    "path_not_found": 404,
    "workspace_unavailable": 503,
    "workspace_io_error": 503,
    "file_too_large": 413,
}


def configured_workspace_store() -> ConversationWorkspaceStore:
    """Build the configured per-conversation POSIX workspace store."""
    return build_workspace_store()


def _require_owned_conversation(
    db: Session, user_id: uuid.UUID, conversation_id: str
) -> Conversation:
    try:
        parsed_id = uuid.UUID(conversation_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "error": {
                    "code": "invalid_conversation_id",
                    "message": "Invalid conversation ID format",
                }
            },
        ) from exc
    conversation = (
        db.query(Conversation)
        .filter(Conversation.id == parsed_id, Conversation.user_id == user_id)
        .first()
    )
    if conversation is None:
        raise HTTPException(
            status_code=404,
            detail={"error": {"code": "conversation_not_found", "message": "Conversation not found"}},
        )
    return conversation


def _raise_workspace_store_http_error(exc: WorkspaceStoreError) -> NoReturn:
    status_code = _WORKSPACE_STORE_HTTP_STATUS.get(exc.code, 422)
    message = (
        "Conversation workspace is unavailable"
        if status_code == 503
        else str(exc)
    )
    raise HTTPException(
        status_code=status_code,
        detail={"error": {"code": exc.code, "message": message}},
    ) from exc


def _open_verified_download(
    store: ConversationWorkspaceStore,
    conversation_id: uuid.UUID,
    path: str,
) -> tuple[int, os.stat_result, str]:
    parts = _parse_rel_path(path, allow_root=False)
    with store._conversation_lock(conversation_id):
        root_fd = store._open_root()
        try:
            conv_fd, _ = store._open_conv_dir(root_fd, conversation_id, create=False)
            try:
                parent_fd = store._open_dir_rel(conv_fd, parts[:-1], create=False)
                try:
                    file_fd, st = store._open_regular_file(parent_fd, parts[-1])
                finally:
                    os.close(parent_fd)
            finally:
                os.close(conv_fd)
        finally:
            os.close(root_fd)
    return file_fd, st, parts[-1]


def _workspace_cursor_encode(created_at: datetime, artifact_id: uuid.UUID) -> str:
    raw = f"{created_at.isoformat()}|{artifact_id}".encode()
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _workspace_cursor_decode(value: str) -> tuple[datetime, uuid.UUID]:
    try:
        if len(value) > 256:
            raise ValueError
        padded = value + "=" * (-len(value) % 4)
        raw = base64.b64decode(padded.encode("ascii"), altchars=b"-_", validate=True)
        timestamp, artifact_id = raw.decode("utf-8").rsplit("|", 1)
        return datetime.fromisoformat(timestamp), uuid.UUID(artifact_id)
    except (ValueError, UnicodeDecodeError, base64.binascii.Error) as exc:
        raise HTTPException(
            status_code=422,
            detail={"error": {"code": "invalid_workspace_cursor", "message": "Workspace file cursor is invalid"}},
        ) from exc


@router.get("/workspace")
async def get_workspace(
    user: User = Depends(require_jwt),
):
    """Get the current user's workspace information."""
    return {
        "user": {
            "id": str(user.id),
            "username": user.username,
        },
        "workspace": {
            "name": f"{user.username}'s workspace",
            "user_id": str(user.id),
        },
    }


@router.get("/conversations/{conversation_id}/workspace")
async def get_conversation_workspace(
    conversation_id: str,
    limit: int = Query(default=20, ge=1, le=50),
    cursor: str | None = Query(default=None, max_length=256),
    db: Session = Depends(get_db),
    user: User = Depends(require_jwt),
):
    """Return the stable association, safe quota summary and one file page."""
    conversation = _require_owned_conversation(db, user.id, conversation_id)
    try:
        workspace = read_workspace(
            db,
            user.id,
            conversation.id,
            configured_store(),
        )
    except WorkspaceServiceError as exc:
        db.rollback()
        raise HTTPException(
            status_code=503 if exc.code == "workspace_unavailable" else 404,
            detail={"error": {"code": exc.code, "message": "Conversation workspace is unavailable"}},
        ) from exc
    except (ArtifactStorageError, SQLAlchemyError):
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail={"error": {"code": "workspace_unavailable", "message": "Conversation workspace is unavailable"}},
        ) from None

    query = db.query(Artifact).filter(
        Artifact.conversation_id == conversation.id,
        Artifact.project_id == conversation.project_id,
        Artifact.status.in_(("ready", "unavailable", "deleting", "deleted")),
    )
    if cursor:
        timestamp, artifact_id = _workspace_cursor_decode(cursor)
        if db.get_bind().dialect.name == "sqlite":
            artifact_time = func.strftime("%Y-%m-%d %H:%M:%f", Artifact.created_at)
            cursor_time = func.strftime("%Y-%m-%d %H:%M:%f", timestamp)
        else:
            artifact_time = Artifact.created_at
            cursor_time = timestamp
        query = query.filter(
            or_(
                artifact_time < cursor_time,
                (artifact_time == cursor_time) & (Artifact.id < artifact_id),
            )
        )
    rows = query.order_by(Artifact.created_at.desc(), Artifact.id.desc()).limit(limit + 1).all()
    more = len(rows) > limit
    rows = rows[:limit]
    return {
        "workspace": workspace,
        "files": {
            "items": [
                ArtifactSummary(
                    id=row.id,
                    sha256=row.sha256,
                    size_bytes=row.size_bytes,
                    media_type=row.media_type,
                    conversation_id=row.conversation_id,
                    project_id=row.project_id,
                    name=row.display_name,
                    source=row.source,
                    status=row.status,
                    created_at=row.created_at,
                    mutability=row.mutability,
                    workspace_path=row.workspace_path,
                ).model_dump(mode="json")
                for row in rows
            ],
            "next_cursor": (
                _workspace_cursor_encode(rows[-1].created_at, rows[-1].id)
                if more and rows
                else None
            ),
        },
    }


@router.post(
    "/conversations/{conversation_id}/workspace/files/register",
    status_code=201,
    response_model=ArtifactSummary,
)
async def register_conversation_workspace_file(
    conversation_id: str,
    body: WorkspaceRegisterArtifactRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    db: Session = Depends(get_db),
    user: User = Depends(require_jwt),
):
    """Snapshot a regular workspace file into immutable conversation artifact storage."""
    try:
        conversation_uuid = uuid.UUID(conversation_id)
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "error": {
                    "code": "invalid_conversation_id",
                    "message": "Invalid conversation ID format",
                }
            },
        ) from exc

    request_key = body.request_key or idempotency_key
    try:
        artifact = register_workspace_file_as_artifact(
            db,
            user_id=user.id,
            conversation_id=conversation_uuid,
            relative_path=body.path,
            display_name=body.display_name,
            media_type=body.media_type,
            kind="analysis_output",
            source="user",
            request_key=request_key,
            workspace_store=configured_workspace_store(),
            artifact_store=configured_store(),
        )
        db.commit()
        db.refresh(artifact)
    except WorkspaceRegistrationError as exc:
        db.rollback()
        raise HTTPException(
            status_code=exc.status_code,
            detail={"error": {"code": exc.code, "message": exc.message}},
        ) from exc
    except ArtifactStorageError as exc:
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail={
                "error": {
                    "code": "artifact_storage_unavailable",
                    "message": "Artifact storage is unavailable",
                }
            },
        ) from exc
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail={
                "error": {
                    "code": "artifact_storage_unavailable",
                    "message": "Artifact registration failed",
                }
            },
        ) from exc

    return ArtifactSummary(
        id=artifact.id,
        sha256=artifact.sha256,
        size_bytes=artifact.size_bytes,
        media_type=artifact.media_type,
        conversation_id=artifact.conversation_id,
        project_id=artifact.project_id,
        name=artifact.display_name,
        source=artifact.source,
        status=artifact.status,
        created_at=artifact.created_at,
        mutability=artifact.mutability,
        workspace_path=artifact.workspace_path,
    )


@router.get("/conversations/{conversation_id}/workspace/files/{artifact_id}")
async def read_conversation_workspace_file(
    conversation_id: str,
    artifact_id: str,
    offset: int = Query(default=0, ge=0),
    max_bytes: int = Query(default=8 * 1024, ge=4, le=16 * 1024),
    db: Session = Depends(get_db),
    user: User = Depends(require_jwt),
):
    """Read a bounded byte range from one exact file in an owned conversation."""
    try:
        conversation_uuid = uuid.UUID(conversation_id)
        artifact_uuid = uuid.UUID(artifact_id)
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=422,
            detail={"error": {"code": "invalid_workspace_file_request", "message": "Workspace file request is invalid"}},
        ) from exc
    if offset < 0 or max_bytes < 4 or max_bytes > 16 * 1024:
        raise HTTPException(
            status_code=422,
            detail={"error": {"code": "invalid_workspace_file_request", "message": "Workspace file request is invalid"}},
        )
    conversation = (
        db.query(Conversation)
        .filter(
            Conversation.id == conversation_uuid,
            Conversation.user_id == user.id,
        )
        .first()
    )
    if conversation is None:
        raise HTTPException(
            status_code=404,
            detail={"error": {"code": "conversation_not_found", "message": "Conversation not found"}},
        )

    store = configured_store()
    try:
        workspace = read_workspace(db, user.id, conversation.id, store)
    except WorkspaceServiceError as exc:
        db.rollback()
        status = 404 if exc.code == "conversation_not_found" else 503
        raise HTTPException(
            status_code=status,
            detail={
                "error": {
                    "code": exc.code,
                    "message": "Conversation workspace is unavailable",
                }
            },
        ) from None
    except (ArtifactStorageError, SQLAlchemyError):
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail={"error": {"code": "workspace_unavailable", "message": "Conversation workspace is unavailable"}},
        ) from None

    if workspace["status"] != "available":
        raise HTTPException(
            status_code=503,
            detail={"error": {"code": "workspace_unavailable", "message": "The conversation workspace is unavailable."}},
        )

    artifact = (
        db.query(Artifact)
        .filter(
            Artifact.id == artifact_uuid,
            Artifact.conversation_id == conversation.id,
            Artifact.project_id == conversation.project_id,
            Artifact.status == "ready",
            Artifact.mutability == "immutable",
        )
        .first()
    )
    if artifact is None:
        raise HTTPException(
            status_code=404,
            detail={"error": {"code": "artifact_not_found", "message": "The requested file is not available in this conversation."}},
        )
    if artifact.media_type not in ("text/plain", "application/json"):
        raise HTTPException(
            status_code=503,
            detail={"error": {"code": "artifact_unavailable", "message": "The saved file could not be verified in storage."}},
        )
    if offset > artifact.size_bytes:
        raise HTTPException(
            status_code=422,
            detail={"error": {"code": "invalid_offset", "message": "The requested byte offset is invalid."}},
        )

    try:
        stream = store.open_verified(artifact)
        try:
            stream.seek(offset)
            current = stream.read(1)
            if current and current[0] & 0xC0 == 0x80:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "error": {
                            "code": "invalid_utf8_boundary",
                            "message": "The requested byte offset is not on a UTF-8 boundary.",
                        }
                    },
                )
            stream.seek(offset)
            raw = stream.read(max_bytes + 3)
        finally:
            stream.close()
        chosen = None
        for length in range(min(max_bytes, len(raw)), -1, -1):
            try:
                chosen = raw[:length].decode("utf-8", "strict")
                break
            except UnicodeDecodeError:
                continue
        if chosen is None:
            raise ArtifactStorageError("unreadable utf-8 artifact")
    except HTTPException:
        raise
    except ArtifactStorageError:
        try:
            mark_artifact_unavailable(db, artifact.id)
            db.commit()
        except Exception:  # noqa: BLE001 - failure stays a fixed unavailable result.
            db.rollback()
        raise HTTPException(
            status_code=503,
            detail={"error": {"code": "artifact_unavailable", "message": "The saved file could not be verified in storage."}},
        ) from None

    while True:
        next_offset = offset + len(chosen.encode("utf-8"))
        payload = {
            "workspace_id": workspace["id"],
            "artifact_id": str(artifact.id),
            "version_id": str(artifact.id),
            "sha256": artifact.sha256,
            "media_type": artifact.media_type,
            "size_bytes": artifact.size_bytes,
            "offset": offset,
            "content": chosen,
            "next_offset": next_offset if next_offset < artifact.size_bytes else None,
        }
        if len(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")) <= 16 * 1024:
            return payload
        if not chosen:
            raise HTTPException(
                status_code=503,
                detail={"error": {"code": "workspace_unavailable", "message": "The conversation workspace is unavailable."}},
            )
        chosen = chosen[:-1]


@router.get("/conversations/{conversation_id}/workspace/tree")
async def list_conversation_workspace_tree(
    conversation_id: str,
    path: str = Query(default="."),
    depth: int = Query(default=1, ge=1, le=5),
    limit: int = Query(default=100, ge=1, le=500),
    cursor: str | None = Query(default=None, max_length=1024),
    db: Session = Depends(get_db),
    user: User = Depends(require_jwt),
):
    """List directory entries in an owned conversation workspace without following symlinks."""
    conversation = _require_owned_conversation(db, user.id, conversation_id)
    store = configured_workspace_store()
    try:
        # The whole tree is walked and stat'ed before `limit` applies, so the walk
        # runs in a thread: the event loop keeps serving every other request.
        return await asyncio.to_thread(
            store.list_dir,
            conversation.id,
            path,
            depth=depth,
            limit=limit,
            cursor=cursor,
        )
    except WorkspaceStoreError as exc:
        _raise_workspace_store_http_error(exc)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail={"error": {"code": "invalid_workspace_tree_request", "message": str(exc)}},
        ) from exc


@router.get("/conversations/{conversation_id}/workspace/file")
async def slice_conversation_workspace_file(
    conversation_id: str,
    path: str = Query(...),
    start_line: int = Query(default=1, ge=1),
    max_lines: int = Query(default=200, ge=1, le=1000),
    max_bytes: int = Query(default=12 * 1024, ge=1, le=64 * 1024),
    db: Session = Depends(get_db),
    user: User = Depends(require_jwt),
):
    """Read a bounded UTF-8 line slice from a regular file in the conversation workspace."""
    conversation = _require_owned_conversation(db, user.id, conversation_id)
    store = configured_workspace_store()
    try:
        # The whole file is hashed and scanned before the window returns, so the
        # read runs in a thread: the event loop keeps serving every other request.
        return await asyncio.to_thread(
            store.read_file,
            conversation.id,
            path,
            start_line=start_line,
            max_lines=max_lines,
            max_bytes=max_bytes,
        )
    except WorkspaceStoreError as exc:
        _raise_workspace_store_http_error(exc)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail={"error": {"code": "invalid_workspace_file_request", "message": str(exc)}},
        ) from exc


@router.get("/conversations/{conversation_id}/workspace/download")
async def download_conversation_workspace_file(
    conversation_id: str,
    path: str = Query(...),
    db: Session = Depends(get_db),
    user: User = Depends(require_jwt),
):
    """Stream verified regular file bytes from an owned conversation workspace."""
    conversation = _require_owned_conversation(db, user.id, conversation_id)
    store = configured_workspace_store()
    try:
        # Opening, locking, and verifying the file touches the filesystem, so it
        # runs in a thread: the event loop keeps serving every other request.
        file_fd, st, leaf = await asyncio.to_thread(
            _open_verified_download, store, conversation.id, path
        )
    except WorkspaceStoreError as exc:
        _raise_workspace_store_http_error(exc)

    try:
        stream = os.fdopen(file_fd, "rb")
    except BaseException:
        os.close(file_fd)
        raise

    def _iter_chunks():
        try:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                yield chunk
        finally:
            stream.close()

    ascii_name = (
        "".join(
            ch if 32 <= ord(ch) < 127 and ch not in {'"', "\\", ";"} else "_"
            for ch in leaf
        )
        or "download"
    )
    encoded_name = quote(leaf, safe="")
    headers = {
        "Content-Disposition": (
            f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{encoded_name}'
        ),
        "X-Content-Type-Options": "nosniff",
        "Content-Length": str(st.st_size),
        "Cache-Control": "no-store",
    }
    return StreamingResponse(
        _iter_chunks(),
        media_type="application/octet-stream",
        headers=headers,
    )


@router.get("/workspace/conversations")
async def list_conversations(
    db: Session = Depends(get_db),
    user: User = Depends(require_jwt),
    state: Literal["active", "archived"] = "active",
):
    """List the same lifecycle scopes as the chat API, with message counts."""
    scopes = list_owned_conversations(db, owner_id=user.id, state=state)
    conversation_ids = [conversation.id for conversation, _project in scopes]
    count_map = {}
    if conversation_ids:
        message_counts = (
            db.query(Message.conversation_id, func.count().label("count"))
            .filter(Message.conversation_id.in_(conversation_ids))
            .group_by(Message.conversation_id)
            .all()
        )
        count_map = {row.conversation_id: row.count for row in message_counts}

    return [
        {
            **conversation_response(conversation, project).model_dump(mode="json"),
            "message_count": count_map.get(conversation.id, 0),
        }
        for conversation, project in scopes
    ]
