"""Ordered append and complete read path for session message deltas."""

from __future__ import annotations

import json
from uuid import UUID

from sqlalchemy.orm import Session

from ...chat.models import Message
from ...providers.contracts import ChatMessage
from ..models import RunTranscriptRecord
from .models import ConversationSession, SessionEntry
from .state import ConversationEntry, ConversationIntegrityError, EntryProvenance


def append_session_entry(
    db: Session,
    *,
    session_id: UUID,
    stable_id: str,
    provenance: str,
    reference_type: str,
    reference_id: UUID | str,
) -> SessionEntry:
    """Allocate a stable sequence while holding the session row lock.

    The caller owns the transaction and must commit.
    """
    session = (
        db.query(ConversationSession)
        .filter(ConversationSession.id == session_id)
        .with_for_update()
        .one_or_none()
    )
    if session is None:
        raise ConversationIntegrityError(f"session {session_id} does not exist")
    last = (
        db.query(SessionEntry.sequence)
        .filter(SessionEntry.session_id == session_id)
        .order_by(SessionEntry.sequence.desc())
        .first()
    )
    row = SessionEntry(
        session_id=session_id,
        stable_id=stable_id,
        sequence=(last[0] + 1 if last else 0),
        provenance=provenance,
        reference_type=reference_type,
        reference_id=str(reference_id),
    )
    db.add(row)
    db.flush()
    return row


def read_session_delta(
    db: Session,
    *,
    session_id: UUID,
    after_sequence: int,
    through_sequence: int,
) -> tuple[ConversationEntry, ...]:
    """Resolve all message-bearing references in the requested inclusive range.

    Assistant tool-call planning records remain private; public assistant
    replies represented by both stores are emitted once, preferring Message.
    """
    if after_sequence < -1 or through_sequence < after_sequence:
        raise ValueError("invalid session sequence range")
    rows = (
        db.query(SessionEntry)
        .filter(
            SessionEntry.session_id == session_id,
            SessionEntry.sequence > after_sequence,
            SessionEntry.sequence <= through_sequence,
        )
        .order_by(SessionEntry.sequence, SessionEntry.id)
        .all()
    )
    resolved: list[ConversationEntry] = []
    for row in rows:
        reference_id = row.reference_id
        try:
            if row.reference_type == "message":
                message_row = db.query(Message).filter(Message.id == UUID(reference_id)).one_or_none()
                if message_row is None:
                    raise ConversationIntegrityError(f"missing message reference {reference_id}")
                message = ChatMessage(role=message_row.role, content=message_row.content)
                run_id = message_row.run_id
            elif row.reference_type == "transcript":
                transcript = (
                    db.query(RunTranscriptRecord)
                    .filter(RunTranscriptRecord.id == UUID(reference_id))
                    .one_or_none()
                )
                if transcript is None:
                    raise ConversationIntegrityError(f"missing transcript reference {reference_id}")
                message = ChatMessage.model_validate_json(transcript.message_json)
                run_id = transcript.run_id
            elif row.reference_type == "operation":
                # Operation outcomes remain in their owning store and are not
                # copied into conversation messages.
                continue
            else:
                raise ConversationIntegrityError(
                    f"unsupported reference type {row.reference_type!r}"
                )
            op_id = None
            if message.role == "tool":
                try:
                    payload = json.loads(message.content)
                    if isinstance(payload, dict) and payload.get("operation_id"):
                        op_id = UUID(str(payload["operation_id"]))
                except (ValueError, TypeError):
                    pass
            provenance_kind = row.provenance
            kind = provenance_kind if provenance_kind in {
                "message", "transcript", "operation", "historical"
            } else ("message" if row.reference_type == "message" else "transcript")
            resolved.append(
                ConversationEntry(
                    id=row.id,
                    sequence=row.sequence,
                    provenance=EntryProvenance(
                        kind=kind,
                        record_id=UUID(reference_id),
                        run_id=run_id,
                        operation_id=op_id,
                    ),
                    message=message,
                )
            )
        except ConversationIntegrityError:
            raise
        except (ValueError, TypeError) as invalid:
            raise ConversationIntegrityError(
                f"malformed {row.reference_type} reference {reference_id}"
            ) from invalid

    # Suppress transcript copies of public replies already represented by a Message.
    public_replies = {
        (entry.provenance.run_id, entry.message.content)
        for entry in resolved
        if entry.provenance.kind == "message" and entry.message.role == "assistant"
    }
    filtered = [
        entry for entry in resolved
        if not (
            entry.provenance.kind == "transcript"
            and entry.message.role == "assistant"
            and not entry.message.tool_calls
            and (entry.provenance.run_id, entry.message.content) in public_replies
        )
        and not (
            entry.provenance.kind == "transcript"
            and entry.message.role == "assistant"
            and bool(entry.message.tool_calls)
        )
    ]
    return tuple(filtered)
