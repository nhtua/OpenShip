"""Ordered append and complete read path for session message deltas."""

from __future__ import annotations

import json
from uuid import UUID, uuid4

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ...chat.models import Message
from ...execution.models import ToolOperation
from ...providers.contracts import ChatMessage
from ..models import Run, RunTranscriptRecord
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
    entry_id: UUID | None = None,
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
    existing = (
        db.query(SessionEntry)
        .filter(
            SessionEntry.session_id == session_id,
            SessionEntry.stable_id == stable_id,
        )
        .first()
    )
    if existing is not None:
        # Replay is a no-op, conflict is an integrity error: a resumed worker
        # re-appends the entry it already landed, and the same stable ID naming
        # the SAME record answers with the committed row instead of paying a
        # second sequence. The same ID naming a DIFFERENT record poisons the
        # session and refuses, leaving the committed entry intact.
        if (
            existing.provenance == provenance
            and existing.reference_type == reference_type
            and str(existing.reference_id) == str(reference_id)
        ):
            return existing
        raise ConversationIntegrityError(
            f"session entry stable ID {stable_id!r} already names another record"
        )
    last = (
        db.query(SessionEntry.sequence)
        .filter(SessionEntry.session_id == session_id)
        .order_by(SessionEntry.sequence.desc())
        .first()
    )
    row = SessionEntry(
        id=entry_id or uuid4(),
        session_id=session_id,
        stable_id=stable_id,
        sequence=(last[0] + 1 if last else 0),
        provenance=provenance,
        reference_type=reference_type,
        reference_id=str(reference_id),
    )
    try:
        with db.begin_nested():
            db.add(row)
            db.flush()
    except IntegrityError as invalid:
        raise ConversationIntegrityError(
            f"session entry stable ID {stable_id!r} conflicts with an existing entry"
        ) from invalid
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
        raise ConversationIntegrityError("invalid session sequence range")
    session = (
        db.query(ConversationSession)
        .filter(ConversationSession.id == session_id)
        .one_or_none()
    )
    if session is None:
        raise ConversationIntegrityError(f"session {session_id} does not exist")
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
        op_id: UUID | None = None
        try:
            if row.reference_type == "message":
                message_row = db.query(Message).filter(Message.id == UUID(reference_id)).one_or_none()
                if message_row is None:
                    raise ConversationIntegrityError(f"missing message reference {reference_id}")
                if message_row.conversation_id != session.conversation_id:
                    raise ConversationIntegrityError(
                        f"message reference {reference_id} belongs to another conversation"
                    )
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
                transcript_run = (
                    db.query(Run).filter(Run.id == transcript.run_id).one_or_none()
                )
                if (
                    transcript_run is None
                    or transcript_run.conversation_id != session.conversation_id
                ):
                    raise ConversationIntegrityError(
                        f"transcript reference {reference_id} belongs to another conversation"
                    )
                message = ChatMessage.model_validate_json(transcript.message_json)
                if message.continuation is not None:
                    message = message.model_copy(update={"continuation": None})
                run_id = transcript.run_id
            elif row.reference_type == "operation":
                operation_id = UUID(reference_id)
                operation = (
                    db.query(ToolOperation)
                    .filter(ToolOperation.id == operation_id)
                    .one_or_none()
                )
                operation_run = (
                    db.query(Run).filter(Run.id == operation.run_id).one_or_none()
                    if operation is not None else None
                )
                if operation is None:
                    raise ConversationIntegrityError(
                        f"missing operation reference {reference_id}"
                    )
                if (
                    operation.conversation_id != session.conversation_id
                    or operation_run is None
                    or operation_run.conversation_id != session.conversation_id
                ):
                    raise ConversationIntegrityError(
                        f"operation reference {reference_id} belongs to another conversation"
                    )
                # A manual-import entry names the operation its maintained
                # manual door committed: the operation's own result is the
                # message-bearing reference into conversation state.
                if operation.result_json is None:
                    raise ConversationIntegrityError(
                        f"operation reference {reference_id} has no committed result"
                    )
                prefix = f"run:{operation.run_id}:"
                call_id = (
                    operation.logical_call_id
                    if operation.logical_call_id.startswith(prefix)
                    else f"{prefix}{operation.logical_call_id}"
                )
                message = ChatMessage(
                    role="tool",
                    content=operation.result_json,
                    name=operation.capability_id,
                    tool_call_id=call_id,
                )
                run_id = operation.run_id
                op_id = operation.id
            else:
                raise ConversationIntegrityError(
                    f"unsupported reference type {row.reference_type!r}"
                )
            if message.role == "tool" and op_id is None:
                try:
                    payload = json.loads(message.content)
                except (ValueError, TypeError):
                    payload = None
                if isinstance(payload, dict) and "operation_id" in payload:
                    try:
                        op_id = UUID(str(payload["operation_id"]))
                    except (ValueError, TypeError, AttributeError) as invalid:
                        raise ConversationIntegrityError(
                            f"invalid operation_id in transcript reference {reference_id}"
                        ) from invalid
                    operation = (
                        db.query(ToolOperation)
                        .filter(ToolOperation.id == op_id)
                        .one_or_none()
                    )
                    operation_run = (
                        db.query(Run).filter(Run.id == operation.run_id).one_or_none()
                        if operation is not None else None
                    )
                    if operation is None:
                        raise ConversationIntegrityError(
                            f"missing operation reference {op_id}"
                        )
                    if (
                        operation.conversation_id != session.conversation_id
                        or operation_run is None
                        or operation_run.conversation_id != session.conversation_id
                    ):
                        raise ConversationIntegrityError(
                            f"operation reference {op_id} belongs to another conversation"
                        )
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

    # Suppress transcript copies of public replies already represented by a Message,
    # and suppress unpaired dangling assistant tool_calls whose tool result never committed.
    public_replies = {
        (entry.provenance.run_id, entry.message.content)
        for entry in resolved
        if entry.provenance.kind == "message" and entry.message.role == "assistant"
    }
    paired_tool_calls = {
        (entry.provenance.run_id, entry.message.tool_call_id, entry.message.name)
        for entry in resolved
        if entry.message.role == "tool" and entry.message.tool_call_id and entry.message.name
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
            and any(
                (entry.provenance.run_id, call.provider_call_id, call.name) not in paired_tool_calls
                for call in entry.message.tool_calls
            )
        )
    ]
    return tuple(filtered)
