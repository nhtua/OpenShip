"""Task 18A - bootstrap imports idle legacy conversations exactly once and
incomplete legacy calls land as history, never as open calls (spec 18-D1/18-D2,
P1/P2). Credential-free SQLite lane; retention legs (18B) extend this file.

Every leg reads the maintained status words (``ACTIVE_RUN_STATUSES``,
``TaskRecord.status``/``TaskStepAttempt.status``/``TaskDecisionRecord.state``,
the outbox pending-write shape of ``events/retention.py``
``_event_has_unpublished_outbox``) instead of inferring liveness.
"""

import hashlib
import uuid as uuid_module
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, event, or_
from sqlalchemy.orm import sessionmaker

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.artifacts.filesystem import LocalArtifactStore
from src.openship.artifacts.models import Artifact
from src.openship.artifacts.service import mark_artifact_ready, reserve_artifact
from src.openship.auth.models import User
from src.openship.chat.models import Conversation, Message
from src.openship.database.models import Base
from src.openship.events.retention import dry_run_retention, prune_events, run_retention
from src.openship.execution.models import ToolOperation
from src.openship.messaging.models import MessageTransportState
from src.openship.providers.contracts import (
    ChatMessage,
    ResponsesContinuation,
    ToolCall,
)
from src.openship.runs.inbox.models import ConversationInboxEntry
from src.openship.runs.models import Event, Outbox, Run, RunTranscriptRecord
from src.openship.runs.sessions.bootstrap import (
    BOOTSTRAP_MARKER_STAGE_KEY,
    BootstrapRefusal,
    bootstrap_session,
)
from src.openship.runs.sessions.history import read_session_delta
from src.openship.runs.sessions.models import (
    ConversationSession,
    SessionCheckpointReceipt,
    SessionEntry,
    SessionStageRecord,
)
from src.openship.runs.sessions.stages import StageResult
from src.openship.runs.tasks.models import (
    TaskDecisionRecord,
    TaskInputBinding,
    TaskPlanRecord,
    TaskRecord,
    TaskRepairCycle,
    TaskStepAttempt,
)
from src.openship.sandboxes.source_versions import SourceSeries, SourceVersion
from src.openship.workspace.maintenance import plan_workspace_purge, purge_workspace
from src.openship.workspace.models import Project
from src.openship.workspace.service import ensure_workspace
from tests.conftest import TestSessionLocal

BASE = datetime(2025, 11, 20, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _release_lane_rows_after_test():
    """Lane hygiene: 18A seeds durable rows into the lane-wide SQLite DB, so
    modules that share a selected-lane process (e.g. task-decision expiry,
    which counts globally) must not see them after this module's test ends.
    Releases exactly this file's seeded rows, children before parents.
    """
    yield
    _release_lane_rows()


def _release_lane_rows() -> None:
    with TestSessionLocal() as db:
        prefixes = ("bootstrapper_", "session_guard_", "foreign_guard_")
        user_rows = db.query(User).filter(
            or_(*[User.username.like(f"{prefix}%") for prefix in prefixes])
        ).all()
        if not user_rows:
            return
        user_ids = [row.id for row in user_rows]
        project_ids = [
            row.id
            for row in db.query(Project)
            .filter(Project.owner_user_id.in_(user_ids))
            .all()
        ]
        conversation_ids = [
            row.id
            for row in db.query(Conversation)
            .filter(
                or_(
                    Conversation.user_id.in_(user_ids),
                    Conversation.project_id.in_(project_ids),
                )
            )
            .all()
        ]
        run_ids = [
            row.id
            for row in db.query(Run)
            .filter(Run.conversation_id.in_(conversation_ids))
            .all()
        ]
        task_ids = [
            row.id
            for row in db.query(TaskRecord)
            .filter(
                or_(
                    TaskRecord.conversation_id.in_(conversation_ids),
                    TaskRecord.run_id.in_(run_ids),
                )
            )
            .all()
        ]
        session_ids = [
            row.id
            for row in db.query(ConversationSession)
            .filter(ConversationSession.conversation_id.in_(conversation_ids))
            .all()
        ]
        for model, column, ids in (
            (TaskPlanRecord, TaskPlanRecord.task_id, task_ids),
            (TaskStepAttempt, TaskStepAttempt.task_id, task_ids),
            (TaskDecisionRecord, TaskDecisionRecord.task_id, task_ids),
            (TaskDecisionRecord, TaskDecisionRecord.run_id, run_ids),
            (SessionCheckpointReceipt, SessionCheckpointReceipt.session_id, session_ids),
            (SessionEntry, SessionEntry.session_id, session_ids),
            (SessionStageRecord, SessionStageRecord.session_id, session_ids),
        ):
            if ids:
                db.query(model).filter(column.in_(ids)).delete(
                    synchronize_session=False
                )
        for model, column, ids in (
            (Message, Message.conversation_id, conversation_ids),
            (ToolOperation, ToolOperation.conversation_id, conversation_ids),
            (
                ConversationInboxEntry,
                ConversationInboxEntry.conversation_id,
                conversation_ids,
            ),
            (Outbox, Outbox.conversation_id, conversation_ids),
            (Event, Event.conversation_id, conversation_ids),
            (RunTranscriptRecord, RunTranscriptRecord.run_id, run_ids),
        ):
            if ids:
                db.query(model).filter(column.in_(ids)).delete(
                    synchronize_session=False
                )
        if session_ids:
            db.query(ConversationSession).filter(
                ConversationSession.conversation_id.in_(conversation_ids)
            ).delete(synchronize_session=False)
        if run_ids:
            db.query(Run).filter(
                Run.conversation_id.in_(conversation_ids)
            ).delete(synchronize_session=False)
        if task_ids:
            db.query(TaskRecord).filter(
                or_(
                    TaskRecord.conversation_id.in_(conversation_ids),
                    TaskRecord.run_id.in_(run_ids),
                )
            ).delete(synchronize_session=False)
        if conversation_ids:
            db.query(Conversation).filter(
                Conversation.id.in_(conversation_ids)
            ).delete(synchronize_session=False)
        if project_ids:
            db.query(Project).filter(
                Project.id.in_(project_ids)
            ).delete(synchronize_session=False)
        db.query(User).filter(
            or_(*[User.username.like(f"{prefix}%") for prefix in prefixes])
        ).delete(synchronize_session=False)
        db.commit()


def _seed_idle_legacy(db):
    """One idle legacy conversation: terminal v5 run, retained messages, an
    admitted inbox frontier of two, one COMPLETE transcript pair, and one
    already-published outbox row (processed, so NOT a pending write).
    """
    suffix = uuid_module.uuid4().hex[:12]
    user = User(
        username=f"bootstrapper_{suffix}",
        email=f"bootstrapper_{suffix}@example.test",
        password_hash="hash",
    )
    db.add(user)
    db.flush()
    project = Project(owner_user_id=user.id, name=f"bootstrap lane {suffix}")
    db.add(project)
    db.flush()
    conversation = Conversation(user_id=user.id, project_id=project.id, title="idle legacy")
    db.add(conversation)
    db.flush()
    legacy_run = Run(
        conversation_id=conversation.id,
        project_id=project.id,
        status="completed",
        kind="chat",
        graph_version=5,
        ended_at=BASE,
    )
    db.add(legacy_run)
    db.flush()

    user_first = Message(
        conversation_id=conversation.id,
        role="user",
        content="first question",
        created_at=BASE,
    )
    user_second = Message(
        conversation_id=conversation.id,
        run_id=legacy_run.id,
        role="user",
        content="follow-up",
        created_at=BASE + timedelta(seconds=1),
    )
    reply = Message(
        conversation_id=conversation.id,
        run_id=legacy_run.id,
        role="assistant",
        content="understood",
        created_at=BASE + timedelta(seconds=2),
    )
    for message in (user_first, user_second, reply):
        db.add(message)
    db.flush()
    for sequence, message in ((1, user_first), (2, user_second)):
        db.add(
            ConversationInboxEntry(
                conversation_id=conversation.id,
                message_id=message.id,
                client_request_id=str(uuid_module.uuid4()),
                request_digest="a" * 64,
                sequence=sequence,
                disposition="queued",
                status="promoted",
                run_id=legacy_run.id,
                request_json="{}",
            )
        )
    db.flush()

    planning = ChatMessage(
        role="assistant",
        content="looking it up",
        tool_calls=(ToolCall(provider_call_id="call-1", name="lookup", arguments={"query": "logs"}),),
    )
    result = ChatMessage(
        role="tool",
        content="200 results returned",
        name="lookup",
        tool_call_id="call-1",
    )
    db.add(
        RunTranscriptRecord(
            run_id=legacy_run.id,
            ordinal=0,
            model_turn_ordinal=0,
            message_json=planning.model_dump_json(),
        )
    )
    db.add(
        RunTranscriptRecord(
            run_id=legacy_run.id,
            ordinal=1,
            model_turn_ordinal=0,
            message_json=result.model_dump_json(),
        )
    )
    db.flush()

    published_event = Event(
        conversation_id=conversation.id,
        project_id=project.id,
        run_id=legacy_run.id,
        sequence=0,
        type="run.completed",
        payload="{}",
        created_at=BASE,
    )
    db.add(published_event)
    db.flush()
    db.add(
        Outbox(
            conversation_id=conversation.id,
            event_id=published_event.id,
            type="run.completed",
            payload="{}",
            destination="event",
            processed_at=BASE,
        )
    )
    db.commit()
    return user, project, conversation, legacy_run


def _imported_ledger_counts(db, session_id):
    """Every durable row the bootstrap importer may land for one session."""
    entries = db.query(SessionEntry).filter(SessionEntry.session_id == session_id).count()
    markers = (
        db.query(SessionStageRecord)
        .filter(
            SessionStageRecord.session_id == session_id,
            SessionStageRecord.stage_key == BOOTSTRAP_MARKER_STAGE_KEY,
        )
        .count()
    )
    return entries, markers


def _delta_active_run(db, user, project, conversation, legacy_run):
    """A second legacy run currently holds the maintained execution slot."""
    db.add(
        Run(
            conversation_id=conversation.id,
            project_id=project.id,
            status="running",
            kind="chat",
            graph_version=5,
        )
    )
    db.commit()


def _delta_waiting(db, user, project, conversation, legacy_run):
    """The task projection of the terminal run waits on approval (18-D2
    "waiting" word from the maintained ``TaskRecord`` vocabulary)."""
    db.add(
        TaskRecord(
            run_id=legacy_run.id,
            project_id=project.id,
            conversation_id=conversation.id,
            initiator_id=user.id,
            status="waiting",
        )
    )
    db.commit()


def _delta_uncertain(db, user, project, conversation, legacy_run):
    """A step attempt of the terminal run settled as uncertain: work that was
    neither committed nor settled (maintained attempt word)."""
    operation = ToolOperation(
        run_id=legacy_run.id,
        project_id=project.id,
        conversation_id=conversation.id,
        principal_id=user.id,
        logical_call_id="model:1:call:0",
        capability_id="python_execute",
        capability_version="1.0.0",
        manifest_digest="b" * 64,
        arguments_json="{}",
        arguments_digest="a" * 64,
        request_digest="c" * 64,
        configuration_revision="rev-1",
        execution_bundle_digest="d" * 64,
        status="interrupted",
    )
    db.add(operation)
    db.flush()
    db.add(
        TaskStepAttempt(
            task_id=_seed_task_projection(
                db, user, project, conversation, legacy_run, status="verification_pending"
            ),
            run_id=legacy_run.id,
            plan_revision=1,
            step_id="inspect",
            ordinal=1,
            status="uncertain",
            operation_id=operation.id,
        )
    )
    db.commit()


def _delta_open_decision(db, user, project, conversation, legacy_run):
    """A durable decision request is still OPEN on the terminal run."""
    task_id = _seed_task_projection(
        db, user, project, conversation, legacy_run, status="blocked"
    )
    db.add(
        TaskDecisionRecord(
            task_id=task_id,
            run_id=legacy_run.id,
            request_id=uuid_module.uuid4(),
            kind="plan_confirmation",
            plan_revision=1,
            expected_digest="e" * 64,
            state="open",
            request_json="{}",
            expires_at=BASE + timedelta(minutes=5),
        )
    )
    db.commit()


def _delta_pending_outbox(db, user, project, conversation, legacy_run):
    """An outbox row of the conversation is not yet published - the
    pending-write shape modelled on ``_event_has_unpublished_outbox``."""
    db.add(
        Outbox(
            conversation_id=conversation.id,
            type="run.dispatch",
            payload="{}",
            destination="command",
            processed_at=None,
        )
    )
    db.commit()


def _seed_task_projection(db, user, project, conversation, legacy_run, status="waiting"):
    task = TaskRecord(
        run_id=legacy_run.id,
        project_id=project.id,
        conversation_id=conversation.id,
        initiator_id=user.id,
        status=status,
    )
    db.add(task)
    db.flush()
    return task.id


_delta_active_run.refusal = "legacy_run_active"
_delta_waiting.refusal = "task_waiting"
_delta_uncertain.refusal = "dispatch_uncertain"
_delta_open_decision.refusal = "decision_open"
_delta_pending_outbox.refusal = "pending_write"


@pytest.mark.parametrize(
    "seed_delta",
    (
        _delta_active_run,
        _delta_waiting,
        _delta_uncertain,
        _delta_open_decision,
        _delta_pending_outbox,
    ),
    ids=(
        "active-run",
        "waiting",
        "uncertain",
        "open-decision",
        "pending-outbox",
    ),
)
def test_disqualifiers_refuse_without_partial_import(seed_delta):
    """Each disqualifier gets its own leg: an active run, a waiting state, an
    uncertain state, an open decision, an unpublished outbox/pending write -
    each keys on the maintained word, returns its own coded refusal, and the
    import writes ZERO partial-import rows."""
    with TestSessionLocal() as db:
        user, project, conversation, legacy_run = _seed_idle_legacy(db)
        seed_delta(db, user, project, conversation, legacy_run)
        before = (
            db.query(ConversationSession).count(),
            db.query(SessionEntry).count(),
            db.query(SessionStageRecord).count(),
        )
        with pytest.raises(BootstrapRefusal) as refusal:
            bootstrap_session(db, conversation_id=conversation.id, principal_id=user.id)
        assert refusal.value.code == seed_delta.refusal
        after = (
            db.query(ConversationSession).count(),
            db.query(SessionEntry).count(),
            db.query(SessionStageRecord).count(),
        )
        assert after == before


def test_import_once_only_at_idle_legacy_boundary():
    with TestSessionLocal() as db:
        user, _, conversation, legacy_run = _seed_idle_legacy(db)

        session = bootstrap_session(db, conversation_id=conversation.id, principal_id=user.id)
        db.commit()
        assert session.epoch == 1
        assert session.graph_version == 6
        assert session.state_version == 1
        assert session.status == "idle"
        assert session.input_frontier == 2

        entries, markers = _imported_ledger_counts(db, session.id)
        assert markers == 1
        assert entries == 5

        marker = (
            db.query(SessionStageRecord)
            .filter(
                SessionStageRecord.session_id == session.id,
                SessionStageRecord.stage_key == BOOTSTRAP_MARKER_STAGE_KEY,
            )
            .one()
        )
        audit = StageResult.model_validate_json(marker.result_reference)
        manifest = audit.payload["manifest"]
        assert audit.references["import_digest"] == marker.digest
        assert manifest["frontier"] == 2

        rows = db.query(SessionEntry).filter(SessionEntry.session_id == session.id).all()
        assert sorted(row.sequence for row in rows) == list(range(5))
        by_sequence = {row.sequence: row for row in rows}
        assert [by_sequence[index].provenance for index in range(5)] == [
            "message",
            "message",
            "message",
            "transcript",
            "transcript",
        ]
        assert manifest["imported_stable_ids"] == [by_sequence[index].stable_id for index in range(5)]
        assert manifest["held_private"] == 0

        delta = read_session_delta(db, session_id=session.id, after_sequence=-1, through_sequence=4)
        # D8 keeps a paired assistant tool-call record, so the retained
        # transcript pair now reads as the assistant call and its result.
        assert [entry.sequence for entry in delta] == [0, 1, 2, 3, 4]
        assert [(entry.provenance.kind, entry.message.role) for entry in delta] == [
            ("message", "user"),
            ("message", "user"),
            ("message", "assistant"),
            ("transcript", "assistant"),
            ("transcript", "tool"),
        ]

        before = _imported_ledger_counts(db, session.id)
        second = bootstrap_session(db, conversation_id=conversation.id, principal_id=user.id)
        db.commit()
        assert second.id == session.id
        assert _imported_ledger_counts(db, session.id) == before

        assert (
            db.query(Run).filter(Run.id == legacy_run.id).one().status == "completed"
        )
        assert (
            db.query(RunTranscriptRecord)
            .filter(RunTranscriptRecord.run_id == legacy_run.id)
            .count()
            == 2
        )


def test_incomplete_legacy_calls_become_history_not_open_calls():
    with TestSessionLocal() as db:
        user, _, conversation, legacy_run = _seed_idle_legacy(db)

        half_call = ChatMessage(
            role="assistant",
            content="starting one more lookup",
            tool_calls=(ToolCall(provider_call_id="call-half", name="lookup", arguments={}),),
        )
        opaque = ChatMessage(
            role="assistant",
            content="provider-held turn",
            tool_calls=(ToolCall(provider_call_id="call-held", name="lookup", arguments={}),),
            continuation=ResponsesContinuation(
                version=1,
                protocol="openai.responses",
                profile_revision="rev-1",
                model="fixture-model",
                destination="https://fixture.provider.test/v1",
                items=(
                    {
                        "type": "function_call",
                        "id": "item-held",
                        "call_id": "call-held",
                        "name": "lookup",
                        "arguments": "{}",
                        "status": "completed",
                    },
                ),
            ),
        )
        half_row = RunTranscriptRecord(
            run_id=legacy_run.id,
            ordinal=2,
            model_turn_ordinal=1,
            message_json=half_call.model_dump_json(),
        )
        opaque_row = RunTranscriptRecord(
            run_id=legacy_run.id,
            ordinal=3,
            model_turn_ordinal=1,
            message_json=opaque.model_dump_json(),
        )
        unreadable_row = RunTranscriptRecord(
            run_id=legacy_run.id,
            ordinal=4,
            model_turn_ordinal=2,
            message_json="{not-json",
        )
        for row in (half_row, opaque_row, unreadable_row):
            db.add(row)
        db.commit()

        session = bootstrap_session(db, conversation_id=conversation.id, principal_id=user.id)
        db.commit()

        rows = db.query(SessionEntry).filter(SessionEntry.session_id == session.id).all()
        assert len(rows) == 6
        assert sorted(row.sequence for row in rows) == list(range(6))
        half_entries = [row for row in rows if row.reference_id == str(half_row.id)]
        assert len(half_entries) == 1
        assert half_entries[0].provenance == "historical"
        assert half_entries[0].reference_type == "transcript"
        assert (
            db.query(SessionEntry)
            .filter(
                SessionEntry.session_id == session.id,
                SessionEntry.reference_type == "operation",
            )
            .count()
            == 0
        )

        delta = read_session_delta(db, session_id=session.id, after_sequence=-1, through_sequence=5)
        historical = [entry for entry in delta if entry.provenance.kind == "historical"]
        assert len(historical) == 1
        assert historical[0].message.role == "assistant"
        assert historical[0].message.tool_calls[0].provider_call_id == "call-half"
        assert not any(entry.message.continuation is not None for entry in delta)

        assert (
            db.query(SessionEntry)
            .filter(
                SessionEntry.session_id == session.id,
                SessionEntry.reference_id == str(opaque_row.id),
            )
            .count()
            == 0
        )
        assert (
            db.query(SessionEntry)
            .filter(
                SessionEntry.session_id == session.id,
                SessionEntry.reference_id == str(unreadable_row.id),
            )
            .count()
            == 0
        )
        opaque_bytes = (
            db.query(RunTranscriptRecord)
            .filter(RunTranscriptRecord.id == opaque_row.id)
            .one()
            .message_json
        )
        assert opaque_bytes == opaque.model_dump_json()

        marker = (
            db.query(SessionStageRecord)
            .filter(
                SessionStageRecord.session_id == session.id,
                SessionStageRecord.stage_key == BOOTSTRAP_MARKER_STAGE_KEY,
            )
            .one()
        )
        audit = StageResult.model_validate_json(marker.result_reference)
        assert audit.payload["manifest"]["held_private"] == 2

        assert (
            db.query(RunTranscriptRecord)
            .filter(RunTranscriptRecord.run_id == legacy_run.id)
            .count()
            == 5
        )
        assert db.query(Message).filter(Message.conversation_id == conversation.id).count() == 3


# ---------------------------------------------------------------------------
# Task 18B - retention protection + archive-suspends / delete-removes (18-D3,
# P3/P4). A live v6 session is seeded once per leg and every routine sweep -
# ``dry_run_retention`` metrics, ``run_retention`` and the workspace
# maintenance purge - runs over it; each protected class gets its own leg
# asserting the class STILL EXISTS after the sweeps, plus the positive
# control that legacy terminal-run cleanup is still allowed.


@contextmanager
def _isolated_session(*, foreign_keys_on: bool = False):
    """Fresh sqlite schema per leg so the global retention sweeps stay honest.

    ``foreign_keys_on`` opts a leg into SQLite's real foreign-key checking
    (the repo's established ``PRAGMA foreign_keys=ON`` pattern, emitted on
    every connection before ``create_all``). The delete-coherence legs turn it
    on so the declared FK semantics - the CASCADE session-lineage trio and the
    RESTRICT task-input authority - are enforced, not silently skipped; the
    retention-sweep legs keep the default because FK enforcement moves which
    door a CASCADE FK delete happens in, and those legs pin what is left over.
    """
    engine = create_engine("sqlite://")
    if foreign_keys_on:
        event.listen(
            engine,
            "connect",
            lambda connection, _record: connection.execute("PRAGMA foreign_keys=ON"),
        )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    try:
        with factory() as db:
            db.add(
                MessageTransportState(
                    id=1,
                    installation_id=uuid_module.uuid4(),
                    transport_epoch=uuid_module.uuid4(),
                    active=False,
                )
            )
            db.commit()
        with factory() as db:
            yield db
    finally:
        engine.dispose()


def _seed_live_v6_session(db, tmp_path):
    """A live v6 session with everything routine cleanup must never touch.

    The origin run is TERMINAL and older than the retention cutoff, so the
    untouched predicates would treat its events as prunable - the shape that
    makes the protection legs RED before the policy exists. The session also
    carries its required task (plan/attempt/cycle), source/diagnostic lineage
    with a workspace-bound diagnostic artifact, checkpoint receipts, session
    entries, a pending outbox write (``processed_at IS NULL``) and one old
    fully-published legacy run whose cleanup must stay allowed.
    """
    suffix = uuid_module.uuid4().hex[:12]
    user = User(
        username=f"session_guard_{suffix}",
        email=f"session_guard_{suffix}@example.test",
        password_hash="hash",
    )
    db.add(user)
    db.flush()
    project = Project(owner_user_id=user.id, name=f"retention guard {suffix}")
    db.add(project)
    db.flush()
    conversation = Conversation(
        user_id=user.id, project_id=project.id, title="live v6 session"
    )
    db.add(conversation)
    db.flush()

    session = ConversationSession(
        conversation_id=conversation.id,
        project_id=project.id,
        epoch=1,
        graph_version=6,
        state_version=1,
        status="idle",
        accepted_head_id=uuid_module.uuid4(),
        accepted_checkpoint_id="ckpt-head",
        accepted_checkpoint_digest="a" * 64,
        input_frontier=1,
    )
    db.add(session)
    db.flush()

    legacy_run = Run(
        conversation_id=conversation.id,
        project_id=project.id,
        status="completed",
        kind="chat",
        graph_version=5,
        ended_at=BASE,
    )
    db.add(legacy_run)
    db.flush()
    legacy_event = Event(
        conversation_id=conversation.id,
        project_id=project.id,
        run_id=legacy_run.id,
        sequence=0,
        type="run.completed",
        payload="{}",
        created_at=BASE,
    )
    db.add(legacy_event)
    db.flush()
    legacy_dispatch = Outbox(
        conversation_id=conversation.id,
        run_id=legacy_run.id,
        type="run.dispatch",
        payload="{}",
        destination="command",
        processed_at=BASE,
    )
    legacy_notice = Outbox(
        conversation_id=conversation.id,
        event_id=legacy_event.id,
        type="run.completed",
        payload="{}",
        destination="event",
        processed_at=BASE,
    )
    db.add(legacy_dispatch)
    db.add(legacy_notice)
    db.flush()

    origin_run = Run(
        conversation_id=conversation.id,
        project_id=project.id,
        session_id=session.id,
        graph_thread_id=str(session.id),
        status="completed",
        kind="chat",
        graph_version=6,
        ended_at=BASE,
    )
    db.add(origin_run)
    db.flush()
    shielded_event = Event(
        conversation_id=conversation.id,
        project_id=project.id,
        run_id=origin_run.id,
        sequence=1,
        type="run.turn",
        payload="{}",
        created_at=BASE,
    )
    session_event = Event(
        conversation_id=conversation.id,
        project_id=project.id,
        run_id=origin_run.id,
        sequence=2,
        type="task.plan_validated",
        payload="{}",
        created_at=BASE,
    )
    db.add(shielded_event)
    db.add(session_event)
    db.flush()
    pending_write = Outbox(
        conversation_id=conversation.id,
        run_id=origin_run.id,
        event_id=shielded_event.id,
        type="run.turn",
        payload="{}",
        destination="event",
        processed_at=None,
    )
    db.add(pending_write)
    db.flush()

    task = TaskRecord(
        run_id=origin_run.id,
        project_id=project.id,
        conversation_id=conversation.id,
        initiator_id=user.id,
        graph_version=6,
        status="completed",
    )
    db.add(task)
    db.flush()
    plan = TaskPlanRecord(
        task_id=task.id,
        run_id=origin_run.id,
        revision=1,
        digest="c" * 64,
        status="validated",
        plan_json="{}",
    )
    db.add(plan)
    db.flush()
    operation = ToolOperation(
        run_id=origin_run.id,
        project_id=project.id,
        conversation_id=conversation.id,
        principal_id=user.id,
        logical_call_id="model:1:call:0",
        capability_id="python_execute",
        capability_version="1.0.0",
        manifest_digest="b" * 64,
        arguments_json="{}",
        arguments_digest="a" * 64,
        request_digest="c" * 64,
        configuration_revision="rev-1",
        execution_bundle_digest="d" * 64,
        status="interrupted",
    )
    db.add(operation)
    db.flush()
    cycle = TaskRepairCycle(
        task_id=task.id, ordinal=1, total_attempts=2, status="completed"
    )
    db.add(cycle)
    db.flush()
    series = SourceSeries(
        series_id=uuid_module.uuid4(), task_id=task.id, step_id="inspect"
    )
    db.add(series)
    db.flush()
    source = SourceVersion(
        series_id=series.series_id,
        task_id=task.id,
        step_id="inspect",
        version=1,
        source_sha256="d" * 64,
        capture_state="capturing",
        originating_operation_id=operation.id,
        reason_digest="e" * 64,
    )
    db.add(source)
    db.flush()

    store = LocalArtifactStore(tmp_path / f"guard-{suffix}", uuid_module.uuid4())
    store.initialize()
    workspace = ensure_workspace(db, user.id, conversation.id, store)
    diagnostic = _saved_workspace_artifact(
        db, store, project, conversation, b"diagnostic bytes", "diagnostic.txt"
    )
    ordinary = _saved_workspace_artifact(
        db, store, project, conversation, b"ordinary bytes", "ordinary.txt"
    )
    attempt = TaskStepAttempt(
        task_id=task.id,
        run_id=origin_run.id,
        plan_revision=1,
        step_id="inspect",
        ordinal=1,
        graph_version=6,
        cycle_id=cycle.id,
        cycle_ordinal=1,
        status="succeeded",
        operation_id=operation.id,
        source_version_id=source.id,
        diagnostic_artifact_id=diagnostic.id,
        result_digest="f" * 64,
    )
    db.add(attempt)
    binding = TaskInputBinding(
        task_id=task.id,
        plan_revision=1,
        plan_id=plan.id,
        plan_digest=plan.digest,
        session_id=session.id,
        session_epoch=1,
        step_id="inspect",
        artifact_id=diagnostic.id,
        artifact_sha256=diagnostic.sha256,
        artifact_size_bytes=diagnostic.size_bytes,
        artifact_media_type="text/plain",
        purpose="source-input",
    )
    db.add(binding)
    db.flush()

    receipt_head = SessionCheckpointReceipt(
        session_id=session.id,
        checkpoint_id="ckpt-head",
        write_digest="1" * 64,
        checkpoint_digest="2" * 64,
    )
    receipt_next = SessionCheckpointReceipt(
        session_id=session.id,
        parent_checkpoint_id="ckpt-head",
        checkpoint_id="ckpt-next",
        write_digest="3" * 64,
        checkpoint_digest="4" * 64,
    )
    db.add(receipt_head)
    db.add(receipt_next)
    db.flush()
    entry_message = SessionEntry(
        session_id=session.id,
        stable_id="import:message:0",
        sequence=0,
        provenance="message",
        reference_type="message",
        reference_id=str(uuid_module.uuid4()),
    )
    entry_transcript = SessionEntry(
        session_id=session.id,
        stable_id="import:transcript:0",
        sequence=1,
        provenance="transcript",
        reference_type="transcript",
        reference_id=str(session_event.id),
    )
    db.add(entry_message)
    db.add(entry_transcript)
    db.flush()
    conversation.next_event_sequence = 3
    db.commit()
    return {
        "user": user,
        "project": project,
        "conversation": conversation,
        "session": session,
        "origin_run": origin_run,
        "legacy_run": legacy_run,
        "legacy_event": legacy_event,
        "session_event": session_event,
        "shielded_event": shielded_event,
        "pending_write": pending_write,
        "legacy_dispatch": legacy_dispatch,
        "legacy_notice": legacy_notice,
        "task": task,
        "plan": plan,
        "attempt": attempt,
        "cycle": cycle,
        "operation": operation,
        "series": series,
        "source": source,
        "store": store,
        "workspace": workspace,
        "diagnostic": diagnostic,
        "ordinary": ordinary,
        "receipts": (receipt_head, receipt_next),
        "entries": (entry_message, entry_transcript),
        "ids": {
            "user": user.id,
            "project": project.id,
            "conversation": conversation.id,
            "session": session.id,
            "origin_run": origin_run.id,
            "legacy_run": legacy_run.id,
            "legacy_event": legacy_event.id,
            "session_event": session_event.id,
            "shielded_event": shielded_event.id,
            "pending_write": pending_write.id,
            "legacy_dispatch": legacy_dispatch.id,
            "legacy_notice": legacy_notice.id,
            "task": task.id,
            "plan": plan.id,
            "attempt": attempt.id,
            "cycle": cycle.id,
            "operation": operation.id,
            "series": series.series_id,
            "source": source.id,
            "workspace": workspace.id,
            "diagnostic": diagnostic.id,
            "ordinary": ordinary.id,
            "diagnostic_key": diagnostic.relative_storage_key,
            "ordinary_key": ordinary.relative_storage_key,
        },
    }


def _saved_workspace_artifact(db, store, project, conversation, body: bytes, name):
    digest = hashlib.sha256(body).hexdigest()
    artifact = reserve_artifact(
        db,
        conversation.id,
        project.id,
        len(body),
        "upload",
        str(uuid_module.uuid4()),
        expected_sha256=digest,
        display_name=name,
        media_type="text/plain",
    )
    ref = ArtifactRef(
        id=artifact.id,
        sha256=digest,
        size_bytes=len(body),
        media_type="text/plain",
    )
    staged = store.stage(
        artifact.id,
        [body],
        ref,
        project_id=project.id,
        conversation_id=conversation.id,
    )
    store.publish_file(staged, artifact.relative_storage_key)
    mark_artifact_ready(db, artifact.id, ref)
    db.flush()
    return artifact


def _run_routine_sweeps(db, seeded):
    """Every routine cleanup door over one seeded live session."""
    dry = dry_run_retention(
        db, event_retention_days=30, checkpoint_retention_days=30, dry_run=True
    )
    ran = run_retention(
        db, event_retention_days=30, checkpoint_retention_days=30, dry_run=False
    )
    plan = plan_workspace_purge(db, seeded["ids"]["workspace"])
    report = purge_workspace(db, seeded["store"], plan)
    return {"dry": dry, "ran": ran, "plan": plan, "report": report}


def test_retention_sweep_preserves_required_task_rows_with_plan_attempt_cycle(tmp_path):
    """Protected class: required v6 task rows and their plans/attempts/cycles."""
    with _isolated_session() as db:
        seeded = _seed_live_v6_session(db, tmp_path)
        _run_routine_sweeps(db, seeded)
        assert (
            db.query(TaskRecord)
            .filter(TaskRecord.run_id == seeded["ids"]["origin_run"])
            .count()
            == 1
        )
        assert (
            db.query(TaskPlanRecord)
            .filter_by(task_id=seeded["ids"]["task"], revision=1)
            .count()
            == 1
        )
        assert (
            db.query(TaskStepAttempt)
            .filter(TaskStepAttempt.task_id == seeded["ids"]["task"])
            .count()
            == 1
        )
        assert (
            db.query(TaskRepairCycle)
            .filter(TaskRepairCycle.task_id == seeded["ids"]["task"])
            .count()
            == 1
        )
        assert db.get(ToolOperation, seeded["ids"]["operation"]) is not None


def test_retention_sweep_preserves_session_origin_run_and_its_events(tmp_path):
    """Protected class: origin runs of v6 tasks and the session events they wrote.

    The origin run is terminal and older than the cutoff, so without the
    session-durable filter its second event is prunable - that is what makes
    this leg RED before the policy exists.
    """
    with _isolated_session() as db:
        seeded = _seed_live_v6_session(db, tmp_path)
        _run_routine_sweeps(db, seeded)
        assert db.get(Run, seeded["ids"]["origin_run"]) is not None
        assert db.get(Event, seeded["ids"]["session_event"]) is not None
        assert db.get(Event, seeded["ids"]["shielded_event"]) is not None


def test_retention_sweep_preserves_session_transcripts_and_refs(tmp_path):
    """Protected class: session transcripts/refs (the session's entry index)."""
    with _isolated_session() as db:
        seeded = _seed_live_v6_session(db, tmp_path)
        _run_routine_sweeps(db, seeded)
        assert (
            db.query(SessionEntry)
            .filter(SessionEntry.session_id == seeded["ids"]["session"])
            .count()
            == 2
        )
        assert db.get(SessionEntry, seeded["entries"][1].id) is not None


def test_retention_sweep_preserves_session_checkpoint_receipts(tmp_path):
    """Protected class: ``session_checkpoint_receipts`` rows for the session."""
    with _isolated_session() as db:
        seeded = _seed_live_v6_session(db, tmp_path)
        _run_routine_sweeps(db, seeded)
        assert (
            db.query(SessionCheckpointReceipt)
            .filter(SessionCheckpointReceipt.session_id == seeded["ids"]["session"])
            .count()
            == 2
        )
        for receipt in seeded["receipts"]:
            assert db.get(SessionCheckpointReceipt, receipt.id) is not None


def test_retention_sweep_preserves_pending_outbox_write(tmp_path):
    """Protected class: pending writes (unpublished outbox, ``processed_at``
    NULL) - the shape modelled by ``_event_has_unpublished_outbox``."""
    with _isolated_session() as db:
        seeded = _seed_live_v6_session(db, tmp_path)
        _run_routine_sweeps(db, seeded)
        assert db.get(Outbox, seeded["ids"]["pending_write"]) is not None
        for row in (
            db.query(Outbox)
            .filter(Outbox.processed_at.is_(None), Outbox.event_id.is_not(None))
            .all()
        ):
            assert db.get(Event, row.event_id) is not None


def test_retention_metrics_only_count_legacy_terminal_data(tmp_path):
    """The dry-run/run metrics exclude the protected set but still count the
    legacy terminal run - the protected filter may not swallow it."""
    with _isolated_session() as db:
        seeded = _seed_live_v6_session(db, tmp_path)
        sweeps = _run_routine_sweeps(db, seeded)
        assert sweeps["dry"]["eligible_events"] == 1
        assert sweeps["dry"]["eligible_runs"] == 1
        assert sweeps["ran"]["pruned_events"] == 1
        assert db.get(Event, seeded["ids"]["legacy_event"]) is None
        assert db.get(Outbox, seeded["ids"]["legacy_dispatch"]) is None
        assert db.get(Outbox, seeded["ids"]["legacy_notice"]) is None
        assert db.get(Run, seeded["ids"]["legacy_run"]) is not None


def test_retention_checkpoint_sweep_skips_session_owned_v6_origin(tmp_path):
    """Checkpoint eligibility agrees with the event filter: a terminal, old v6
    task-origin run whose session link is gone - the shape an explicitly removed
    session leaves behind, and the one the task row keeps proving - is NOT a
    checkpoint candidate, so its session-owned thread can never be swept while
    its events stay protected. A legacy terminal run still counts.

    Credential-free note: the checkpointer itself is PostgreSQL-only
    (``get_checkpointer()`` needs PostgresSaver), so this lane pins the
    eligibility metric; the deletion site in ``run_retention`` applies the same
    predicate (same hunk) and PostgreSQL thread enforcement belongs to the
    PG-marked 18C/18D lanes.
    """
    with _isolated_session() as db:
        seeded = _seed_live_v6_session(db, tmp_path)
        orphan_run = Run(
            conversation_id=seeded["ids"]["conversation"],
            project_id=seeded["ids"]["project"],
            graph_thread_id=f"thread-{uuid_module.uuid4()}",
            status="completed",
            kind="chat",
            graph_version=6,
            ended_at=BASE,
        )
        db.add(orphan_run)
        db.flush()
        orphan_task = TaskRecord(
            run_id=orphan_run.id,
            project_id=seeded["ids"]["project"],
            conversation_id=seeded["ids"]["conversation"],
            initiator_id=seeded["ids"]["user"],
            graph_version=6,
            status="completed",
        )
        db.add(orphan_task)
        db.commit()

        sweeps = _run_routine_sweeps(db, seeded)
        assert sweeps["dry"]["eligible_checkpoints"] == 1
        assert sweeps["ran"]["pruned_checkpoints"] == 0
        assert db.get(Run, orphan_run.id) is not None
        assert (
            db.query(TaskRecord)
            .filter(
                TaskRecord.run_id == orphan_run.id,
                TaskRecord.graph_version == 6,
            )
            .count()
            == 1
        )


def test_legacy_terminal_run_cleanup_still_allowed(tmp_path):
    """Positive control: the whole legacy terminal chain still gets swept."""
    with _isolated_session() as db:
        seeded = _seed_live_v6_session(db, tmp_path)
        sweeps = _run_routine_sweeps(db, seeded)
        assert sweeps["ran"]["pruned_run_dispatch_outbox"] == 1
        assert sweeps["ran"]["pruned_event_outbox"] == 1
        assert (
            db.query(Outbox)
            .filter(
                Outbox.conversation_id == seeded["ids"]["conversation"],
                Outbox.processed_at.is_not(None),
            )
            .count()
            == 0
        )
        report = sweeps["report"]
        assert report.deleted == 1
        assert db.get(Artifact, seeded["ids"]["ordinary"]).status == "deleted"
        assert not (
            seeded["store"].root / seeded["ids"]["ordinary_key"]
        ).exists()


def test_workspace_purge_skips_session_lineage_artifacts(tmp_path):
    """The maintenance sweep never touches session-lineage artifacts: the
    diagnostic snapshot bound to the task attempt and the session-authority
    input binding stay ready with their bytes, while an ordinary artifact in
    the same workspace is purged (positive control).
    """
    with _isolated_session() as db:
        seeded = _seed_live_v6_session(db, tmp_path)
        sweeps = _run_routine_sweeps(db, seeded)
        plan_ids = {item.artifact_id for item in sweeps["plan"].items}
        assert str(seeded["ids"]["diagnostic"]) not in plan_ids
        assert str(seeded["ids"]["ordinary"]) in plan_ids
        diagnostic = db.get(Artifact, seeded["ids"]["diagnostic"])
        assert diagnostic.status == "ready"
        assert (
            seeded["store"].root / seeded["ids"]["diagnostic_key"]
        ).read_bytes() == b"diagnostic bytes"


def test_workspace_sweep_preserves_sources_and_diagnostics_rows(tmp_path):
    """Protected class: the source/diagnostics lineage rows (Task 10/11
    surfaces) survive the retention and maintenance sweeps."""
    with _isolated_session() as db:
        seeded = _seed_live_v6_session(db, tmp_path)
        _run_routine_sweeps(db, seeded)
        assert db.get(SourceSeries, seeded["ids"]["series"]) is not None
        assert db.get(SourceVersion, seeded["ids"]["source"]) is not None
        assert (
            db.query(TaskStepAttempt)
            .filter(
                TaskStepAttempt.task_id == seeded["ids"]["task"],
                TaskStepAttempt.diagnostic_artifact_id.is_not(None),
            )
            .count()
            == 1
        )


def test_prune_events_protects_session_events_and_pending_writes(tmp_path):
    """``prune_events`` is a maintained deletion path too: keep-count pruning
    must not remove session events or orphan a pending write, while the
    legacy run's event below the keep window is still pruned.
    """
    with _isolated_session() as db:
        seeded = _seed_live_v6_session(db, tmp_path)
        pruned = prune_events(db, seeded["ids"]["conversation"], keep_count=1)
        assert pruned == 1
        assert db.get(Event, seeded["ids"]["session_event"]) is not None
        assert db.get(Event, seeded["ids"]["shielded_event"]) is not None
        assert db.get(Event, seeded["ids"]["legacy_event"]) is None
        pending = (
            db.query(Outbox)
            .filter(
                Outbox.conversation_id == seeded["ids"]["conversation"],
                Outbox.processed_at.is_(None),
            )
            .all()
        )
        assert len(pending) == 1


def test_archive_suspends_session_without_touching_durable_bytes(tmp_path):
    """18-D3/P4: archiving SUSPENDS - the session's status word flips to the
    maintained ``archived`` word and nothing else moves: the head trio, the
    receipts, the entries and the artifact bytes stay byte-identical.
    """
    from src.openship.chat.lifecycle import archive_conversation

    with _isolated_session() as db:
        seeded = _seed_live_v6_session(db, tmp_path)
        before = (
            seeded["session"].accepted_head_id,
            seeded["session"].accepted_checkpoint_id,
            seeded["session"].accepted_checkpoint_digest,
            seeded["session"].state_version,
            seeded["session"].input_frontier,
            seeded["session"].epoch,
        )
        archive_conversation(
            db, owner_id=seeded["ids"]["user"], conversation_id=seeded["ids"]["conversation"]
        )
        db.commit()
        session = db.get(ConversationSession, seeded["ids"]["session"])
        assert session.status == "archived"
        assert (
            session.accepted_head_id,
            session.accepted_checkpoint_id,
            session.accepted_checkpoint_digest,
            session.state_version,
            session.input_frontier,
            session.epoch,
        ) == before
        assert (
            db.query(SessionCheckpointReceipt)
            .filter(SessionCheckpointReceipt.session_id == session.id)
            .count()
            == 2
        )
        assert (
            db.query(SessionEntry)
            .filter(SessionEntry.session_id == session.id)
            .count()
            == 2
        )
        assert db.get(Artifact, seeded["ids"]["diagnostic"]).status == "ready"
        assert db.get(Artifact, seeded["ids"]["ordinary"]).status == "ready"
        assert (
            seeded["store"].root / seeded["ids"]["diagnostic_key"]
        ).read_bytes() == b"diagnostic bytes"
        assert (
            seeded["store"].root / seeded["ordinary"].relative_storage_key
        ).read_bytes() == b"ordinary bytes"


def test_restore_resumes_suspended_session_status_word(tmp_path):
    """The suspend word resumes back to ``idle`` - identity untouched, and a
    session that was ALREADY suspended (seeded directly) proves the resume
    door rather than the archive door.
    """
    from src.openship.chat.lifecycle import restore_conversation

    with _isolated_session() as db:
        seeded = _seed_live_v6_session(db, tmp_path)
        seeded["session"].status = "archived"
        seeded["conversation"].archived_at = BASE
        db.commit()
        restore_conversation(
            db, owner_id=seeded["ids"]["user"], conversation_id=seeded["ids"]["conversation"]
        )
        db.commit()
        session = db.get(ConversationSession, seeded["ids"]["session"])
        assert session.status == "idle"
        assert session.accepted_head_id == seeded["session"].accepted_head_id
        assert session.accepted_checkpoint_id == "ckpt-head"
        assert session.state_version == 1
        assert (
            db.query(SessionCheckpointReceipt)
            .filter(SessionCheckpointReceipt.session_id == session.id)
            .count()
            == 2
        )


def test_restore_audit_keeps_a_consistent_session_runnable(tmp_path):
    """Task 19F credential-free audit composition: the audit reads the restored
    session and only SUSPENDS inconsistent ones.

    The audit door never fabricates or rebuilds: a consistent session keeps
    its exact identity (same head trio, epoch, versions) and stays runnable;
    the thread row behind the claimed head is read through the checkpointer
    supplied by the caller - a test-side stand-in here, since the real-PG
    qualification module carries the real-saver leg.
    """
    from src.openship.runs.sessions.restore import (
        RESTORE_SUSPENSION_STAGE_KEY,
        RestoreExecutionRefusal,
        audit_restored_sessions,
        ensure_execution_allowed,
    )

    class _ThreadReader:
        """Test-side checkpointer stand-in: the thread exists or it does not."""

        def __init__(self, missing: bool) -> None:
            self.missing = missing

        def get_tuple(self, config):
            return None if self.missing else {"checkpoint": {}}

    with _isolated_session() as db:
        seeded = _seed_live_v6_session(db, tmp_path)
        store = seeded["store"]
        seeded["session"].accepted_head_id = (
            db.query(SessionCheckpointReceipt)
            .filter(
                SessionCheckpointReceipt.session_id == seeded["ids"]["session"],
                SessionCheckpointReceipt.checkpoint_id == "ckpt-head",
            )
            .one()
            .id
        )
        seeded["session"].input_frontier = 0
        db.commit()

        reports = audit_restored_sessions(
            db, artifact_store=store, checkpointer=_ThreadReader(missing=False)
        )
        assert len(reports) == 1, len(reports)
        report = reports[0]
        assert report.consistent, report.report_classes
        assert report.session_id == seeded["ids"]["session"]
        ensure_execution_allowed(report)
        session = db.get(ConversationSession, seeded["ids"]["session"])
        assert session.status == "idle"
        assert session.accepted_head_id == seeded["session"].accepted_head_id
        assert session.accepted_checkpoint_id == "ckpt-head"
        assert session.state_version == 1
        assert (
            db.query(SessionStageRecord)
            .filter(SessionStageRecord.session_id == session.id)
            .count()
            == 0
        ), "a consistent audit writes no suspension"

    with _isolated_session() as db:
        seeded = _seed_live_v6_session(db, tmp_path)
        store = seeded["store"]
        reports = audit_restored_sessions(
            db, artifact_store=store, checkpointer=_ThreadReader(missing=True)
        )
        report = reports[0]
        assert not report.consistent
        assert "missing_checkpoint_refs" in report.report_classes
        assert report.missing_checkpoint_refs == ("ckpt-head",)
        session = db.get(ConversationSession, seeded["ids"]["session"])
        assert session.status == "blocked", session.status
        audits = (
            db.query(SessionStageRecord)
            .filter(SessionStageRecord.session_id == session.id)
            .all()
        )
        assert len(audits) == 1, len(audits)
        assert audits[0].stage_key == RESTORE_SUSPENSION_STAGE_KEY
        with pytest.raises(RestoreExecutionRefusal) as refusal:
            ensure_execution_allowed(report)
        assert refusal.value.code == "missing_checkpoint_refs"


def test_restore_audit_never_reports_success_for_an_unavailable_checkpointer(tmp_path):
    """Task 19F honesty pin: an unavailable checkpointer is never "success".

    The audit door calls the caller's checkpointer; when that saver cannot
    read the thread, the failure TRAVELS - no SessionConsistencyReport
    exists, nothing is suspended, and no consistent session is claimed. The
    session keeps its exact identity and no audit row is written.
    """
    from src.openship.runs.sessions.restore import audit_restored_sessions

    class _OfflineSaver:
        def get_tuple(self, config):
            raise ConnectionError("the restore volume's checkpointer is offline")

    with _isolated_session() as db:
        seeded = _seed_live_v6_session(db, tmp_path)
        seeded["session"].input_frontier = 0
        db.commit()
        status_before = db.get(ConversationSession, seeded["ids"]["session"]).status

        with pytest.raises(ConnectionError):
            audit_restored_sessions(
                db, artifact_store=seeded["store"], checkpointer=_OfflineSaver()
            )
        session = db.get(ConversationSession, seeded["ids"]["session"])
        assert session.status == status_before, session.status
        assert (
            db.query(SessionStageRecord)
            .filter_by(session_id=seeded["ids"]["session"])
            .count()
            == 0
        ), "an unavailable checkpointer writes no audit and no block"


def test_restore_audit_partial_failure_keeps_discovered_blocks_committed(tmp_path):
    """Task 19F partial failure: blocks already found stay committed.

    The audit door walks the durable sessions (ordered by id) and commits a
    suspension per inconsistent session BEFORE returning. Here BOTH restored
    sessions lost their thread rows and the checkpointer goes OFFLINE after
    the first call: whichever session was audited FIRST was suspended and
    committed; the SECOND call's failure travels. Exactly one block stays
    durable - the discovered work is never lost with the exception.
    """
    from src.openship.runs.sessions.restore import (
        RESTORE_SUSPENSION_STAGE_KEY,
        audit_restored_sessions,
    )

    class _FirstLostThenOffline:
        calls = 0

        def get_tuple(self, config):
            self.calls += 1
            if self.calls == 1:
                return
            raise ConnectionError("offline after the first session")

    with _isolated_session() as db:
        seeded = _seed_live_v6_session(db, tmp_path)
        # A second restored session in the SAME conversation (next epoch):
        # both claim a head thread that the restore lost.
        db.add(
            ConversationSession(
                conversation_id=seeded["ids"]["conversation"],
                project_id=seeded["ids"]["project"],
                epoch=2,
                graph_version=6,
                state_version=1,
                status="idle",
                owner_run_id=seeded["ids"]["origin_run"],
                accepted_checkpoint_id="audit-lost-head-2",
            )
        )
        db.commit()
        statuses_before = [
            session.status
            for session in db.query(ConversationSession)
            .filter(ConversationSession.conversation_id == seeded["ids"]["conversation"])
            .all()
        ]

        with pytest.raises(ConnectionError):
            audit_restored_sessions(
                db,
                artifact_store=seeded["store"],
                checkpointer=_FirstLostThenOffline(),
            )
        # INDEPENDENT durability read: roll the failed audit session back (so
        # any flushed-but-uncommitted INSERT would NOT survive), then re-open
        # a FRESH session on the engine - the discovered block must still be
        # durable there, exactly as committed block-by-block during the audit.
        db.rollback()
        fresh = sessionmaker(bind=db.bind)()
        try:
            sessions = fresh.query(ConversationSession).filter(
                ConversationSession.conversation_id == seeded["ids"]["conversation"]
            ).all()
            blocked = [s for s in sessions if s.status == "blocked"]
            untouched = [s for s in sessions if s.status != "blocked"]
            assert len(blocked) == 1, [s.status for s in sessions]
            assert len(untouched) == 1, [s.status for s in sessions]
            assert statuses_before.count("blocked") == 0, statuses_before
            assert untouched[0].status in statuses_before, untouched[0].status
            audits = fresh.query(SessionStageRecord).filter_by(
                session_id=blocked[0].id
            ).all()
            assert len(audits) == 1, len(audits)
            assert audits[0].stage_key == RESTORE_SUSPENSION_STAGE_KEY
            assert (
                fresh.query(SessionStageRecord)
                .filter_by(session_id=untouched[0].id)
                .count()
                == 0
            )
        finally:
            fresh.close()


def test_explicit_delete_removes_session_coherently(tmp_path):
    """P4: explicit DELETE acts through policy and removes the session's
    durable rows coherently - no orphan receipts, entries or stage records
    survive, while the conversation scope and its legacy data stay. FK checks
    are enforced in this leg (see ``_isolated_session(foreign_keys_on=True)``).
    """
    from src.openship.chat.lifecycle import delete_conversation

    with _isolated_session(foreign_keys_on=True) as db:
        seeded = _seed_live_v6_session(db, tmp_path)
        db.add(
            SessionStageRecord(
                session_id=seeded["ids"]["session"],
                stage_key="bootstrap:legacy-import",
                digest="9" * 64,
            )
        )
        db.commit()
        delete_conversation(
            db, owner_id=seeded["ids"]["user"], conversation_id=seeded["ids"]["conversation"]
        )
        db.commit()
        assert (
            db.query(ConversationSession)
            .filter(ConversationSession.conversation_id == seeded["ids"]["conversation"])
            .count()
            == 0
        )
        assert (
            db.query(SessionCheckpointReceipt)
            .filter_by(session_id=seeded["ids"]["session"])
            .count()
            == 0
        )
        assert (
            db.query(SessionEntry).filter_by(session_id=seeded["ids"]["session"]).count()
            == 0
        )
        assert (
            db.query(SessionStageRecord)
            .filter_by(session_id=seeded["ids"]["session"])
            .count()
            == 0
        )
        assert db.get(Conversation, seeded["ids"]["conversation"]) is not None
        assert db.get(Run, seeded["ids"]["legacy_run"]) is not None
        assert db.get(Project, seeded["ids"]["project"]) is not None


def test_explicit_delete_releases_session_input_authority_rows(tmp_path):
    """The RESTRICT referrer class is released before the session rows.

    ``TaskInputBinding.session_id`` is declared ``ondelete="RESTRICT"``, so a
    bulk session delete beside a live input binding is refused by the FK -
    enforced here on SQLite with ``PRAGMA foreign_keys=ON`` (the probe without
    the ordering raises ``FOREIGN KEY constraint failed``; the same declaration
    is what PostgreSQL refuses). The policy door removes the authority rows
    first, so the lane deletes coherently and no binding keeps pointing at a
    removed session, while the task rows and the artifact bytes stay.
    """
    from src.openship.chat.lifecycle import delete_conversation

    with _isolated_session(foreign_keys_on=True) as db:
        seeded = _seed_live_v6_session(db, tmp_path)
        delete_conversation(
            db, owner_id=seeded["ids"]["user"], conversation_id=seeded["ids"]["conversation"]
        )
        db.commit()
        assert (
            db.query(TaskInputBinding)
            .filter(TaskInputBinding.session_id == seeded["ids"]["session"])
            .count()
            == 0
        )
        assert db.query(TaskInputBinding).count() == 0
        assert (
            db.query(TaskRecord)
            .filter(TaskRecord.run_id == seeded["ids"]["origin_run"])
            .count()
            == 1
        )
        assert db.get(Artifact, seeded["ids"]["diagnostic"]).status == "ready"
        assert (
            db.query(SessionCheckpointReceipt)
            .filter_by(session_id=seeded["ids"]["session"])
            .count()
            == 0
        )


def test_conversation_delete_route_acts_through_policy(tmp_path):
    """The HTTP DELETE door acts through policy: the owner's conversation
    loses its session lineage; a foreign owner gets the coded 404 and the
    rows stay untouched (positive control). The FK-enforced lane is used here
    too, so the HTTP door is held to the same foreign-key contract.
    """
    import asyncio

    from fastapi import HTTPException

    from src.openship.chat.routes import delete_conversation_route

    with _isolated_session(foreign_keys_on=True) as db:
        seeded = _seed_live_v6_session(db, tmp_path)
        db.add(
            SessionStageRecord(
                session_id=seeded["ids"]["session"],
                stage_key="bootstrap:legacy-import",
                digest="9" * 64,
            )
        )
        db.commit()

        foreign_user = User(
            username=f"foreign_guard_{uuid_module.uuid4().hex[:8]}",
            email=f"foreign_guard_{uuid_module.uuid4().hex[:8]}@example.test",
            password_hash="hash",
        )
        db.add(foreign_user)
        db.commit()
        with pytest.raises(HTTPException) as foreign:
            asyncio.run(
                delete_conversation_route(
                    seeded["ids"]["conversation"], db, foreign_user
                )
            )
        assert foreign.value.status_code == 404
        assert foreign.value.detail["error"]["code"] == "conversation_not_found"
        assert (
            db.query(ConversationSession)
            .filter_by(conversation_id=seeded["ids"]["conversation"])
            .count()
            == 1
        )

        asyncio.run(
            delete_conversation_route(seeded["ids"]["conversation"], db, seeded["user"])
        )
        assert (
            db.query(ConversationSession)
            .filter_by(conversation_id=seeded["ids"]["conversation"])
            .count()
            == 0
        )
        assert (
            db.query(SessionStageRecord)
            .filter_by(session_id=seeded["ids"]["session"])
            .count()
            == 0
        )
