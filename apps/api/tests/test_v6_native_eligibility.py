"""Boundary units for the server-assigned runtime generation.

Only conversations the creation door marked belong to this runtime. The marker
is written by the server, never accepted from a client, never backfilled and
never inferred from the absence of a session. These units read the doors and
the scan predicates that key off it; the connected lane proves the same doors
hold under real HTTP submission.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import insert

from src.openship.auth.models import User
from src.openship.capabilities.contracts import decode_execution_config
from src.openship.chat.models import Conversation
from src.openship.runs.models import Run
from src.openship.runs.sessions.eligibility import (
    RUNTIME_GENERATION,
    STATE_VERSION,
    native_conversation_predicate,
    native_session_predicate,
    require_native_conversation,
)
from src.openship.runs.sessions.models import ConversationSession
from src.openship.runs.tasks.contracts import TaskContext
from src.openship.runs.tasks.v6_contracts import (
    ConversationEpisodeLimits,
    ExecutionConfigV6,
)
from src.openship.sandboxes.profile_schema import ProfileCatalog, catalog_digest
from src.openship.workspace.models import Project
from tests.conftest import TestSessionLocal

#: A marker from an experiment that never belonged to this runtime.
_FOREIGN_GENERATION = "v5-legacy-1"


def _seed_lane(marker: str | None) -> uuid.UUID:
    """One conversation carrying exactly the marker the lane names.

    Written through a raw insert: the creation door assigns the marker through
    the ORM's column default, so a raw row is the only way an existing
    conversation - marker NULL or foreign - can arrive.
    """
    suffix = uuid.uuid4().hex[:8]
    with TestSessionLocal() as db:
        user = User(
            username=f"eligibility-{suffix}",
            email=f"eligibility-{suffix}@example.test",
            password_hash="hash",
        )
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name=f"eligibility-{suffix}")
        db.add(project)
        db.commit()
        conversation_id = uuid.uuid4()
        db.execute(
            insert(Conversation).values(
                id=conversation_id,
                user_id=user.id,
                project_id=project.id,
                title="Eligibility lane",
                agent_runtime=marker,
            )
        )
        db.commit()
        return conversation_id


def _seed_session(conversation_id: uuid.UUID, *, state_version: int, graph_version: int) -> uuid.UUID:
    """One session under a conversation, at exactly the versions named."""
    with TestSessionLocal() as db:
        conversation = db.get(Conversation, conversation_id)
        session = ConversationSession(
            id=uuid.uuid4(),
            conversation_id=conversation_id,
            project_id=conversation.project_id,
            epoch=1,
            graph_version=graph_version,
            state_version=state_version,
            status="active",
            input_frontier=0,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        db.add(session)
        db.commit()
        return session.id


def test_only_the_server_marker_admits_a_submission():
    native = _seed_lane(RUNTIME_GENERATION)
    old = _seed_lane(None)
    foreign = _seed_lane(_FOREIGN_GENERATION)
    with TestSessionLocal() as db:
        admitted = require_native_conversation(db, conversation_id=native)
        assert admitted.agent_runtime == RUNTIME_GENERATION
        for refused in (old, foreign):
            with pytest.raises(HTTPException) as refusal:
                require_native_conversation(db, conversation_id=refused)
            assert refusal.value.status_code == 409
            assert refusal.value.detail["error"]["code"] == "conversation_runtime_unavailable"
        for conversation_id, marker in ((native, RUNTIME_GENERATION), (old, None), (foreign, _FOREIGN_GENERATION)):
            assert db.get(Conversation, conversation_id).agent_runtime == marker


def test_the_eligibility_door_never_creates_or_rewrites_a_session():
    native = _seed_lane(RUNTIME_GENERATION)
    old = _seed_lane(None)
    old_session = _seed_session(old, state_version=1, graph_version=6)
    with TestSessionLocal() as db:
        require_native_conversation(db, conversation_id=native)
        assert (
            db.query(ConversationSession)
            .filter_by(conversation_id=native)
            .count()
            == 0
        )
        assert (
            db.query(Run)
            .filter_by(conversation_id=native)
            .count()
            == 0
        )
    with TestSessionLocal() as db:
        with pytest.raises(HTTPException) as refusal:
            require_native_conversation(db, conversation_id=old)
        assert refusal.value.status_code == 409
        held = db.get(ConversationSession, old_session)
        assert held.state_version == 1 and held.graph_version == 6
        assert held.status == "active" and held.input_frontier == 0
        assert held.owner_run_id is None and held.owner_fence is None


def test_the_scan_predicates_select_only_the_new_generation():
    native = _seed_lane(RUNTIME_GENERATION)
    old = _seed_lane(None)
    foreign = _seed_lane(_FOREIGN_GENERATION)
    lane = (native, old, foreign)
    native_session = _seed_session(native, state_version=STATE_VERSION, graph_version=6)
    old_session = _seed_session(old, state_version=1, graph_version=6)
    lane_sessions = (native_session, old_session)
    with TestSessionLocal() as db:
        selected = (
            db.query(Conversation)
            .filter(native_conversation_predicate(), Conversation.id.in_(lane))
            .all()
        )
        assert [item.id for item in selected] == [native]
        refused = (
            db.query(Conversation)
            .filter(native_conversation_predicate(), Conversation.id.in_((old, foreign)))
            .all()
        )
        assert refused == []
        admitted_sessions = (
            db.query(ConversationSession)
            .filter(native_session_predicate(), ConversationSession.id.in_(lane_sessions))
            .all()
        )
        assert [item.id for item in admitted_sessions] == [native_session]
        assert (
            db.query(ConversationSession)
            .filter(native_session_predicate(), ConversationSession.id == old_session)
            .count()
            == 0
        )
        assert db.get(ConversationSession, old_session).state_version == 1


def test_state_version_two_is_the_only_native_schema_this_runtime_writes():
    assert STATE_VERSION == 2
    assert RUNTIME_GENERATION == "v6-native-1"
    conversation_id = _seed_lane(RUNTIME_GENERATION)
    session_id = _seed_session(conversation_id, state_version=STATE_VERSION, graph_version=6)
    with TestSessionLocal() as db:
        session = db.get(ConversationSession, session_id)
        assert session.state_version == STATE_VERSION
        assert session.graph_version == 6


def test_an_older_generation_snapshot_never_admits():
    catalog = ProfileCatalog.model_validate({"schema_version": 1, "profiles": {}})
    context = TaskContext(
        root_run_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        conversation_id=uuid.uuid4(),
        initiator_id=uuid.uuid4(),
        scope="conversation",
        mode="auto",
        graph_version=6,
        original_intent="Inspect the supplied data.",
    )
    admitted = ExecutionConfigV6(
        runtime_generation=RUNTIME_GENERATION,
        session_id=uuid.uuid4(),
        session_epoch=1,
        input_frontier=0,
        aws_read_catalog_digest="a" * 64,
        task_context=context,
        profile_catalog=catalog,
        profile_catalog_digest=catalog_digest(catalog),
        episode_limits=ConversationEpisodeLimits(
            max_plan_steps=8,
            max_tool_calls=16,
            max_model_turns=16,
            max_generation_attempts=16,
            max_output_tokens=48000,
        ),
    )
    payload = admitted.model_dump(mode="json")
    assert payload["runtime_generation"] == RUNTIME_GENERATION
    assert isinstance(decode_execution_config(payload), ExecutionConfigV6)

    # An older graph-6 snapshot carries no generation at all: it is not admitted
    # and guessed at, it fails to build.
    stale = dict(payload)
    stale.pop("runtime_generation")
    with pytest.raises(ValidationError) as refused:
        ExecutionConfigV6(**stale)
    assert "runtime_generation" in str(refused.value)

    foreign = dict(payload)
    foreign["runtime_generation"] = _FOREIGN_GENERATION
    with pytest.raises(ValidationError) as refused:
        ExecutionConfigV6(**foreign)
    assert _FOREIGN_GENERATION in str(refused.value)
