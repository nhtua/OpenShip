"""Server-assigned runtime generation: the boundary of this v6-native runtime.

Only conversations the server marked when it created them belong to this
runtime. The marker is written by the creation door itself, never accepted
from a client, never backfilled and never inferred from the absence of a
session: an experiment's graph-6 session from an earlier generation stays
outside this boundary because its conversation carries no marker (or a
foreign one), so no old checkpoint is ever loaded into the rewritten state
schema and no scan ever claims old work.
"""

from __future__ import annotations

from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import ColumnElement
from sqlalchemy.orm import Session

from ...chat.models import Conversation
from .models import ConversationSession

#: The one generation this runtime serves. This module owns the spelling; the
#: creation door writes exactly it and ``ExecutionConfigV6.runtime_generation``
#: admits exactly it.
RUNTIME_GENERATION = "v6-native-1"

#: The session state schema this runtime writes. A session at any other state
#: version belongs to an older graph and is never driven by this runtime.
STATE_VERSION = 2


def native_conversation_predicate() -> ColumnElement[bool]:
    """SQL predicate selecting exactly this runtime's conversations."""
    return Conversation.agent_runtime == RUNTIME_GENERATION


def native_session_predicate() -> ColumnElement[bool]:
    """SQL predicate for the sessions this runtime's graph can drive."""
    return ConversationSession.state_version == STATE_VERSION


def require_native_conversation(
    db: Session,
    *,
    conversation_id: UUID,
) -> Conversation:
    """Return the conversation this runtime may execute, or refuse the attempt.

    Validation and refusal only: it never imports, creates or mutates a
    session, so a refused old conversation stays byte-identical.
    """
    conversation = db.get(Conversation, conversation_id)
    if conversation is None or conversation.agent_runtime != RUNTIME_GENERATION:
        raise HTTPException(
            status_code=409,
            detail={
                "error": {
                    "code": "conversation_runtime_unavailable",
                    "message": (
                        "That conversation belongs to an earlier runtime; this "
                        "one never executes or rewrites it"
                    ),
                }
            },
        )
    return conversation
