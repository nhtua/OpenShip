import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from src.openship.runs.queue import Claim
from src.openship.runs.tasks.allowances import TaskAllowanceRecord, active_deadline
from src.openship.runs.tasks.models import TaskRecord
from src.openship.runs.tasks.v6_clock import (
    close_active_interval,
    elapsed_active_ms,
    open_active_interval,
)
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
            runtime_generation="v6-native-1",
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


def _sqlite_open_interval_then_dead_owner(deadline_offset: timedelta):
    """Open one owned interval, then let its owner die mid-interval.

    The crash is the durable shape a killed worker leaves behind: the ledger
    still holds the interval open under the crashed run/fence, while the run
    is back under a new fence whose lease no longer matches it, so
    ``_active_owner_is_live`` reports the old owner dead. Returns the task,
    the recovery claim, the interval's stored start/deadline, and the single
    conservative charge settling started→deadline must apply exactly once.
    """
    from src.openship.runs.models import Run, RunJob

    task_id, claim = _sqlite_clock_case(deadline_offset=deadline_offset)
    with TestSessionLocal() as db:
        open_active_interval(db, claim=claim, task_id=task_id, now=datetime.now(UTC))
        db.commit()
        row = db.get(TaskAllowanceRecord, task_id)
        started, deadline = row.active_started_at, row.active_deadline_at
        one_charge = elapsed_active_ms(started, deadline)
        db.get(Run, claim.run_id).fence = 2
        job = db.query(RunJob).filter_by(run_id=claim.run_id).one()
        job.fence = 2
        job.owner_id = "recovery-clock-worker"
        job.lease_until = datetime.now(UTC) + timedelta(minutes=5)
        db.commit()
        recovery = Claim(claim.run_id, 2, job.lease_until, "recovery-clock-worker", claim.user_id)
    return task_id, recovery, one_charge, started, deadline


def test_active_interval_crash_recovers_charged_once():
    task_id, recovery, one_charge, _started, _deadline = _sqlite_open_interval_then_dead_owner(
        timedelta(hours=1)
    )
    with TestSessionLocal() as db:
        close_active_interval(
            db, claim=recovery, task_id=task_id, now=datetime.now(UTC)
        )
        db.commit()
        settled = db.get(TaskAllowanceRecord, task_id)
        # The dead owner's open interval settled exactly once: the full
        # started→deadline charge, conservatively, and nothing else moved.
        assert settled.active_ms == one_charge
        assert json.loads(settled.consumed_json)["active_ms"] == one_charge
        assert (settled.active_started_at, settled.active_deadline_at) == (None, None)
        assert (settled.active_run_id, settled.active_fence) == (None, None)
        # No second charge: a later close of the interval that the recovery
        # already settled adds nothing to the ledger.
        close_active_interval(
            db, claim=recovery, task_id=task_id, now=datetime.now(UTC)
        )
        db.commit()
        assert db.get(TaskAllowanceRecord, task_id).active_ms == one_charge


def test_clock_rollback_cannot_lose_or_negate_time(monkeypatch):
    import src.openship.runs.tasks.v6_clock as clock

    task_id, recovery, one_charge, _started, _deadline = _sqlite_open_interval_then_dead_owner(
        timedelta(hours=1)
    )
    with TestSessionLocal() as db:
        # A rolled-back DB clock must never be consulted on this path: the
        # tripwire fires if any regression reintroduces a _database_now-based
        # until= for settling a dead-owner interval.
        def rolled_back_clock(*_args, **_kwargs):
            raise AssertionError(
                "the recovery settle's only time source is the interval's "
                "stored deadline; the wall clock must not be read"
            )

        monkeypatch.setattr(clock, "_database_now", rolled_back_clock)
        close_active_interval(
            db, claim=recovery, task_id=task_id, now=datetime.now(UTC)
        )
        db.commit()
        settled = db.get(TaskAllowanceRecord, task_id)
        # The charge is exactly the stored started→deadline span: an earlier
        # clock reading never negates the interval, never loses its stored
        # time, and never lowers the persisted highwater.
        assert settled.active_ms == one_charge
        assert json.loads(settled.consumed_json)["active_ms"] == one_charge
        assert (settled.active_started_at, settled.active_deadline_at) == (None, None)


def _v6_active_state(db, task_id):
    """One reading of the active-interval fields of the task allowance row."""
    from src.openship.runs.tasks.allowances import TaskAllowanceRecord

    row = db.get(TaskAllowanceRecord, task_id)
    if row is None:
        return None
    return {
        "started": row.active_started_at,
        "deadline": row.active_deadline_at,
        "run_id": row.active_run_id,
        "fence": row.active_fence,
        "active_ms": row.active_ms,
    }


def test_v6_attempt_wrapped_in_owned_active_interval(monkeypatch):
    from src.openship.runs.task_graph import build_task_graph
    from src.openship.runs.tasks.models import TaskRecord, TaskStepAttempt
    from tests.conftest import TestSessionLocal
    from tests.test_task_allowances_v6 import (
        _lane_invocation,
        _lane_model_turn,
        _lane_state,
        _LaneGateway,
        _v6_dispatch_lane,
        _v6_ledger,
    )

    lane = _v6_dispatch_lane(monkeypatch)
    turn = _lane_model_turn([], lane)
    probe = []

    async def _probe_model_turn(*args, **kwargs):
        with TestSessionLocal() as db:
            probe.append(_v6_active_state(db, lane["task_id"]))
        return await turn(*args, **kwargs)

    inner = _LaneGateway(lane=lane, probe=[])

    class _ProbeGateway:
        async def execute_tool(self, **request):
            with TestSessionLocal() as db:
                probe.append(_v6_active_state(db, lane["task_id"]))
            return await inner.execute_tool(**request)

    monkeypatch.setattr(
        "src.openship.runs.task_graph.run_model_turn", _probe_model_turn
    )
    graph = build_task_graph(
        None,
        gateway_factory=lambda: _ProbeGateway(),
        invocation_factory=lambda _state: _lane_invocation(lane),
    )
    state = _lane_state(lane)
    step_out = graph.builder.nodes["step"].runnable.invoke(state)
    graph.builder.nodes["dispatch"].runnable.invoke(
        {**state, "cursor": step_out["cursor"]}
    )

    during_provider, during_gateway = probe[0], probe[1]

    # The interval is open and already committed while the provider call runs:
    # the open ran in its own short transaction before dispatch, so no row
    # lock can span the provider I/O the probe observes.
    assert during_provider["started"] is not None
    assert during_provider["deadline"] > during_provider["started"]
    assert during_provider["run_id"] == lane["claim"].run_id
    assert during_provider["fence"] == lane["claim"].fence
    assert during_provider["active_ms"] == 0

    # The same interval is still open and still uncharged during the sandbox
    # call: one owned interval wraps the whole attempt, charged only at close.
    assert during_gateway["started"] == during_provider["started"]
    assert during_gateway["deadline"] == during_provider["deadline"]
    assert during_gateway["active_ms"] == 0

    # After the committed attempt the interval has closed and charged once.
    with TestSessionLocal() as db:
        settled = _v6_active_state(db, lane["task_id"])
        ledger = _v6_ledger(db, lane["task_id"])
    assert (settled["started"], settled["deadline"]) == (None, None)
    assert (settled["run_id"], settled["fence"]) == (None, None)
    assert settled["active_ms"] >= 1

    # The wrapped dispatch still ran and settled its charges exactly once.
    assert ledger["rows"] == []
    from tests.test_task_allowances_v6 import _dispatch_consumed
    assert _dispatch_consumed(ledger["consumed"]) == {
        "steps": 1,
        "model_turns": 1,
        "tool_calls": 1,
    }
    assert ledger["consumed"]["active_ms"] >= 1
    with TestSessionLocal() as db:
        attempts = (
            db.query(TaskStepAttempt)
            .filter_by(task_id=lane["task_id"], step_id="analyze")
            .all()
        )
        assert db.get(TaskRecord, lane["task_id"]).status == "running"
    assert len(attempts) == 1
    assert attempts[0].status == "succeeded"


def test_v6_active_deadline_blocks_honestly(monkeypatch):
    import json

    from src.openship.providers.errors import RETRYABLE_ERROR_CODES, ProviderError
    from src.openship.runs.task_graph import build_task_graph
    from src.openship.runs.tasks.allowances import (
        DIMENSIONS,
        TaskBaseAllowance,
        allowance_row,
    )
    from tests.conftest import TestSessionLocal
    from tests.test_task_allowances_v6 import (
        _lane_invocation,
        _lane_model_turn,
        _lane_state,
        _v6_dispatch_lane,
        _v6_ledger,
    )

    lane = _v6_dispatch_lane(monkeypatch)
    base = TaskBaseAllowance()
    payload = {dimension: getattr(base, dimension) for dimension in DIMENSIONS}
    payload["active_ms"] = 0
    with TestSessionLocal() as db:
        row = allowance_row(db, lane["task_id"])
        row.base_json = json.dumps(payload, sort_keys=True)
        db.commit()
        before = (row.base_json, row.consumed_json, row.reserved_json)

    monkeypatch.setattr(
        "src.openship.runs.task_graph.run_model_turn",
        _lane_model_turn([], lane, crash=True),
    )
    graph = build_task_graph(
        None,
        gateway_factory=lambda: None,
        invocation_factory=lambda _state: _lane_invocation(lane),
    )
    with pytest.raises(ProviderError) as refused:
        graph.builder.nodes["step"].runnable.invoke(_lane_state(lane))

    assert refused.value.code == "budget_exceeded"
    assert refused.value.retryable is False
    assert RETRYABLE_ERROR_CODES == frozenset({"rate_limited", "provider_unavailable"})
    message = refused.value.safe_message
    assert "task allowance" in message and "active_ms" in message
    assert "cannot dispatch more work." in message

    # The refusal is honest: it names the task's own active-time authority, is
    # bounded, and charged nothing - the open refused before any reservation.
    with TestSessionLocal() as db:
        ledger = _v6_ledger(db, lane["task_id"])
        row = db.get(TaskAllowanceRecord, lane["task_id"])
    assert ledger["rows"] == []
    assert ledger["consumed"] == {}
    assert (row.base_json, row.consumed_json, row.reserved_json) == before


def test_v6_replay_after_crash_within_allowance(monkeypatch):
    from src.openship.providers.errors import ProviderError
    from src.openship.runs.task_graph import build_task_graph
    from src.openship.runs.tasks.allowances import (
        dispatch_reservation_key,
    )
    from src.openship.runs.tasks.models import TaskRecord, TaskStepAttempt
    from tests.conftest import TestSessionLocal
    from tests.test_task_allowances_v6 import (
        _dispatch_consumed,
        _lane_invocation,
        _lane_model_turn,
        _lane_state,
        _LaneGateway,
        _v6_dispatch_lane,
        _v6_ledger,
    )

    lane = _v6_dispatch_lane(monkeypatch)
    model_key = dispatch_reservation_key("analyze", 1, "model_turn")

    # The first pass crashes mid-provider: the attempt's interval was already
    # open, so the failed dispatch settles that charge exactly once.
    monkeypatch.setattr(
        "src.openship.runs.task_graph.run_model_turn",
        _lane_model_turn([], lane, crash=True),
    )
    graph = build_task_graph(
        None,
        gateway_factory=lambda: _LaneGateway(lane=lane, probe=[]),
        invocation_factory=lambda _state: _lane_invocation(lane),
    )
    state = _lane_state(lane)
    with pytest.raises(ProviderError):
        graph.builder.nodes["step"].runnable.invoke(state)

    with TestSessionLocal() as db:
        crashed = _v6_active_state(db, lane["task_id"])
        first = _v6_ledger(db, lane["task_id"])
    assert (crashed["started"], crashed["deadline"]) == (None, None)
    assert crashed["active_ms"] >= 1
    assert first["rows"] == [(model_key, {"steps": 1, "model_turns": 1})]
    assert _dispatch_consumed(first["consumed"]) == {}

    # The replay re-admits the same reservation key and dispatches exactly
    # once: no second model-turn tally, one committed attempt, and the
    # crash-charged interval stays inside the task's own active allowance.
    gateway = _LaneGateway(lane=lane, probe=[])
    monkeypatch.setattr(
        "src.openship.runs.task_graph.run_model_turn",
        _lane_model_turn([], lane),
    )
    graph = build_task_graph(
        None,
        gateway_factory=lambda: gateway,
        invocation_factory=lambda _state: _lane_invocation(lane),
    )
    state = _lane_state(lane)
    step_out = graph.builder.nodes["step"].runnable.invoke(state)
    graph.builder.nodes["dispatch"].runnable.invoke(
        {**state, "cursor": step_out["cursor"]}
    )

    with TestSessionLocal() as db:
        replayed = _v6_active_state(db, lane["task_id"])
        ledger = _v6_ledger(db, lane["task_id"])
        attempts = (
            db.query(TaskStepAttempt)
            .filter_by(task_id=lane["task_id"], step_id="analyze")
            .all()
        )
        task = db.get(TaskRecord, lane["task_id"])
    assert ledger["rows"] == []
    assert _dispatch_consumed(ledger["consumed"]) == {
        "steps": 1,
        "model_turns": 1,
        "tool_calls": 1,
    }
    assert (replayed["started"], replayed["deadline"]) == (None, None)
    assert replayed["active_ms"] >= 1
    assert task.status == "running"

    # The replay re-admitted the stable reservation key instead of adding a
    # second tally, and the single committed attempt is the only dispatch.
    assert len(attempts) == 1
    assert attempts[0].status == "succeeded"


def test_close_idempotent_after_settlement():
    task_id, recovery, one_charge, _started, _deadline = _sqlite_open_interval_then_dead_owner(
        timedelta(hours=1)
    )
    with TestSessionLocal() as db:
        close_active_interval(
            db, claim=recovery, task_id=task_id, now=datetime.now(UTC)
        )
        db.commit()
        assert db.get(TaskAllowanceRecord, task_id).active_ms == one_charge
        # Settling then closing charges nothing new - the settle is the last
        # charge the interval will ever carry, repeated closes are no-ops.
        close_active_interval(
            db, claim=recovery, task_id=task_id, now=datetime.now(UTC)
        )
        close_active_interval(
            db, claim=recovery, task_id=task_id, now=datetime.now(UTC)
        )
        db.commit()
        assert db.get(TaskAllowanceRecord, task_id).active_ms == one_charge
