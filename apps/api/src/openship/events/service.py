"""Event persistence and snapshot/stream service."""

import json
import uuid
from dataclasses import dataclass

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, update
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

from ..artifacts.contracts import ArtifactSummary
from ..artifacts.models import Artifact
from ..chat.lifecycle import ConversationLifecycleError, get_owned_conversation_scope
from ..chat.models import Conversation, Message
from ..execution.pagination import decode_cursor, encode_cursor
from ..execution.reads import read_operation_page
from ..resources.models import ConnectorBlocker
from ..runs.inbox.projection import read_inbox_summaries
from ..runs.models import Event, ProviderAttempt, Run
from ..runs.schemas import (
    _attempt_projection,
    _error_projection,
    _model_projection,
    _usage_projection,
)
from ..runs.sessions.models import ConversationSession
from ..runs.sessions.projections import project_session_summary
from ..runs.tasks.models import TaskRecord
from ..runs.tasks.projections import read_task_summary
from ..runs.tasks.v6_contracts import TaskDecisionBindingV2
from ..runs.tasks.v6_decisions import TaskDecisionError
from ..runs.tasks.v6_projections import (
    TaskSummaryV2,
    project_task_decision_binding_v2,
    project_task_summary_v2,
)
from ..workspace.lifecycle import format_archive_timestamp
from .schemas import (
    TASK_EVENT_SCHEMAS,
    V6_EVENT_SCHEMAS,
    EventRead,
    MessageSummary,
    RunSummary,
    SnapshotResponse,
    StreamResponse,
)


@dataclass(frozen=True)
class AuthorizedScope:
    """Conversation scope established by an ownership check."""

    user_id: uuid.UUID
    conversation_id: uuid.UUID


@dataclass(frozen=True)
class CursorDecision:
    """Resolved application cursor and whether the client must snapshot."""

    sequence: int
    snapshot_required: bool = False


def resolve_event_cursor(
    db: Session,
    scope: AuthorizedScope,
    *,
    header: str | None,
    query: int,
) -> CursorDecision:
    """Resolve legacy numeric or current UUID SSE cursors in an owned scope.

    An unknown UUID cannot safely identify a sequence, so it requests the
    authoritative snapshot. Malformed headers retain the legacy query fallback.
    """
    conversation = (
        db.query(Conversation)
        .filter(
            Conversation.id == scope.conversation_id,
            Conversation.user_id == scope.user_id,
        )
        .one_or_none()
    )
    if conversation is None:
        raise HTTPException(
            status_code=404,
            detail={
                "error": {
                    "code": "conversation_not_found",
                    "message": "Conversation not found",
                }
            },
        )

    latest_sequence = conversation.next_event_sequence
    first_retained_sequence = (
        db.query(func.min(Event.sequence))
        .filter(Event.conversation_id == scope.conversation_id)
        .scalar()
    )

    def decision(sequence: int) -> CursorDecision:
        if sequence >= latest_sequence:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": {
                        "code": "future_cursor",
                        "message": "Cursor is past the latest event",
                    }
                },
            )
        if first_retained_sequence is None:
            pruned = latest_sequence > 0 and sequence < latest_sequence - 1
        else:
            pruned = sequence < first_retained_sequence - 1
        return CursorDecision(sequence=sequence, snapshot_required=pruned)

    if header is not None:
        try:
            numeric_header = int(header)
        except (TypeError, ValueError):
            numeric_header = None
        if numeric_header is not None and numeric_header >= -1:
            return decision(numeric_header)

        try:
            event_id = uuid.UUID(header)
        except (TypeError, ValueError, AttributeError):
            pass
        else:
            event = (
                db.query(Event)
                .filter(
                    Event.id == event_id,
                    Event.conversation_id == scope.conversation_id,
                )
                .one_or_none()
            )
            if event is None:
                return CursorDecision(sequence=query, snapshot_required=True)
            return decision(event.sequence)

    return decision(query)


#: Event envelope schema versions this service can decode (spec D2): schema-1
#: payloads are legacy bytes read exactly as stored, schema-2 envelopes carry
#: the shared public contracts. A persisted row naming any other version is
#: corrupt and refuses on the read path with the maintained coded family.
_EVENT_SCHEMA_VERSIONS_SERVED = (1, 2)


def _refuse_unreadable_envelope(payload) -> None:
    """Refuse a persisted payload envelope this read cannot serve (spec D2).

    Absent or served schema words keep the maintained pass-through byte-for-
    byte, including the raw fallback for legacy non-JSON payloads (P5). An
    envelope naming any other version raises the maintained decision-refusal
    family with a private-free body: the stored payload never crosses into
    the refusal, so a hand-crafted row cannot smuggle state out.
    """
    if not isinstance(payload, dict):
        return
    version = payload.get("schema_version")
    if version is None or (
        type(version) is int and version in _EVENT_SCHEMA_VERSIONS_SERVED
    ):
        return
    raise TaskDecisionError(
        "scope_mismatch",
        "the stored event envelope is outside the schema versions this read can serve",
    )


def _event_to_read(ev: Event) -> EventRead:
    """Convert Event model to EventRead schema.

    Schema-1 payload bytes and legacy non-JSON payloads decode exactly as
    before (P5 byte-identical, raw fallback intact); schema-2 envelopes
    decode the shared contracts unchanged; an envelope from an unserved
    schema refuses before any read shape is built.
    """
    payload = {}
    try:
        payload = json.loads(ev.payload) if ev.payload else {}
    except (json.JSONDecodeError, TypeError):
        payload = {"raw": ev.payload}
    _refuse_unreadable_envelope(payload)

    return EventRead(
        id=str(ev.id),
        conversation_id=str(ev.conversation_id),
        run_id=str(ev.run_id) if ev.run_id else None,
        sequence=ev.sequence,
        type=ev.type,
        payload=payload,
        created_at=ev.created_at.isoformat() if ev.created_at else "",
    )


def _message_to_summary(msg: Message) -> MessageSummary:
    """Convert Message model to MessageSummary schema."""
    return MessageSummary(
        id=str(msg.id),
        role=msg.role,
        content=msg.content,
        run_id=str(msg.run_id) if msg.run_id else None,
        created_at=msg.created_at.isoformat() if msg.created_at else "",
    )


def _run_to_summary(
    run: Run, attempts=(), operation_page=None, blocker=None
) -> RunSummary:
    """Convert Run model to RunSummary schema: only the public projection."""
    from ..runs.schemas import analysis_projection

    analysis = analysis_projection(run)
    return RunSummary(
        analysis=analysis,
        id=str(run.id),
        status=run.status,
        attempt=run.attempt,
        started_at=run.created_at.isoformat() if run.created_at else None,
        ended_at=run.ended_at.isoformat() if run.ended_at else None,
        error_code=run.error_code,
        kind=run.kind or "chat",
        graph_version=run.graph_version or 1,
        model=_model_projection(run.model_configuration, attempts),
        usage=_usage_projection(run.usage),
        error=_error_projection(run.error_code),
        provider_attempts=[_attempt_projection(attempt) for attempt in attempts],
        operations=list(operation_page.items) if operation_page else [],
        operations_next_cursor=operation_page.next_cursor if operation_page else None,
        connector_blocker=(
            {
                "id": blocker.id,
                "request_id": blocker.request_id,
                "reason": blocker.reason,
                "configuration_digest": blocker.configuration_digest,
                "expires_at": blocker.expires_at,
                "connector_kind": blocker.connector_kind,
                "connector_visibility": blocker.connector_visibility,
                "connector_revision": blocker.connector_revision,
            }
            if blocker is not None
            else None
        ),
    )


def append_event(
    db: Session,
    conversation_id: uuid.UUID,
    run_id: uuid.UUID,
    event_type: str,
    payload: dict,
    actor_id: uuid.UUID | None = None,
) -> Event:
    """Append a durable semantic event to a conversation.

    Uses the caller's transaction and increments the conversation's
    next_event_sequence atomically via UPDATE...RETURNING. The event is
    committed with the caller's transaction.

    Args:
        db: Database session (caller's transaction).
        conversation_id: Target conversation ID.
        run_id: Associated run ID (optional).
        event_type: Semantic event type (e.g., 'run_started', 'turn_submitted').
        payload: JSON-serializable payload (omit prompts/secrets).
        actor_id: ID of the actor who triggered the event (optional).

    Returns:
        The persisted Event object.
    """
    schema = TASK_EVENT_SCHEMAS.get(event_type)
    if schema is not None:
        schema.model_validate(payload)
    # Flush pending changes first, then allocate a sequence with one atomic
    # update. Reading an ORM Conversation here can return a stale identity-map
    # value after a tool gateway session has appended events during this run.
    db.flush()
    row = db.execute(
        update(Conversation)
        .where(Conversation.id == conversation_id)
        .values(next_event_sequence=Conversation.next_event_sequence + 1)
        .returning(Conversation.next_event_sequence, Conversation.project_id)
        .execution_options(synchronize_session=False)
    ).first()
    if row is None:
        raise HTTPException(
            status_code=404,
            detail={
                "error": {
                    "code": "conversation_not_found",
                    "message": f"Conversation {conversation_id} not found",
                }
            },
        )

    next_sequence, project_id = row
    seq = next_sequence - 1
    conv = db.get(Conversation, conversation_id)
    if conv is not None:
        set_committed_value(conv, "next_event_sequence", next_sequence)

    event = Event(
        project_id=project_id,
        conversation_id=conversation_id,
        run_id=run_id,
        sequence=seq,
        type=event_type,
        payload=json.dumps(payload),
        actor_id=actor_id,
    )
    db.add(event)
    # Make the sequence increment visible to another append_event call in the
    # same transaction, even when that session has a cached Conversation row.
    db.flush()
    from ..messaging.outbox import enqueue_event

    enqueue_event(db, event)
    return event


def append_schema2_event(
    db: Session,
    conversation_id: uuid.UUID,
    run_id: uuid.UUID | None,
    event_type: str,
    envelope,
    actor_id: uuid.UUID | None = None,
) -> Event:
    """Append one server-minted schema-2 event from a typed envelope (spec D2).

    The envelope is a schema-2 class from ``.schemas`` built by a server
    caller from the shared ``project_*`` projections AT emit time, so the
    stored payload is the same contract JSON the reload reads produce. The
    envelope is checked against the mapped schema here - typed instances
    pass as built, a raw payload presenting foreign schema versions or
    values the strict contracts would not admit refuses at this door - and
    ``append_event`` then mints the row with its schema-1 write door
    unchanged. No write API accepts event payloads anywhere, so a client
    never supplies a schema_version; the maintained v6 decision/
    continuation doors in ``runs/tasks`` are the emission sites that call
    this helper once those moments write events, and until they do, the
    durable schema-2 rows are written only through here - which is also
    what the test lanes seed through.
    """
    schema = V6_EVENT_SCHEMAS.get(event_type)
    if schema is None:
        raise TaskDecisionError(
            "scope_mismatch",
            "schema-2 emission is scoped to the declared v6 event types",
        )
    if not isinstance(envelope, schema):
        envelope = schema.model_validate(envelope)
    payload = envelope.model_dump(mode="json")
    return append_event(db, conversation_id, run_id, event_type, payload, actor_id)


def _reload_summaries(db: Session, conversation_id: uuid.UUID):
    """The shared reload summaries one conversation read carries (spec D3).

    The session summary is the conversation's current session row (its
    highest epoch) through the maintained ``project_session_summary``, and
    the task summaries are the conversation's v6 task rows keyed by task
    ID - not only run ID - through the one ``project_task_summary_v2``.
    Nothing is hand-assembled here, and conversations without planning v2
    rows keep both new keys fully NULL/empty, so legacy reads stay
    byte-identical (P5).
    """
    current = (
        db.query(ConversationSession)
        .filter(ConversationSession.conversation_id == conversation_id)
        .order_by(ConversationSession.epoch.desc())
        .first()
    )
    summaries: dict[uuid.UUID, TaskSummaryV2] = {}
    bindings: dict[uuid.UUID, TaskDecisionBindingV2] = {}
    for row in (
        db.query(TaskRecord)
        .filter(
            TaskRecord.conversation_id == conversation_id,
            TaskRecord.graph_version == 6,
        )
        .all()
    ):
        summary = project_task_summary_v2(db, task_id=row.id)
        if summary is not None:
            summaries[row.id] = summary
        # 19D: the decision binding is the SAME shared scoped read over
        # the SAME authorized v6 task rows - one projection, no
        # independent authority a surface could cache or guess.
        binding = project_task_decision_binding_v2(db, task_id=row.id)
        if binding is not None:
            bindings[row.id] = binding
    return (
        project_session_summary(db, current) if current is not None else None,
        summaries,
        bindings,
    )


def read_snapshot(
    db: Session,
    user_id: uuid.UUID,
    conversation_id: str,
    *,
    artifact_limit: int = 50,
    artifact_cursor: str | None = None,
    operation_limit: int = 50,
) -> SnapshotResponse:
    """Read the current authoritative state snapshot for a conversation.

    The snapshot captures the maximum committed sequence and all events
    up to that point. This is authoritative over event replay.

    Args:
        db: Database session.
        user_id: The requesting user (for ownership check).
        conversation_id: Target conversation ID (string or UUID).

    Returns:
        SnapshotResponse with conversation state and event list.
    """
    try:
        conv_id = uuid.UUID(conversation_id)
    except ValueError:
        raise HTTPException(
            status_code=422,
            detail={
                "error": {
                    "code": "invalid_conversation_id",
                    "message": "Invalid conversation ID format",
                }
            },
        )

    bind = db.get_bind()
    if bind.dialect.name == "postgresql" and not db.in_transaction():
        # Keep the sequence, event, message, run and artifact reads on one
        # PostgreSQL snapshot. The route supplies a fresh short-lived session.
        db.connection(execution_options={"isolation_level": "REPEATABLE READ"})

    try:
        conv, project = get_owned_conversation_scope(
            db,
            owner_id=user_id,
            conversation_id=conv_id,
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

    if not 1 <= artifact_limit <= 100 or not 1 <= operation_limit <= 100:
        raise HTTPException(
            status_code=422,
            detail={
                "error": {
                    "code": "invalid_snapshot_limit",
                    "message": "Snapshot page sizes must be between 1 and 100",
                }
            },
        )

    # Read all events up to the current committed sequence
    events = (
        db.query(Event)
        .filter(
            Event.conversation_id == conv_id,
            Event.sequence < conv.next_event_sequence,
        )
        .order_by(Event.sequence.asc())
        .all()
    )

    # Read messages
    messages = (
        db.query(Message)
        .filter(Message.conversation_id == conv_id)
        .order_by(Message.created_at.asc())
        .all()
    )

    # Read runs
    runs = (
        db.query(Run)
        .filter(Run.conversation_id == conv_id)
        .order_by(Run.created_at.asc())
        .all()
    )

    # Attempts belong to the run's own story, in the order the worker made them
    recorded_attempts: dict[uuid.UUID, list[ProviderAttempt]] = {}
    if runs:
        for attempt in (
            db.query(ProviderAttempt)
            .filter(ProviderAttempt.run_id.in_([run.id for run in runs]))
            .order_by(ProviderAttempt.ordinal)
            .all()
        ):
            recorded_attempts.setdefault(attempt.run_id, []).append(attempt)

    max_sequence = conv.next_event_sequence - 1
    if max_sequence < 0:
        max_sequence = -1

    artifact_query = db.query(Artifact).filter(
        Artifact.conversation_id == conv_id,
        Artifact.status.in_(("ready", "unavailable", "deleting", "deleted")),
    )
    if artifact_cursor:
        try:
            cursor_created_at, cursor_id = decode_cursor(artifact_cursor)
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": {
                        "code": "invalid_artifact_cursor",
                        "message": "Artifact cursor is invalid",
                    }
                },
            ) from exc
        artifact_query = artifact_query.filter(
            or_(
                Artifact.created_at < cursor_created_at,
                and_(Artifact.created_at == cursor_created_at, Artifact.id < cursor_id),
            )
        )
    artifact_rows = (
        artifact_query.order_by(Artifact.created_at.desc(), Artifact.id.desc())
        .limit(artifact_limit + 1)
        .all()
    )
    artifacts_have_more = len(artifact_rows) > artifact_limit
    artifact_rows = artifact_rows[:artifact_limit]
    artifact_summaries = [
        ArtifactSummary(
            id=item.id,
            sha256=item.sha256,
            size_bytes=item.size_bytes,
            media_type=item.media_type,
            conversation_id=item.conversation_id,
            project_id=item.project_id,
            name=item.display_name,
            source=item.source,
            status=item.status,
            created_at=item.created_at,
            mutability=item.mutability,
        )
        for item in artifact_rows
    ]

    blockers_by_run = {}
    if runs:
        blockers_by_run = {
            item.run_id: item
            for item in db.query(ConnectorBlocker)
            .filter(
                ConnectorBlocker.run_id.in_([run.id for run in runs]),
                ConnectorBlocker.state == "waiting",
            )
            .all()
        }
    run_summaries = []
    for run in runs:
        operation_page = read_operation_page(db, run.id, limit=operation_limit)
        run_summaries.append(
            _run_to_summary(
                run,
                recorded_attempts.get(run.id, ()),
                operation_page,
                blockers_by_run.get(run.id),
            )
        )

    # A reload shows the same plan and progress the events already showed.
    # The schema-1 view belongs to legacy lanes; planning v6 members carry
    # their summary below in ``task_summaries``, keyed by task ID, through
    # the schema-2 projection (the plan JSON a v6 task stores is not the
    # schema-1 shape this view reads).
    # 17A-2 (α seam, closed with this note plus a pin - no new lane and no
    # third discriminator invented): the two views key DIFFERENT records.
    # This skip reads the RUN's ``graph_version`` word, while the task-based
    # ``_reload_summaries`` projection below keys the TASK's. 046 pairs every
    # v6 member run with a v6 task, so on durable lanes the words AGREE and
    # the skip drops exactly what the task view projects; the words diverge
    # only on a hand-corrupted lane whose run/task bindings disagree, and
    # each view honestly keeps following its own key there (pinned by
    # tests/test_planning_v2_public_api.py).
    task_summaries = []
    for run in runs:
        if run.graph_version == 6:
            continue
        summary = read_task_summary(db, run.id)
        if summary is not None:
            task_summaries.append(summary)

    # Planning v2 reload surfaces (spec D3): the shared session and task
    # projections, one shape for both read paths, plus 19D's decision
    # bindings over the same authorized task rows.
    session_summary, v6_task_summaries, v6_decision_bindings = _reload_summaries(db, conv_id)

    return SnapshotResponse(
        conversation_id=str(conv_id),
        project_id=str(conv.project_id),
        archived_at=format_archive_timestamp(conv.archived_at),
        project_archived_at=format_archive_timestamp(project.archived_at),
        sequence=max_sequence,
        events=[_event_to_read(ev) for ev in events],
        messages=[_message_to_summary(msg) for msg in messages],
        runs=run_summaries,
        tasks=task_summaries,
        inbox=read_inbox_summaries(db, conversation_id=conv_id),
        artifacts=artifact_summaries,
        artifacts_next_cursor=(
            encode_cursor(artifact_rows[-1].created_at, artifact_rows[-1].id)
            if artifacts_have_more and artifact_rows
            else None
        ),
        session=session_summary,
        task_summaries=v6_task_summaries,
        task_decisions=v6_decision_bindings,
    )


def stream_events(
    db: Session,
    user_id: uuid.UUID,
    conversation_id: str,
    after_sequence: int = -1,
) -> StreamResponse:
    """Stream events after a cursor (last received sequence).

    Reads committed events in order starting from the cursor.

    Args:
        db: Database session.
        user_id: The requesting user (for ownership check).
        conversation_id: Target conversation ID.
        after_sequence: Cursor — return events with sequence > this value.
                        Use -1 to get all events.

    Returns:
        StreamResponse with events after the cursor.
    """
    try:
        conv_id = uuid.UUID(conversation_id)
    except ValueError:
        raise HTTPException(
            status_code=422,
            detail={
                "error": {
                    "code": "invalid_conversation_id",
                    "message": "Invalid conversation ID format",
                }
            },
        )

    conv = (
        db.query(Conversation)
        .filter(
            Conversation.id == conv_id,
            Conversation.user_id == user_id,
        )
        .first()
    )
    if not conv:
        raise HTTPException(
            status_code=404,
            detail={
                "error": {
                    "code": "conversation_not_found",
                    "message": "Conversation not found",
                }
            },
        )

    # Validate cursor is not in the future
    if after_sequence >= conv.next_event_sequence:
        return StreamResponse(
            conversation_id=str(conv_id),
            after_sequence=after_sequence,
            events=[],
        )

    # Read events after cursor
    events = (
        db.query(Event)
        .filter(
            Event.conversation_id == conv_id,
            Event.sequence > after_sequence,
            Event.sequence < conv.next_event_sequence,
        )
        .order_by(Event.sequence.asc())
        .all()
    )

    # The same shared summaries the snapshot carries, keyed by ID so a
    # reconnecting reader binds task and session state without replaying
    # the whole stream. The decision bindings come from the authenticated
    # snapshot read (19D) - the stream stays byte-identical over the
    # legacy shape, so this read path simply does not render them.
    session_summary, v6_task_summaries, _stream_decision_bindings = _reload_summaries(db, conv_id)

    return StreamResponse(
        conversation_id=str(conv_id),
        after_sequence=after_sequence,
        events=[_event_to_read(ev) for ev in events],
        session=session_summary,
        task_summaries=v6_task_summaries,
    )
