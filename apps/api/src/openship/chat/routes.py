import json
import logging
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..artifacts.filesystem import ArtifactStorageError
from ..artifacts.models import Artifact
from ..artifacts.routes import configured_store
from ..auth.models import User
from ..auth.routes import require_jwt
from ..chat.lifecycle import (
    ConversationLifecycleError,
    archive_conversation,
    delete_conversation,
    get_owned_conversation_scope,
    list_owned_conversations,
    restore_conversation,
)
from ..chat.models import Conversation, Message
from ..chat.schemas import ConversationResponse, conversation_response
from ..database.session import get_db
from ..runs.inbox.models import ConversationInboxEntry
from ..runs.sessions.eligibility import RUNTIME_GENERATION
from ..workspace.lifecycle import ArchiveStateError, archive_http_error
from ..workspace.projects import ProjectLifecycleError, select_project_for_conversation
from ..workspace.service import WorkspaceServiceError, ensure_workspace

router = APIRouter(prefix="/api", tags=["chat"])
logger = logging.getLogger(__name__)


class ConversationCreateRequest(BaseModel):
    title: str = "New Conversation"
    project_id: uuid.UUID | None = None


@router.get("/conversations")
async def list_conversations(
    db: Session = Depends(get_db),
    user: User = Depends(require_jwt),
    state: Literal["active", "archived"] = "active",
):
    return [
        conversation_response(conversation, project)
        for conversation, project in list_owned_conversations(
            db, owner_id=user.id, state=state
        )
    ]


@router.post("/conversations", status_code=201)
async def create_conversation(
    req: ConversationCreateRequest,
    db: Session = Depends(get_db),
    user: User = Depends(require_jwt),
):
    try:
        project = select_project_for_conversation(
            db,
            owner_id=user.id,
            project_id=req.project_id,
        )
    except ArchiveStateError as exc:
        db.rollback()
        raise archive_http_error(exc) from None
    except ProjectLifecycleError as exc:
        db.rollback()
        status_code = 409 if exc.code == "project_required" else 404
        message = (
            "Choose a project before creating a conversation"
            if exc.code == "project_required"
            else "Project not found"
        )
        raise HTTPException(
            status_code=status_code,
            detail={
                "error": {
                    "code": exc.code,
                    "message": message,
                }
            },
        ) from None

    conv = Conversation(
        user_id=user.id,
        project_id=project.id,
        title=req.title,
        # The creation door assigns this runtime's generation. Clients carry no
        # such field, so an existing (older) conversation is never relabeled.
        agent_runtime=RUNTIME_GENERATION,
    )
    db.add(conv)
    db.flush()
    try:
        ensure_workspace(db, user.id, conv.id, configured_store())
    except (WorkspaceServiceError, ArtifactStorageError) as exc:
        # The row is bound in this same transaction. A storage door that cannot
        # be named (no configured identity) must not refuse the conversation:
        # the workspace maintenance backfill binds the row once storage exists.
        logger.warning("conversation_workspace_unbound error=%s", exc)
    db.commit()
    db.refresh(conv)

    return conversation_response(conv, project)


@router.get("/conversations/{conversation_id}", response_model=ConversationResponse)
async def get_conversation(
    conversation_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User = Depends(require_jwt),
):
    try:
        conversation, project = get_owned_conversation_scope(
            db,
            owner_id=user.id,
            conversation_id=conversation_id,
        )
    except ConversationLifecycleError:
        raise HTTPException(
            status_code=404,
            detail={
                "error": {
                    "code": "conversation_not_found",
                    "message": "Conversation not found",
                }
            },
        ) from None
    return conversation_response(conversation, project)


@router.post(
    "/conversations/{conversation_id}/archive", response_model=ConversationResponse
)
async def archive_conversation_route(
    conversation_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User = Depends(require_jwt),
):
    try:
        conversation, project = archive_conversation(
            db,
            owner_id=user.id,
            conversation_id=conversation_id,
        )
        db.commit()
        return conversation_response(conversation, project)
    except ArchiveStateError as exc:
        db.rollback()
        raise archive_http_error(exc) from None
    except ConversationLifecycleError:
        db.rollback()
        raise HTTPException(
            status_code=404,
            detail={
                "error": {
                    "code": "conversation_not_found",
                    "message": "Conversation not found",
                }
            },
        ) from None


@router.post(
    "/conversations/{conversation_id}/restore", response_model=ConversationResponse
)
async def restore_conversation_route(
    conversation_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User = Depends(require_jwt),
):
    try:
        conversation, project = restore_conversation(
            db,
            owner_id=user.id,
            conversation_id=conversation_id,
        )
        db.commit()
        try:
            from ..runs.inbox.promotion import promote_next_message

            promote_next_message(db, conversation_id=conversation_id)
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("inbox promotion after restore failed")
        return conversation_response(conversation, project)
    except ArchiveStateError as exc:
        db.rollback()
        raise archive_http_error(exc) from None
    except ConversationLifecycleError:
        db.rollback()
        raise HTTPException(
            status_code=404,
            detail={
                "error": {
                    "code": "conversation_not_found",
                    "message": "Conversation not found",
                }
            },
        ) from None


@router.delete("/conversations/{conversation_id}", status_code=204)
async def delete_conversation_route(
    conversation_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User = Depends(require_jwt),
):
    try:
        delete_conversation(
            db,
            owner_id=user.id,
            conversation_id=conversation_id,
        )
        db.commit()
    except ArchiveStateError as exc:
        db.rollback()
        raise archive_http_error(exc) from None
    except ConversationLifecycleError:
        db.rollback()
        raise HTTPException(
            status_code=404,
            detail={
                "error": {
                    "code": "conversation_not_found",
                    "message": "Conversation not found",
                }
            },
        ) from None


def _message_attachments(
    db: Session, conversation_id: uuid.UUID
) -> dict[uuid.UUID, list[dict]]:
    inbox_rows = (
        db.query(ConversationInboxEntry.message_id, ConversationInboxEntry.request_json)
        .filter(ConversationInboxEntry.conversation_id == conversation_id)
        .all()
    )
    by_message: dict[uuid.UUID, list[uuid.UUID]] = {}
    all_ids: set[uuid.UUID] = set()
    for message_id, request_json in inbox_rows:
        try:
            parsed = json.loads(request_json or "{}")
            raw_ids = parsed.get("artifact_ids") or ()
        except (json.JSONDecodeError, TypeError, AttributeError):
            continue
        ids: list[uuid.UUID] = []
        for raw in raw_ids:
            try:
                parsed_id = uuid.UUID(str(raw))
            except (TypeError, ValueError):
                continue
            if parsed_id not in ids:
                ids.append(parsed_id)
                all_ids.add(parsed_id)
        if ids:
            by_message[message_id] = ids
    if not all_ids:
        return {}
    artifacts = {
        row.id: row
        for row in db.query(Artifact)
        .filter(
            Artifact.conversation_id == conversation_id,
            Artifact.id.in_(all_ids),
        )
        .all()
    }
    return {
        message_id: [
            {
                "id": str(art.id),
                "name": art.display_name,
                "media_type": art.media_type,
                "size_bytes": art.size_bytes,
                "status": art.status,
            }
            for art_id in ids
            if (art := artifacts.get(art_id)) is not None
        ]
        for message_id, ids in by_message.items()
    }


@router.get("/conversations/{conversation_id}/messages")
async def get_conversation_messages(
    conversation_id: uuid.UUID,
    db: Session = Depends(get_db),
    user: User = Depends(require_jwt),
):
    conv = db.query(Conversation).filter(
        Conversation.id == conversation_id,
        Conversation.user_id == user.id,
    ).first()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")

    messages = (
        db.query(Message)
        .filter(Message.conversation_id == conversation_id)
        .order_by(Message.created_at.asc())
        .all()
    )
    attachments_by_msg = _message_attachments(db, conversation_id)

    return [
        {
            "id": str(msg.id),
            "run_id": str(msg.run_id) if msg.run_id else None,
            "role": msg.role,
            "content": msg.content,
            "created_at": msg.created_at.isoformat(),
            **(
                {"attachments": attachments_by_msg[msg.id]}
                if attachments_by_msg.get(msg.id)
                else {}
            ),
        }
        for msg in messages
    ]
