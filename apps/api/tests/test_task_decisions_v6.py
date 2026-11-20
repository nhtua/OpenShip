"""Bound v6 continuation decision requests (Task 15B legs; grows through 15C-15D).

While one v6 request is open for a task, allocating another - any kind -
returns that same open request, never a second row. The request digest
covers the task's pinned ledger (session/epoch, origin, revision, evidence,
usage/reservations, limiting dimensions, the exact proposed grants, hard
caps, expiry), so a changed ledger moves it. Allocation consumes nothing:
no grant row and no allowance revision bump.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime

from src.openship.auth.models import User
from src.openship.capabilities.contracts import SHA256_PATTERN
from src.openship.chat.models import Conversation
from src.openship.runs.models import Run
from src.openship.runs.sessions.models import ConversationSession
from src.openship.runs.tasks.allowances import TaskAllowanceRecord
from src.openship.runs.tasks.contracts import TaskContext
from src.openship.runs.tasks.models import (
    TaskDecisionRecord,
    TaskGrantRecord,
    TaskRecord,
)
from src.openship.runs.tasks.v6_contracts import (
    ConversationEpisodeLimits,
    ExecutionConfigV6,
)
from src.openship.runs.tasks.v6_decisions import prepare_continuation_request
from src.openship.sandboxes.profile_schema import ProfileCatalog, catalog_digest
from src.openship.workspace.models import Project
from tests.conftest import TestSessionLocal

BASE_ALLOWANCE = {
    "steps": 32,
    "tool_calls": 64,
    "model_turns": 128,
    "generation_attempts": 256,
    "output_tokens": 48_000,
    "active_ms": 24 * 60 * 60 * 1000,
}


def _seed_v6_lane(
    db,
    *,
    base_allowance: dict[str, int] | None = None,
    consumed: dict[str, int] | None = None,
    max_output_tokens: int = 48_000,
) -> TaskRecord:
    """One seeded v6 identity chain plus its pinned allowance ledger row."""
    suffix = uuid.uuid4().hex[:12]
    user = User(
        username=f"decision_{suffix}",
        email=f"decision_{suffix}@example.test",
        password_hash="hash",
    )
    db.add(user)
    db.flush()
    project = Project(owner_user_id=user.id, name=f"decision {suffix}")
    db.add(project)
    db.flush()
    conversation = Conversation(
        user_id=user.id, project_id=project.id, title="decision"
    )
    db.add(conversation)
    db.flush()
    run = Run(
        conversation_id=conversation.id,
        project_id=project.id,
        status="completed",
        kind="chat",
        graph_version=6,
    )
    db.add(run)
    db.flush()
    session = ConversationSession(
        conversation_id=conversation.id,
        project_id=project.id,
        epoch=1,
        graph_version=6,
        state_version=1,
        owner_run_id=run.id,
        owner_fence=1,
        status="active",
    )
    db.add(session)
    db.flush()
    run.session_id = session.id
    catalog = ProfileCatalog.model_validate({"schema_version": 1, "profiles": {}})
    run.execution_configuration = ExecutionConfigV6(
        session_id=session.id,
        session_epoch=1,
        input_frontier=0,
        aws_read_catalog_digest="a" * 64,
        task_context=TaskContext(
            root_run_id=run.id,
            project_id=project.id,
            conversation_id=conversation.id,
            initiator_id=user.id,
            scope="conversation",
            mode="auto",
            graph_version=6,
            original_intent="Keep the task moving between conversations.",
        ),
        profile_catalog=catalog,
        profile_catalog_digest=catalog_digest(catalog),
        episode_limits=ConversationEpisodeLimits(
            max_plan_steps=32,
            max_tool_calls=64,
            max_model_turns=128,
            max_generation_attempts=256,
            max_output_tokens=max_output_tokens,
        ),
    ).model_dump_json()
    task = TaskRecord(
        run_id=run.id,
        project_id=project.id,
        conversation_id=conversation.id,
        initiator_id=user.id,
        graph_version=6,
    )
    db.add(task)
    db.flush()
    db.add(
        TaskAllowanceRecord(
            task_id=task.id,
            base_json=json.dumps(
                {**BASE_ALLOWANCE, **(base_allowance or {})}, sort_keys=True
            ),
            consumed_json=json.dumps(consumed or {}, sort_keys=True),
        )
    )
    db.commit()
    return task


def test_prepare_continuation_request_allocates_one_open_request_per_task():
    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        first = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="execution_continuation",
            now=now,
        )
        db.commit()
        again = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="execution_continuation",
            now=now,
        )
        other = prepare_continuation_request(
            db,
            task_id=task.id,
            originating_run_id=task.run_id,
            kind="repair_cycle",
            now=now,
        )
        assert again.request_id == first.request_id
        assert other.request_id == first.request_id
        assert other.kind == first.kind
        open_rows = (
            db.query(TaskDecisionRecord)
            .filter_by(task_id=task.id)
            .filter(
                TaskDecisionRecord.state == "open",
                TaskDecisionRecord.schema_version == 2,
            )
            .all()
        )
        assert len(open_rows) == 1
        assert open_rows[0].request_id == first.request_id
        assert open_rows[0].kind == "execution_continuation"
        assert open_rows[0].schema_version == 2
        # Allocation consumes no generation: no grant row, no allowance bump.
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 0
        allowance = db.get(TaskAllowanceRecord, task.id)
        assert allowance.revision == 1 and allowance.count == 1


def test_request_digest_covers_grants_and_hard_caps():
    digests = []
    for consumed, base_change, max_output_tokens in (
        (None, None, 48_000),  # baseline
        ({"model_turns": 17}, None, 48_000),  # usage moved
        (None, {"model_turns": 96}, 48_000),  # pinned base -> grants moved
        (None, None, 24_000),  # pinned ceiling moved
    ):
        with TestSessionLocal() as db:
            task = _seed_v6_lane(
                db,
                base_allowance=base_change,
                consumed=consumed,
                max_output_tokens=max_output_tokens,
            )
            request = prepare_continuation_request(
                db,
                task_id=task.id,
                originating_run_id=task.run_id,
                kind="execution_continuation",
                now=datetime(2026, 11, 20, 12, 0, tzinfo=UTC),
            )
            assert re.fullmatch(SHA256_PATTERN, request.expected_digest)
            carried = json.loads(
                db.query(TaskDecisionRecord.request_json)
                .filter_by(task_id=task.id, state="open")
                .one()[0]
            )
            assert carried["hard_caps"] == {"output_tokens": 4000}
            pinned = {**BASE_ALLOWANCE, **(base_change or {})}
            increments = {
                "model_turns": pinned["model_turns"],
                "generation_attempts": pinned["generation_attempts"],
            }
            assert carried["proposed_grants"] == {"execution_continuation": increments}
            digests.append(request.expected_digest)
    assert len(set(digests)) == 4
