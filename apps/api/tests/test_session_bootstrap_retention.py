"""Task 18A - bootstrap imports idle legacy conversations exactly once and
incomplete legacy calls land as history, never as open calls (spec 18-D1/18-D2,
P1/P2). Credential-free SQLite lane; retention legs (18B) extend this file.

Every leg reads the maintained status words (``ACTIVE_RUN_STATUSES``,
``TaskRecord.status``/``TaskStepAttempt.status``/``TaskDecisionRecord.state``,
the outbox pending-write shape of ``events/retention.py``
``_event_has_unpublished_outbox``) instead of inferring liveness.
"""

import uuid as uuid_module
from datetime import UTC, datetime, timedelta

import pytest

from src.openship.artifacts.models import Artifact  # noqa: F401 - FK table registration
from src.openship.auth.models import User
from src.openship.chat.models import Conversation, Message
from src.openship.execution.models import ToolOperation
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
    SessionEntry,
    SessionStageRecord,
)
from src.openship.runs.sessions.stages import StageResult
from src.openship.runs.tasks.models import (
    TaskDecisionRecord,
    TaskRecord,
    TaskStepAttempt,
)
from src.openship.workspace.models import Project
from tests.conftest import TestSessionLocal

BASE = datetime(2025, 11, 20, 12, 0, tzinfo=UTC)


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
        assert [entry.sequence for entry in delta] == [0, 1, 2, 4]
        assert [(entry.provenance.kind, entry.message.role) for entry in delta] == [
            ("message", "user"),
            ("message", "user"),
            ("message", "assistant"),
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
