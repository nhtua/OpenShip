import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from src.openship.runs.queue import Claim
from src.openship.runs.tasks.allowances import TaskAllowanceRecord, active_deadline
from src.openship.runs.tasks.models import TaskRecord
from src.openship.runs.tasks.v6_clock import elapsed_active_ms, open_active_interval
from tests.conftest import TestSessionLocal


def test_wait_does_not_spend_active_time():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    deadline = active_deadline(start, active_ms=0)
    resumed = active_deadline(start + timedelta(hours=23), active_ms=0)
    assert deadline == start + timedelta(hours=24)
    assert resumed == start + timedelta(hours=47)


def test_active_elapsed_rounds_up_fractional_milliseconds():
    started = datetime(2026, 1, 1, tzinfo=UTC)
    assert elapsed_active_ms(started, started + timedelta(microseconds=1)) == 1


def test_backward_time_refuses_to_close_and_does_not_charge():
    started = datetime(2026, 1, 1, tzinfo=UTC)
    with pytest.raises(ValueError, match="before interval start"):
        elapsed_active_ms(started, started - timedelta(microseconds=1))


def test_endpoint_timestamps_cannot_reveal_an_intermediate_clock_rollback():
    started = datetime(2026, 1, 1, tzinfo=UTC)
    observed_advance = started + timedelta(seconds=10)
    rolled_back_end = started + timedelta(seconds=6)

    assert elapsed_active_ms(started, observed_advance) == 10_000
    # The persisted start/end pair contains no evidence that the clock reached
    # +10s before returning +6s. This is why DB-wall-clock intervals are not
    # safe for production admission without a monotonic runtime observation.
    assert elapsed_active_ms(started, rolled_back_end) == 6_000


def _sqlite_clock_case(*, deadline_offset: timedelta):
    from src.openship.auth.models import User
    from src.openship.chat.models import Conversation
    from src.openship.runs.models import Run, RunJob
    from src.openship.runs.tasks.contracts import TaskContext
    from src.openship.runs.tasks.v6_contracts import (
        ConversationEpisodeLimits,
        ExecutionConfigV6,
    )
    from src.openship.sandboxes.profile_schema import ProfileCatalog, catalog_digest
    from src.openship.workspace.models import Project

    with TestSessionLocal() as db:
        suffix = uuid.uuid4().hex
        user = User(username=f"clock_{suffix}", email=f"clock_{suffix}@test", password_hash="x")
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name=suffix)
        db.add(project)
        db.flush()
        conversation = Conversation(user_id=user.id, project_id=project.id, title="clock")
        db.add(conversation)
        db.flush()
        lease = datetime.now(UTC) + timedelta(minutes=5)
        run = Run(
            conversation_id=conversation.id, project_id=project.id, status="running",
            kind="chat", graph_version=6, fence=1,
        )
        db.add(run)
        db.flush()
        catalog = ProfileCatalog.model_validate({"schema_version": 1, "profiles": {}})
        run.execution_configuration = ExecutionConfigV6(
            session_id=uuid.uuid4(), session_epoch=1, input_frontier=0,
            aws_read_catalog_digest="a" * 64,
            task_context=TaskContext(
                root_run_id=run.id, project_id=project.id,
                conversation_id=conversation.id, initiator_id=user.id,
                scope="conversation", mode="copilot", graph_version=6,
                original_intent="test",
            ),
            profile_catalog=catalog, profile_catalog_digest=catalog_digest(catalog),
            episode_limits=ConversationEpisodeLimits(
                max_plan_steps=32, max_tool_calls=64, max_model_turns=128,
                max_generation_attempts=256, max_output_tokens=48000,
                active_deadline_at=datetime.now(UTC) + deadline_offset,
            ),
        ).model_dump_json()
        db.add(RunJob(run_id=run.id, fence=1, owner_id="clock-worker", lease_until=lease))
        task = TaskRecord(
            run_id=run.id, project_id=project.id, conversation_id=conversation.id,
            initiator_id=user.id, graph_version=6,
        )
        db.add(task)
        db.commit()
        task_id, run_id, user_id = task.id, run.id, user.id
        claim = Claim(run_id, 1, lease, "clock-worker", user_id)
    return task_id, claim


def test_sqlite_open_interval_remains_inside_caller_rollback():
    task_id, claim = _sqlite_clock_case(deadline_offset=timedelta(hours=1))
    with TestSessionLocal() as db:
        open_active_interval(db, claim=claim, task_id=task_id, now=datetime.now(UTC))
        db.rollback()

    with TestSessionLocal() as db:
        assert db.scalar(select(TaskAllowanceRecord).where(
            TaskAllowanceRecord.task_id == task_id
        )) is None


@pytest.mark.parametrize("pending_work", [False, True])
def test_sqlite_successful_open_rollback_with_or_without_pending_work(pending_work):
    from src.openship.auth.models import User

    task_id, claim = _sqlite_clock_case(deadline_offset=timedelta(hours=1))
    with TestSessionLocal() as db:
        unrelated = None
        if pending_work:
            unrelated = User(
                username=f"pending_{uuid.uuid4().hex}",
                email=f"{uuid.uuid4().hex}@test",
                password_hash="x",
            )
            db.add(unrelated)
        open_active_interval(db, claim=claim, task_id=task_id, now=datetime.now(UTC))
        unrelated_id = unrelated.id if unrelated else None
        db.rollback()

    with TestSessionLocal() as db:
        assert db.scalar(select(TaskAllowanceRecord).where(
            TaskAllowanceRecord.task_id == task_id
        )) is None
        if unrelated_id is not None:
            assert db.get(User, unrelated_id) is None


@pytest.mark.parametrize("allowance_exists", [False, True])
def test_sqlite_expired_refusal_caught_and_committed_preserves_pending_work(
    allowance_exists,
):
    from src.openship.auth.models import User

    task_id, claim = _sqlite_clock_case(deadline_offset=-timedelta(seconds=1))
    before = None
    if allowance_exists:
        from src.openship.runs.tasks.allowances import allowance_row

        with TestSessionLocal() as db:
            row = allowance_row(db, task_id)
            db.commit()
            before = (row.base_json, row.consumed_json, row.active_ms)

    with TestSessionLocal() as db:
        unrelated = User(
            username=f"pending_{uuid.uuid4().hex}",
            email=f"{uuid.uuid4().hex}@test",
            password_hash="x",
        )
        db.add(unrelated)
        with pytest.raises(ValueError, match="deadline has expired"):
            open_active_interval(db, claim=claim, task_id=task_id, now=datetime.now(UTC))
        unrelated_id = unrelated.id
        db.commit()

    with TestSessionLocal() as db:
        assert db.get(User, unrelated_id) is not None
        row = db.scalar(select(TaskAllowanceRecord).where(
            TaskAllowanceRecord.task_id == task_id
        ))
        if before is None:
            assert row is None
        else:
            assert row is not None
            assert (row.base_json, row.consumed_json, row.active_ms) == before


@pytest.mark.parametrize("pending_work", [False, True])
def test_sqlite_caller_nested_savepoint_fails_closed_without_mutation(pending_work):
    from src.openship.auth.models import User

    task_id, claim = _sqlite_clock_case(deadline_offset=timedelta(hours=1))
    with TestSessionLocal() as db:
        unrelated = None
        if pending_work:
            unrelated = User(
                username=f"nested_{uuid.uuid4().hex}",
                email=f"{uuid.uuid4().hex}@test",
                password_hash="x",
            )
            db.add(unrelated)
        with (
            db.begin_nested(),
            pytest.raises(ValueError, match="caller-owned SQLite savepoint"),
        ):
            open_active_interval(
                db, claim=claim, task_id=task_id, now=datetime.now(UTC)
            )
        unrelated_id = unrelated.id if unrelated else None
        db.rollback()

    with TestSessionLocal() as db:
        assert db.scalar(
            select(TaskAllowanceRecord).where(TaskAllowanceRecord.task_id == task_id)
        ) is None
        if unrelated_id is not None:
            assert db.get(User, unrelated_id) is None


def test_sqlite_caller_nested_savepoint_refusal_can_be_caught_and_committed():
    from src.openship.auth.models import User

    task_id, claim = _sqlite_clock_case(deadline_offset=timedelta(hours=1))
    with TestSessionLocal() as db:
        unrelated = User(
            username=f"nested_{uuid.uuid4().hex}",
            email=f"{uuid.uuid4().hex}@test",
            password_hash="x",
        )
        db.add(unrelated)
        with (
            db.begin_nested(),
            pytest.raises(ValueError, match="caller-owned SQLite savepoint"),
        ):
            open_active_interval(
                db, claim=claim, task_id=task_id, now=datetime.now(UTC)
            )
        unrelated_id = unrelated.id
        db.commit()

    with TestSessionLocal() as db:
        assert db.get(User, unrelated_id) is not None
        assert db.scalar(
            select(TaskAllowanceRecord).where(TaskAllowanceRecord.task_id == task_id)
        ) is None


def test_sqlite_preexisting_physical_transaction_nested_call_fails_closed():
    task_id, claim = _sqlite_clock_case(deadline_offset=timedelta(hours=1))
    with TestSessionLocal() as db:
        connection = db.connection()
        connection.exec_driver_sql("BEGIN")
        with (
            db.begin_nested(),
            pytest.raises(ValueError, match="caller-owned SQLite savepoint"),
        ):
            open_active_interval(
                db, claim=claim, task_id=task_id, now=datetime.now(UTC)
            )
        db.rollback()

    with TestSessionLocal() as db:
        assert db.scalar(
            select(TaskAllowanceRecord).where(TaskAllowanceRecord.task_id == task_id)
        ) is None
