"""V6 session admission shares one fenced writer and preserves inbox boundaries."""

import hashlib
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from src.openship.chat.models import Message
from src.openship.execution.models import ToolOperation
from src.openship.runs.models import Run
from src.openship.runs.queue import Claim
from src.openship.runs.sessions.models import ConversationSession
from tests.conftest import TestSessionLocal
from tests.test_task_state import _identity


def _v6_identity(db):
    user, project, conversation, run, claim = _identity(db)
    run.graph_version = 6
    session = ConversationSession(
        conversation_id=conversation.id,
        project_id=project.id,
        epoch=1,
        graph_version=6,
        # A native v6 session carries state version 2; the claim door refuses
        # any other pairing, so this helper states the native shape.
        state_version=2,
        status="active",
        owner_run_id=None,
        owner_fence=None,
    )
    db.add(session)
    db.flush()
    run.session_id = session.id
    db.commit()
    return user, project, conversation, run, claim, session


def test_two_chat_modes_share_one_owner():
    from src.openship.runs.sessions.admission import (
        SessionAdmissionError,
        acquire_session_owner,
    )

    with TestSessionLocal() as db:
        user, project, conversation, run, claim, session = _v6_identity(db)
        owner = acquire_session_owner(db, claim=claim)
        db.commit()
        assert owner.session_id == session.id
        assert owner.run_id == run.id
        assert session.owner_run_id == run.id

        # A distinct live run cannot take this session's slot, even when its
        # own fence and lease are valid.
        from src.openship.chat.models import Conversation
        from src.openship.runs.models import Run as RunModel
        from src.openship.runs.models import RunJob

        other_conversation = Conversation(
            user_id=user.id,
            project_id=project.id,
            title="other",
        )
        db.add(other_conversation)
        db.flush()
        run.conversation_id = other_conversation.id
        second_run = RunModel(
            conversation_id=conversation.id,
            project_id=run.project_id,
            session_id=session.id,
            status="running",
            kind="chat",
            graph_version=6,
            fence=1,
        )
        db.add(second_run)
        db.flush()
        second_job = RunJob(
            run_id=second_run.id,
            fence=1,
            owner_id="second-mode",
            lease_until=datetime.now(UTC) + timedelta(minutes=5),
        )
        db.add(second_job)
        db.commit()
        live_claim = Claim(
            run_id=second_run.id,
            fence=1,
            lease_until=second_job.lease_until,
            worker_id="second-mode",
        )
        with pytest.raises(SessionAdmissionError, match="already has a live"):
            acquire_session_owner(db, claim=live_claim)
        db.rollback()

        stale_claim = Claim(
            run_id=run.id,
            fence=claim.fence + 1,
            lease_until=datetime.now(UTC) + timedelta(minutes=5),
            worker_id="second-mode",
        )
        with pytest.raises(SessionAdmissionError):
            acquire_session_owner(db, claim=stale_claim)
        db.rollback()


def test_worker_parks_v6_interrupt_and_releases_session_claim():
    from src.openship.chat.models import Message
    from src.openship.runs.models import RunJob
    from src.openship.runs.sessions.admission import acquire_session_owner
    from src.openship.runs.worker import Worker

    with TestSessionLocal() as db:
        _, _, conversation, run, claim, session = _v6_identity(db)
        acquire_session_owner(db, claim=claim)
        db.commit()

        worker = Worker.__new__(Worker)
        worker.Session = TestSessionLocal
        worker._park_v6_interrupt(db, claim=claim, run=run, session=session)

        job = db.query(RunJob).filter_by(run_id=run.id).one()
        assert run.status == "waiting_input"
        assert session.owner_run_id is None
        assert session.owner_fence is None
        assert session.status == "waiting"
        assert job.owner_id is None
        assert job.lease_until is None
        assert db.query(Message).filter_by(
            conversation_id=conversation.id,
            run_id=run.id,
            role="assistant",
        ).count() == 0


def test_worker_refuses_to_park_v6_interrupt_after_lease_expiry():
    from src.openship.providers.errors import ProviderError
    from src.openship.runs.models import RunJob
    from src.openship.runs.sessions.admission import acquire_session_owner
    from src.openship.runs.worker import Worker

    with TestSessionLocal() as db:
        _, _, _, run, claim, session = _v6_identity(db)
        acquire_session_owner(db, claim=claim)
        job = db.query(RunJob).filter_by(run_id=run.id).one()
        job.lease_until = datetime.now(UTC) - timedelta(seconds=1)
        db.commit()

        worker = Worker.__new__(Worker)
        with pytest.raises(ProviderError) as refused:
            worker._park_v6_interrupt(db, claim=claim, run=run, session=session)

        assert refused.value.code == "lease_lost"
        assert run.status == "running"
        assert session.owner_run_id == run.id
        assert job.owner_id == claim.worker_id


def test_begin_execution_window_accepts_v6_and_rejects_stale_fence():
    from src.openship.runs.queue import begin_execution_window

    with TestSessionLocal() as db:
        _, _, _, run, claim, _ = _v6_identity(db)

        window = begin_execution_window(
            db,
            claim,
            deadline_seconds=120,
            graph_thread_id="stable-session-thread",
        )

        assert window is not None
        assert run.execution_started_at is not None
        assert run.execution_deadline_at is not None
        assert run.graph_thread_id == "stable-session-thread"
        db.refresh(run)
        stale = Claim(
            run_id=claim.run_id,
            fence=claim.fence + 1,
            lease_until=claim.lease_until,
            worker_id=claim.worker_id,
        )
        assert begin_execution_window(
            db,
            stale,
            deadline_seconds=120,
            graph_thread_id="stale-thread",
        ) is None
        db.refresh(run)
        assert run.graph_thread_id == "stable-session-thread"


@pytest.mark.parametrize(
    ("configured_timeout", "expected_seconds"),
    [(0.5, 1.0), (7200.0, 3600.0)],
)
def test_worker_v6_execution_window_clamps_profile_timeout(
    configured_timeout, expected_seconds
):
    from src.openship.runs.queue import _as_utc
    from src.openship.runs.worker import Worker

    with TestSessionLocal() as db:
        _, _, _, run, claim, _ = _v6_identity(db)
        worker = Worker.__new__(Worker)

        window = worker._begin_v6_execution_window(
            db,
            claim,
            run_timeout_seconds=configured_timeout,
            graph_thread_id="clamped-v6-thread",
        )

        assert window is not None
        started_at, deadline_at = window
        assert (deadline_at - started_at).total_seconds() == expected_seconds
        assert _as_utc(run.execution_started_at) == started_at
        assert _as_utc(run.execution_deadline_at) == deadline_at
        assert run.graph_thread_id == "clamped-v6-thread"


@pytest.mark.parametrize("terminal_status", ["completed", "failed"])
@pytest.mark.parametrize("already_archived", [False, True])
def test_release_owner_after_terminal_status_and_cleared_lease_rejects_stale_token(
    terminal_status, already_archived
):
    from src.openship.runs.models import RunJob
    from src.openship.runs.sessions.admission import (
        SessionAdmissionError,
        acquire_session_owner,
        release_session_owner,
    )

    with TestSessionLocal() as db:
        _, project, conversation, run, claim, session = _v6_identity(db)
        owner = acquire_session_owner(db, claim=claim)
        db.commit()
        run.status = terminal_status
        job = db.query(RunJob).filter_by(run_id=run.id).one()
        job.lease_until = None
        if already_archived:
            session.status = "archived"
            conversation.archived_at = datetime.now(UTC)
            project.archived_at = datetime.now(UTC)
        db.commit()

        disposition = "archived" if already_archived else "idle"
        release_session_owner(db, owner=owner, disposition=disposition)
        db.commit()
        assert session.owner_run_id is None
        assert session.owner_fence is None
        assert session.status == disposition

        with pytest.raises(SessionAdmissionError, match="stale"):
            release_session_owner(db, owner=owner, disposition="idle")
        db.rollback()


def test_session_entry_sequence_is_independent_of_inbox_frontier():
    from src.openship.runs.models import Run, RunJob
    from src.openship.runs.sessions.admission import (
        acquire_session_owner,
        admit_session_input,
        import_manual_outcome,
        release_session_owner,
    )
    from src.openship.runs.sessions.models import SessionEntry

    with TestSessionLocal() as db:
        user, _, conversation, prior_run, _, session = _v6_identity(db)
        prior_run.status = "completed"
        db.commit()

        first_message = Message(
            conversation_id=conversation.id, role="user", content="first"
        )
        db.add(first_message)
        db.flush()
        first_run = admit_session_input(
            db,
            user_id=user.id,
            conversation_id=conversation.id,
            message_id=first_message.id,
            through_sequence=1,
        )
        db.commit()
        assert first_run.session_id == session.id
        from src.openship.capabilities.contracts import decode_execution_config
        from src.openship.config import settings
        from src.openship.providers.contracts import RunModelConfig

        admitted = decode_execution_config(first_run.execution_configuration)
        assert admitted.loop_limits.deadline_seconds == min(
            settings.workflow_run_timeout_seconds,
            int(
            RunModelConfig.model_validate_json(
                first_run.model_configuration
            ).limits.run_timeout_seconds
            ),
        )
        from src.openship.runs.tasks.clock import effective_loop_limits

        effective = effective_loop_limits(admitted)
        assert effective.max_tool_calls == admitted.episode_limits.max_tool_calls
        assert effective.max_model_turns == admitted.episode_limits.max_model_turns
        assert (
            effective.max_generation_attempts
            == min(
                admitted.episode_limits.max_generation_attempts,
                admitted.loop_limits.max_generation_attempts,
                settings.planning_v2_total_attempts_per_cycle,
            )
        )
        assert (
            effective.max_output_tokens_per_request
            == admitted.loop_limits.max_output_tokens_per_request
        )

        first_run.status = "running"
        first_run.fence = 1
        job = db.query(RunJob).filter_by(run_id=first_run.id).one()
        job.fence = 1
        job.owner_id = "sequence-worker"
        job.lease_until = datetime.now(UTC) + timedelta(minutes=5)
        claim = Claim(
            run_id=first_run.id,
            fence=1,
            lease_until=job.lease_until,
            worker_id="sequence-worker",
        )
        db.flush()
        owner = acquire_session_owner(db, claim=claim)
        manual_run = Run(
            conversation_id=conversation.id,
            project_id=conversation.project_id,
            status="completed",
            kind="tool",
            graph_version=3,
        )
        db.add(manual_run)
        db.flush()
        db.add(
            ToolOperation(
                run_id=manual_run.id,
                project_id=conversation.project_id,
                conversation_id=conversation.id,
                principal_id=user.id,
                logical_call_id="manual:0:call:0",
                capability_id="workspace_read",
                capability_version="1.0.0",
                manifest_digest="b" * 64,
                arguments_json="{}",
                arguments_digest="a" * 64,
                request_digest="c" * 64,
                configuration_revision="1",
                execution_bundle_digest="d" * 64,
                status="succeeded",
                result_json='{"result": "ok"}',
                result_digest=hashlib.sha256(b'{"result": "ok"}').hexdigest(),
            )
        )
        db.flush()
        imported = import_manual_outcome(
            db, session_id=session.id, claim=claim, outcome_id=manual_run.id
        )
        assert imported.sequence == 1

        first_run.status = "completed"
        job.lease_until = None
        release_session_owner(db, owner=owner, disposition="idle")
        db.commit()

        next_message = Message(
            conversation_id=conversation.id, role="user", content="next"
        )
        db.add(next_message)
        db.flush()
        active_runs = (
            db.query(Run)
            .filter(
                Run.session_id == session.id,
                Run.status.in_(("created", "queued", "running", "waiting_connector",
                                "waiting_plan", "waiting_input", "waiting_config")),
            )
            .all()
        )
        assert active_runs == [], [(row.id, row.status) for row in active_runs]
        next_run = admit_session_input(
            db,
            user_id=user.id,
            conversation_id=conversation.id,
            message_id=next_message.id,
            through_sequence=2,
        )
        db.commit()
        entries = (
            db.query(SessionEntry)
            .filter_by(session_id=session.id)
            .order_by(SessionEntry.sequence)
            .all()
        )
        assert [entry.sequence for entry in entries] == [0, 1, 2]
        assert session.input_frontier == 2
        assert next_run.session_id == session.id


@pytest.mark.parametrize(
    ("strict_field", "strict_value"),
    [
        (None, None),
        ("max_tool_calls", 1),
        ("max_model_turns", 2),
        ("max_generation_attempts", 1),
        ("max_output_tokens_per_request", 512),
        ("max_total_output_tokens", 1024),
        ("deadline_seconds", 60),
        ("profile_limits", {"max_attempts": 1, "max_output_tokens": 512}),
        ("task_limits", {"max_tool_calls": 2, "max_model_turns": 4}),
    ],
)
def test_tool_enabled_inbox_admits_effective_task_limits(
    monkeypatch, strict_field, strict_value
):
    import json

    from src.openship.capabilities.contracts import decode_execution_config
    from src.openship.config import Settings, settings
    from src.openship.providers.registry import load_profiles
    from src.openship.runs import service
    from src.openship.runs.inbox.models import ConversationInboxEntry
    from src.openship.runs.models import Run
    from src.openship.runs.sessions.admission import admit_session_input
    from src.openship.runs.tasks.clock import effective_loop_limits
    from tests.conftest import profile_spec

    profile = profile_spec("admission_tool")
    profile["capabilities"]["tool_calls"] = True
    if strict_field == "profile_limits":
        profile["limits"] = strict_value
    selected_model = load_profiles(
        Settings(
            _env_file=None,
            model_profiles_json=json.dumps([profile]),
            model_default_profile_id="admission_tool",
        )
    ).pin_selection(None)
    monkeypatch.setattr(
        service, "_resolve_task_selection", lambda *_args: selected_model
    )
    if strict_field not in (None, "profile_limits"):
        original_resolve = service._chat_tool_authority

        def resolve_with_stricter_ceilings(*args, **kwargs):
            # The native door resolves the task ceilings and the resolved
            # snapshot caps where it resolves the authority; a stricter door
            # answer is what this case pins, and admission lowers them again
            # by the provider snapshot - never widens them.
            (
                capabilities,
                connectors,
                bindings,
                preferred,
                revision,
                declared,
                resolved_loop,
            ) = original_resolve(*args, **kwargs)
            if strict_field == "task_limits":
                declared = declared.model_copy(update=strict_value)
            else:
                resolved_loop = resolved_loop.model_copy(
                    update={strict_field: strict_value}
                )
            return (
                capabilities,
                connectors,
                bindings,
                preferred,
                revision,
                declared,
                resolved_loop,
            )

        monkeypatch.setattr(
            service, "_chat_tool_authority", resolve_with_stricter_ceilings
        )

    with TestSessionLocal() as db:
        user, _, conversation, prior_run, _, session = _v6_identity(db)
        prior_run.status = "completed"
        message = Message(
            conversation_id=conversation.id, role="user", content="Use a task."
        )
        db.add(message)
        db.flush()
        db.add(ConversationInboxEntry(
            conversation_id=conversation.id,
            message_id=message.id,
            client_request_id=f"task-{uuid.uuid4()}",
            request_digest="a" * 64,
            sequence=1,
            disposition="queued",
            status="queued",
            request_json=json.dumps({
                "enable_tools": True,
                "agent_mode": "auto",
                "artifact_ids": [],
                "connector_selections": {},
            }),
        ))
        db.commit()

        run = admit_session_input(
            db, user_id=user.id, conversation_id=conversation.id,
            message_id=message.id, through_sequence=1,
        )
        db.commit()

        reloaded = db.get(Run, run.id)
        execution = decode_execution_config(reloaded.execution_configuration)
        effective = effective_loop_limits(execution)
        assert execution.session_id == session.id
        expected = {
            "max_tool_calls": 16,
            "max_model_turns": 20,
            "max_generation_attempts": 3,
            "max_output_tokens_per_request": 4000,
            "max_total_output_tokens": 48000,
            "deadline_seconds": min(
                settings.workflow_run_timeout_seconds,
                int(selected_model.limits.run_timeout_seconds),
            ),
        }
        if strict_field == "profile_limits":
            expected["max_generation_attempts"] = 1
            expected["max_output_tokens_per_request"] = 512
        if strict_field == "task_limits":
            expected["max_tool_calls"] = 2
            expected["max_model_turns"] = 4
        assert execution.episode_limits.max_tool_calls == expected["max_tool_calls"]
        assert execution.episode_limits.max_model_turns == expected["max_model_turns"]
        assert execution.episode_limits.max_generation_attempts == expected[
            "max_generation_attempts"
        ]
        assert execution.episode_limits.max_output_tokens == 48_000
        if strict_field not in (None, "profile_limits", "task_limits"):
            expected[strict_field] = min(expected[strict_field], strict_value)
        for field, value in expected.items():
            assert getattr(execution.loop_limits, field) == value
            if field != "deadline_seconds":
                assert getattr(effective, field) == value


def test_tool_enabled_admission_refuses_valid_zero_task_tool_call_ceiling(
    monkeypatch,
):
    import json

    from src.openship.config import Settings
    from src.openship.providers.registry import load_profiles
    from src.openship.runs import service
    from src.openship.runs.inbox.models import ConversationInboxEntry
    from src.openship.runs.sessions.admission import (
        SessionAdmissionError,
        admit_session_input,
    )
    from tests.conftest import profile_spec

    profile = profile_spec("zero_tool_admission")
    profile["capabilities"]["tool_calls"] = True
    selected = load_profiles(
        Settings(
            _env_file=None,
            model_profiles_json=json.dumps([profile]),
            model_default_profile_id="zero_tool_admission",
        )
    ).pin_selection(None)
    monkeypatch.setattr(service, "_resolve_task_selection", lambda *_args: selected)
    original = service._chat_tool_authority

    def resolve_zero_tool_ceiling(*args, **kwargs):
        (
            capabilities,
            connectors,
            bindings,
            preferred,
            revision,
            declared,
            resolved_loop,
        ) = original(*args, **kwargs)
        declared = declared.model_copy(update={"max_tool_calls": 0})
        return (
            capabilities,
            connectors,
            bindings,
            preferred,
            revision,
            declared,
            resolved_loop,
        )

    monkeypatch.setattr(service, "_chat_tool_authority", resolve_zero_tool_ceiling)

    with TestSessionLocal() as db:
        user, _, conversation, prior_run, _, _ = _v6_identity(db)
        prior_run.status = "completed"
        message = Message(
            conversation_id=conversation.id, role="user", content="Use a task."
        )
        db.add(message)
        db.flush()
        db.add(
            ConversationInboxEntry(
                conversation_id=conversation.id,
                message_id=message.id,
                client_request_id=f"zero-{uuid.uuid4()}",
                request_digest="c" * 64,
                sequence=1,
                disposition="queued",
                status="queued",
                request_json=json.dumps(
                    {
                        "enable_tools": True,
                        "agent_mode": "auto",
                        "artifact_ids": [],
                        "connector_selections": {},
                    }
                ),
            )
        )
        db.commit()
        with pytest.raises(SessionAdmissionError, match="zero tool calls"):
            admit_session_input(
                db,
                user_id=user.id,
                conversation_id=conversation.id,
                message_id=message.id,
                through_sequence=1,
            )


def test_promotion_records_session_admission_refusal(monkeypatch):
    import json

    from src.openship.config import settings
    from src.openship.runs.inbox.admission import submit_message
    from src.openship.runs.inbox.contracts import MessageAdmissionRequest
    from src.openship.runs.inbox.models import ConversationInboxEntry
    from src.openship.runs.inbox.promotion import promote_next_message
    from src.openship.runs.models import Event
    from src.openship.runs.sessions.admission import SessionAdmissionError

    with TestSessionLocal() as db:
        user, _, conversation, run, _ = _identity(db)
        monkeypatch.setattr(settings, "planning_v2_enabled", True)
        response = submit_message(
            db,
            user_id=user.id,
            conversation_id=conversation.id,
            request=MessageAdmissionRequest(
                content="waiting", client_request_id=str(uuid.uuid4())
            ),
        )
        run.status = "completed"
        db.commit()

        def refused(*args, **kwargs):
            raise SessionAdmissionError("busy")

        monkeypatch.setattr(
            "src.openship.runs.sessions.admission.admit_session_input", refused
        )
        assert promote_next_message(db, conversation_id=conversation.id) is None
        entry = db.query(ConversationInboxEntry).filter_by(
            message_id=response.message_id
        ).one()
        assert (entry.status, entry.failure_code) == (
            "failed",
            "session_admission_failed",
        )
        event = (
            db.query(Event)
            .filter_by(conversation_id=conversation.id, type="message.status_changed")
            .order_by(Event.sequence.desc())
            .first()
        )
        payload = json.loads(event.payload)
        assert payload["status"] == "failed"
        assert payload["reason"] == "session_admission_failed"


def test_bootstrap_fails_if_a_non_archived_session_appears(monkeypatch):
    from src.openship.runs.sessions import admission
    from src.openship.runs.sessions.admission import (
        SessionAdmissionError,
        admit_session_input,
    )
    from src.openship.runs.sessions.models import ConversationSession

    with TestSessionLocal() as db:
        user, project, conversation, run, _ = _identity(db)
        run.status = "completed"
        message = Message(
            conversation_id=conversation.id, role="user", content="first"
        )
        db.add(message)
        db.commit()

        def session_appears(_db, *, conversation_id):
            appeared = ConversationSession(
                conversation_id=conversation_id,
                project_id=project.id,
                epoch=1,
                graph_version=6,
                state_version=1,
                status="active",
            )
            _db.add(appeared)
            _db.flush()

        monkeypatch.setattr(admission, "_session_for_update", session_appears)
        with pytest.raises(SessionAdmissionError, match="session appeared"):
            admit_session_input(
                db,
                user_id=user.id,
                conversation_id=conversation.id,
                message_id=message.id,
                through_sequence=1,
            )
        db.rollback()


def test_bootstrap_rejects_an_orphan_active_v6_run():
    from src.openship.runs.sessions.admission import (
        SessionAdmissionError,
        admit_session_input,
    )

    with TestSessionLocal() as db:
        user, _, conversation, run, _ = _identity(db)
        run.graph_version = 6
        run.status = "queued"
        message = Message(
            conversation_id=conversation.id, role="user", content="first"
        )
        db.add(message)
        db.commit()
        with pytest.raises(SessionAdmissionError, match="no eligible session"):
            admit_session_input(
                db,
                user_id=user.id,
                conversation_id=conversation.id,
                message_id=message.id,
                through_sequence=1,
            )
        db.rollback()


@pytest.mark.parametrize("graph_version", [5, 6])
@pytest.mark.parametrize("archived_scope", ["conversation", "project"])
def test_archived_scope_cannot_be_claimed(archived_scope, graph_version):
    from src.openship.messaging.models import MessageTransportState
    from src.openship.messaging.outbox import enqueue_run
    from src.openship.runs.models import RunJob
    from src.openship.runs.queue import claim_run

    with TestSessionLocal() as db:
        _user, project, conversation, run, _ = _identity(db)
        if graph_version == 6:
            session = ConversationSession(
                conversation_id=conversation.id,
                project_id=project.id,
                epoch=1,
                graph_version=6,
                state_version=1,
                status="active",
            )
            db.add(session)
            db.flush()
            run.session_id = session.id
        run.graph_version = graph_version
        job = db.query(RunJob).filter_by(run_id=run.id).one()
        run.status, run.fence = "queued", 0
        job.fence, job.owner_id, job.lease_until = 0, None, None
        state = db.get(MessageTransportState, 1)
        state.active = state.execution_open = True
        if archived_scope == "conversation":
            conversation.archived_at = datetime.now(UTC)
        else:
            project.archived_at = datetime.now(UTC)
        db.flush()
        enqueue_run(db, run.id, job.dispatch_generation, epoch=state.transport_epoch)
        db.commit()

        decision = claim_run(
            db,
            run_id=run.id,
            generation=job.dispatch_generation,
            epoch=state.transport_epoch,
            worker_id="archive-worker",
            lease_seconds=30,
        )
        assert decision.kind == "disposed"
        db.rollback()


def test_deferred_v6_claim_restores_run_and_job_fences(monkeypatch):
    from src.openship.messaging.models import MessageTransportState
    from src.openship.messaging.outbox import enqueue_run
    from src.openship.runs.models import Run, RunJob
    from src.openship.runs.queue import claim_run
    from src.openship.runs.sessions.admission import SessionAdmissionError

    with TestSessionLocal() as db:
        _, _, _, run, _, _ = _v6_identity(db)
        job = db.query(RunJob).filter_by(run_id=run.id).one()
        run.status, run.fence = "queued", 2
        job.fence, job.owner_id, job.lease_until = 4, None, None
        state = db.get(MessageTransportState, 1)
        state.active = state.execution_open = True
        db.flush()
        enqueue_run(db, run.id, job.dispatch_generation, epoch=state.transport_epoch)
        db.commit()

        def refuse(*args, **kwargs):
            raise SessionAdmissionError("session busy")

        monkeypatch.setattr(
            "src.openship.runs.sessions.admission.acquire_session_owner", refuse
        )
        decision = claim_run(
            db,
            run_id=run.id,
            generation=job.dispatch_generation,
            epoch=state.transport_epoch,
            worker_id="deferred-worker",
            lease_seconds=30,
        )
        assert (decision.kind, decision.code) == ("defer", "session_busy")
        persisted_job = db.query(RunJob).filter_by(run_id=run.id).one()
        assert (db.get(Run, run.id).fence, persisted_job.fence) == (2, 4)
        db.rollback()


def test_busy_followup_stays_fifo():
    from src.openship.runs.sessions.admission import (
        SessionAdmissionError,
        acquire_session_owner,
        admit_session_input,
    )

    with TestSessionLocal() as db:
        user, _, conversation, run, claim, session = _v6_identity(db)
        acquire_session_owner(db, claim=claim)
        db.commit()
        message = Message(
            conversation_id=conversation.id,
            run_id=None,
            role="user",
            content="follow-up",
        )
        db.add(message)
        db.flush()
        with pytest.raises(SessionAdmissionError):
            admit_session_input(
                db,
                user_id=user.id,
                conversation_id=conversation.id,
                message_id=message.id,
                through_sequence=2,
            )
        db.rollback()
        db.refresh(session)
        assert session.input_frontier == 0
        assert run.status == "running"


def test_typed_yes_cannot_consume_confirmation():
    from src.openship.runs.inbox.assignment import assign_next_message
    from src.openship.runs.inbox.models import ConversationInboxEntry
    from src.openship.runs.tasks.models import TaskDecisionRecord

    with TestSessionLocal() as db:
        user, _, conversation, run, _, _ = _v6_identity(db)
        decision = TaskDecisionRecord(
            task_id=uuid.uuid4(),
            run_id=run.id,
            request_id=uuid.uuid4(),
            kind="plan_confirmation",
            plan_revision=1,
            expected_digest="a" * 64,
            request_json="{}",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            state="open",
        )
        # Decision rows require a real task; a plan confirmation is represented
        # by the existing task decision machinery rather than generic text.
        db.add(decision)
        db.flush()
        message = Message(
            conversation_id=conversation.id, run_id=None, role="user", content="yes"
        )
        db.add(message)
        db.flush()
        entry = ConversationInboxEntry(
            conversation_id=conversation.id,
            message_id=message.id,
            client_request_id=str(uuid.uuid4()),
            request_digest="b" * 64,
            sequence=1,
            disposition=None,
            status="awaiting",
            request_json="{}",
        )
        db.add(entry)
        db.commit()
        assigned = assign_next_message(
            db, conversation_id=conversation.id, user_id=user.id, now=datetime.now(UTC)
        )
        assert assigned is not None
        assert assigned.disposition == "queued"
        assert assigned.run_id is None
        assert db.get(TaskDecisionRecord, decision.id).state == "open"
        db.rollback()


def test_manual_outcome_is_imported_once_under_owner():
    from src.openship.runs.sessions.admission import (
        SessionAdmissionError,
        acquire_session_owner,
        import_manual_outcome,
    )
    from src.openship.runs.sessions.models import SessionEntry

    with TestSessionLocal() as db:
        user, project, conversation, _run, claim, session = _v6_identity(db)
        owner = acquire_session_owner(db, claim=claim)
        db.commit()

        # The outcome a maintained manual door really commits: a model-free
        # tool run in this conversation and the one succeeded operation it
        # published - the v6-native runtime never writes a tool Message row.
        manual_run = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            status="completed",
            kind="tool",
            graph_version=3,
        )
        db.add(manual_run)
        db.flush()
        db.add(
            ToolOperation(
                run_id=manual_run.id,
                project_id=project.id,
                conversation_id=conversation.id,
                principal_id=user.id,
                logical_call_id="manual:0:call:0",
                capability_id="workspace_read",
                capability_version="1.0.0",
                manifest_digest="b" * 64,
                arguments_json="{}",
                arguments_digest="a" * 64,
                request_digest="c" * 64,
                configuration_revision="1",
                execution_bundle_digest="d" * 64,
                status="succeeded",
                result_json='{"item_count": 2}',
                result_digest=hashlib.sha256(b'{"item_count": 2}').hexdigest(),
            )
        )
        db.commit()

        with pytest.raises(SessionAdmissionError):
            import_manual_outcome(
                db,
                session_id=session.id,
                claim=claim,
                outcome_id=uuid.uuid4(),
            )
        db.rollback()

        first = import_manual_outcome(
            db,
            session_id=session.id,
            claim=claim,
            outcome_id=manual_run.id,
        )
        replay = import_manual_outcome(
            db,
            session_id=session.id,
            claim=claim,
            outcome_id=manual_run.id,
        )
        assert first.id == replay.id
        assert first.session_id == owner.session_id
        db.commit()
        assert first.provenance == "operation"
        assert first.reference_type == "operation"
        assert first.stable_id == f"manual-outcome:{manual_run.id}"
        assert (
            db.query(SessionEntry)
            .filter_by(session_id=session.id, stable_id=first.stable_id)
            .count()
            == 1
        )


def _task_pinned_snapshot(profile, **settings_overrides):
    """The snapshot the real admission door freezes, for the pinned units.

    ``service._resolve_task_selection`` pins the declared profile with the
    deployment's task ceilings as defaults, lowered only by the caps the
    profile actually declared - so the profile's own attempt cap is an
    authority the admission check reads. The pinned-episode units resolve
    their snapshot through the same arithmetic.
    """
    import json

    from src.openship.config import Settings
    from src.openship.providers.contracts import RunLimits
    from src.openship.providers.registry import load_profiles
    from src.openship.runs.tasks.contracts import TaskLimits

    deployment = Settings(
        _env_file=None,
        model_profiles_json=json.dumps([profile]),
        model_default_profile_id=profile["id"],
        **settings_overrides,
    )
    ceilings = TaskLimits()
    return load_profiles(deployment).resolve_task(
        None,
        (),
        task_limits=RunLimits(
            max_attempts=min(
                ceilings.max_generation_attempts, deployment.agentic_max_generation_attempts
            ),
            max_output_tokens=min(
                ceilings.max_output_tokens_per_request, deployment.model_max_tokens
            ),
            run_timeout_seconds=deployment.workflow_run_timeout_seconds,
            max_context_bytes=deployment.model_max_context_bytes,
        ),
    )


def test_pinned_episode_refuses_ceilings_the_profile_snapshot_cannot_admit(monkeypatch):
    """A lower-profile snapshot refuses the pinned ceilings instead of lowering.

    The pinned branch validates EVERY proposed ceiling - attempts, per-request
    output and timeout - against the resolved profile AND the operator limits.
    A profile that cannot admit one of them never silently narrows the pinned
    episode: admission refuses, and no Run or snapshot is written.
    """
    import json

    from src.openship.runs import service
    from src.openship.runs.inbox.models import ConversationInboxEntry
    from src.openship.runs.sessions.admission import (
        SessionAdmissionError,
        admit_session_input,
    )
    from tests.conftest import TestSessionLocal, profile_spec

    profile = profile_spec("admission_low")
    profile["capabilities"]["tool_calls"] = True
    profile["limits"] = {
        # The snapshot cannot admit the pinned per-request output ceiling:
        # refusal, not a silently narrowed episode.
        "max_attempts": 16,
        "max_output_tokens": 2_000,
        "run_timeout_seconds": 1_800,
    }
    selected_model = _task_pinned_snapshot(profile)
    monkeypatch.setattr(service, "_resolve_task_selection", lambda *_args: selected_model)

    with TestSessionLocal() as db:
        user, _, conversation, prior_run, _, _session = _v6_identity(db)
        prior_run.status = "completed"
        message = Message(
            conversation_id=conversation.id, role="user", content="Pinned episode."
        )
        db.add(message)
        db.flush()
        db.add(
            ConversationInboxEntry(
                conversation_id=conversation.id,
                message_id=message.id,
                client_request_id=f"pinned-{uuid.uuid4()}",
                request_digest="b" * 64,
                sequence=1,
                disposition="queued",
                status="queued",
                request_json=json.dumps(
                    {
                        "enable_tools": True,
                        "agent_mode": "auto",
                        "artifact_ids": [],
                        "connector_selections": {},
                        "scenario": "pinned-episode",
                    }
                ),
            )
        )
        db.commit()

        with pytest.raises(SessionAdmissionError):
            admit_session_input(
                db,
                user_id=user.id,
                conversation_id=conversation.id,
                message_id=message.id,
                through_sequence=1,
            )
        assert (
            db.query(ConversationInboxEntry)
            .filter_by(message_id=message.id)
            .one()
            .status
            == "queued"
        ), "the refused pinned episode lands no Run"


def test_pinned_episode_refuses_attempts_the_profile_snapshot_cannot_admit(monkeypatch):
    """A profile whose attempt cap is lower refuses the pinned episode.

    The maintained lowering door narrows task attempts against the resolved
    profile's own cap (:func:`task_ceilings` caps by
    ``profile_limits.max_attempts``), so the profile IS an attempts authority:
    a profile that cannot admit the pinned generation-attempt ceiling is
    refused outright - the pinned episode is never quietly lowered to the
    profile's cap, and no Run or snapshot lands.
    """
    import json

    from src.openship.runs import service
    from src.openship.runs.inbox.models import ConversationInboxEntry
    from src.openship.runs.sessions.admission import (
        SessionAdmissionError,
        admit_session_input,
    )
    from tests.conftest import TestSessionLocal, profile_spec

    profile = profile_spec("admission_low_attempts")
    profile["capabilities"]["tool_calls"] = True
    profile["limits"] = {
        # The snapshot cannot admit the pinned generation-attempt ceiling.
        "max_attempts": 2,
        "max_output_tokens": 4_000,
        "run_timeout_seconds": 1_800,
    }
    selected_model = _task_pinned_snapshot(profile)
    monkeypatch.setattr(service, "_resolve_task_selection", lambda *_args: selected_model)

    with TestSessionLocal() as db:
        user, _, conversation, prior_run, _, _session = _v6_identity(db)
        prior_run.status = "completed"
        message = Message(
            conversation_id=conversation.id, role="user", content="Pinned episode."
        )
        db.add(message)
        db.flush()
        db.add(
            ConversationInboxEntry(
                conversation_id=conversation.id,
                message_id=message.id,
                client_request_id=f"pinned-{uuid.uuid4()}",
                request_digest="b" * 64,
                sequence=1,
                disposition="queued",
                status="queued",
                request_json=json.dumps(
                    {
                        "enable_tools": True,
                        "agent_mode": "auto",
                        "artifact_ids": [],
                        "connector_selections": {},
                        "scenario": "pinned-episode",
                    }
                ),
            )
        )
        db.commit()

        with pytest.raises(SessionAdmissionError):
            admit_session_input(
                db,
                user_id=user.id,
                conversation_id=conversation.id,
                message_id=message.id,
                through_sequence=1,
            )
        assert (
            db.query(ConversationInboxEntry)
            .filter_by(message_id=message.id)
            .one()
            .status
            == "queued"
        ), "the refused pinned episode lands no Run"


def test_pinned_episode_refuses_ceilings_the_operator_authority_cannot_admit(
    monkeypatch,
):
    """A lower operator deadline refuses the pinned episode's own ceiling.

    The pinned branch checks EVERY proposed ceiling against EVERY authority
    that bounds it before any is written: here the operator's run timeout is
    below the pinned deadline, so admission refuses - the pinned episode is
    never quietly narrowed to the operator's bound, and no Run lands.
    """
    import json

    from src.openship.runs import service
    from src.openship.runs.inbox.models import ConversationInboxEntry
    from src.openship.runs.sessions.admission import (
        SessionAdmissionError,
        admit_session_input,
    )
    from tests.conftest import TestSessionLocal, profile_spec

    profile = profile_spec("admission_low_operator")
    profile["capabilities"]["tool_calls"] = True
    profile["limits"] = {
        "max_attempts": 16,
        "max_output_tokens": 4_000,
        "run_timeout_seconds": 1_800,
    }
    selected_model = _task_pinned_snapshot(
        profile, workflow_run_timeout_seconds=900
    )
    monkeypatch.setattr(service, "_resolve_task_selection", lambda *_args: selected_model)

    with TestSessionLocal() as db:
        user, _, conversation, prior_run, _, _session = _v6_identity(db)
        prior_run.status = "completed"
        message = Message(
            conversation_id=conversation.id, role="user", content="Pinned episode."
        )
        db.add(message)
        db.flush()
        db.add(
            ConversationInboxEntry(
                conversation_id=conversation.id,
                message_id=message.id,
                client_request_id=f"pinned-{uuid.uuid4()}",
                request_digest="b" * 64,
                sequence=1,
                disposition="queued",
                status="queued",
                request_json=json.dumps(
                    {
                        "enable_tools": True,
                        "agent_mode": "auto",
                        "artifact_ids": [],
                        "connector_selections": {},
                        "scenario": "pinned-episode",
                    }
                ),
            )
        )
        db.commit()

        with pytest.raises(SessionAdmissionError):
            admit_session_input(
                db,
                user_id=user.id,
                conversation_id=conversation.id,
                message_id=message.id,
                through_sequence=1,
            )
        assert (
            db.query(ConversationInboxEntry)
            .filter_by(message_id=message.id)
            .one()
            .status
            == "queued"
        ), "the refused pinned episode lands no Run"


def test_pinned_episode_is_admitted_before_claim_without_run_rewrite(monkeypatch):
    """The pinned ceilings land pre-claim; the queued Run carries no rewrite.

    The lane configures only validated operator inputs: a profile snapshot that
    admits the pinned ceilings and the inbox request's own scenario marker.
    No admission function is replaced and no already-created Run is widened.
    """
    import json

    from src.openship.runs import service
    from src.openship.runs.inbox.models import ConversationInboxEntry
    from src.openship.runs.sessions.admission import admit_session_input
    from src.openship.runs.tasks.contracts import TaskLimits
    from src.openship.runs.tasks.v6_contracts import ExecutionConfigV6
    from tests.conftest import TestSessionLocal, profile_spec

    profile = profile_spec("admission_pinned")
    profile["capabilities"]["tool_calls"] = True
    profile["limits"] = {
        "max_attempts": 16,
        "max_output_tokens": 4_000,
        "run_timeout_seconds": 1_800,
    }
    selected_model = _task_pinned_snapshot(profile)
    monkeypatch.setattr(service, "_resolve_task_selection", lambda *_args: selected_model)

    with TestSessionLocal() as db:
        user, _, conversation, prior_run, _, _session = _v6_identity(db)
        prior_run.status = "completed"
        message = Message(
            conversation_id=conversation.id, role="user", content="Pinned episode."
        )
        db.add(message)
        db.flush()
        db.add(
            ConversationInboxEntry(
                conversation_id=conversation.id,
                message_id=message.id,
                client_request_id=f"pinned-{uuid.uuid4()}",
                request_digest="b" * 64,
                sequence=1,
                disposition="queued",
                status="queued",
                request_json=json.dumps(
                    {
                        "enable_tools": True,
                        "agent_mode": "auto",
                        "artifact_ids": [],
                        "connector_selections": {},
                        "scenario": "pinned-episode",
                    }
                ),
            )
        )
        db.commit()

        run = admit_session_input(
            db,
            user_id=user.id,
            conversation_id=conversation.id,
            message_id=message.id,
            through_sequence=1,
        )
        db.commit()
        assert run.status == "queued"
        execution = ExecutionConfigV6.model_validate_json(run.execution_configuration)
        assert execution.episode_limits.max_plan_steps == 8
        assert execution.episode_limits.max_tool_calls == 16
        assert execution.episode_limits.max_model_turns == 16
        assert execution.episode_limits.max_generation_attempts == 16
        assert execution.loop_limits.max_output_tokens_per_request == 4_000
        assert execution.loop_limits.max_total_output_tokens == 48_000
        assert execution.loop_limits.deadline_seconds == 1_800
        # No post-admission Run widening: the pinned snapshot is the Run's own
        # bytes, and the ordinary defaults stay the maintained ones.
        assert run.execution_configuration == execution.model_dump_json()
        assert TaskLimits().max_model_turns == 20
        assert execution.episode_limits.max_model_turns != TaskLimits().max_model_turns


def test_v6_admission_always_includes_available_tools_when_enable_tools_false(
    monkeypatch,
):
    import json

    from src.openship.config import settings
    from src.openship.runs import service
    from src.openship.runs.inbox.models import ConversationInboxEntry
    from src.openship.runs.sessions.admission import admit_session_input
    from src.openship.runs.tasks.v6_contracts import ExecutionConfigV6
    from tests.conftest import TestSessionLocal, profile_spec

    profile = profile_spec("admission_always_tools")
    profile["adapter"] = "openai"
    profile["adapter_options"]["adapter"] = "openai"
    profile["capabilities"]["tool_calls"] = True
    profile["capabilities"]["parallel_tool_calls"] = False
    selected_model = _task_pinned_snapshot(profile)
    monkeypatch.setattr(service, "_resolve_task_selection", lambda *_args: selected_model)
    monkeypatch.setattr(settings, "tool_enabled_ids", "web_fetch,python_execute")

    with TestSessionLocal() as db:
        user, _, conversation, prior_run, _, _session = _v6_identity(db)
        prior_run.status = "completed"
        message = Message(
            conversation_id=conversation.id, role="user", content="Run with tools."
        )
        db.add(message)
        db.flush()
        db.add(
            ConversationInboxEntry(
                conversation_id=conversation.id,
                message_id=message.id,
                client_request_id=f"always-tools-{uuid.uuid4()}",
                request_digest="c" * 64,
                sequence=1,
                disposition="queued",
                status="queued",
                request_json=json.dumps(
                    {
                        "enable_tools": False,
                        "agent_mode": "auto",
                        "artifact_ids": [],
                        "connector_selections": {},
                    }
                ),
            )
        )
        db.commit()

        run = admit_session_input(
            db,
            user_id=user.id,
            conversation_id=conversation.id,
            message_id=message.id,
            through_sequence=1,
        )
        db.commit()
        execution = ExecutionConfigV6.model_validate_json(run.execution_configuration)
        assert sorted(cap.id for cap in execution.allowed_capabilities) == [
            "python_execute",
            "web_fetch",
        ]


def test_v6_admission_allows_chat_without_tools_when_profile_disallows_tools(
    monkeypatch,
):
    import json

    from src.openship.config import settings
    from src.openship.runs import service
    from src.openship.runs.inbox.models import ConversationInboxEntry
    from src.openship.runs.sessions.admission import admit_session_input
    from src.openship.runs.tasks.v6_contracts import ExecutionConfigV6
    from tests.conftest import TestSessionLocal, profile_spec

    profile = profile_spec("admission_no_tools")
    profile["adapter"] = "openai"
    profile["adapter_options"]["adapter"] = "openai"
    profile["capabilities"]["tool_calls"] = False
    selected_model = _task_pinned_snapshot(profile)
    monkeypatch.setattr(service, "_resolve_task_selection", lambda *_args: selected_model)
    monkeypatch.setattr(settings, "tool_enabled_ids", "web_fetch,python_execute")

    with TestSessionLocal() as db:
        user, _, conversation, prior_run, _, _session = _v6_identity(db)
        prior_run.status = "completed"
        message = Message(
            conversation_id=conversation.id, role="user", content="Plain hello."
        )
        db.add(message)
        db.flush()
        db.add(
            ConversationInboxEntry(
                conversation_id=conversation.id,
                message_id=message.id,
                client_request_id=f"no-tools-{uuid.uuid4()}",
                request_digest="d" * 64,
                sequence=1,
                disposition="queued",
                status="queued",
                request_json=json.dumps(
                    {
                        "enable_tools": True,
                        "agent_mode": "auto",
                        "artifact_ids": [],
                        "connector_selections": {},
                    }
                ),
            )
        )
        db.commit()

        run = admit_session_input(
            db,
            user_id=user.id,
            conversation_id=conversation.id,
            message_id=message.id,
            through_sequence=1,
        )
        db.commit()
        execution = ExecutionConfigV6.model_validate_json(run.execution_configuration)
        assert execution.allowed_capabilities == ()
