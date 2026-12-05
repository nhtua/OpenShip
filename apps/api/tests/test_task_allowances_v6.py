import pytest

from src.openship.runs.tasks.allowances import (
    DIMENSIONS,
    HARD_CAP_CARRIER_KEY,
    AllowanceSnapshot,
    TaskBaseAllowance,
    WorkCharge,
    evaluate_allowance,
)


def test_initial_allowances_are_exact():
    base = TaskBaseAllowance()
    assert (
        base.steps,
        base.tool_calls,
        base.model_turns,
        base.generation_attempts,
        base.output_tokens,
    ) == (32, 64, 128, 256, 48_000)


def test_two_runs_cannot_bypass_task_limit():
    snapshot = AllowanceSnapshot(
        base=TaskBaseAllowance(),
        consumed={"tool_calls": 63},
        reserved={},
    )
    assert evaluate_allowance(snapshot, WorkCharge(tool_calls=1)).allowed
    assert not evaluate_allowance(snapshot, WorkCharge(tool_calls=2)).allowed


def test_reservation_replay_does_not_charge_twice():
    # The immutable reservation's accounting representation is replayed as the
    # same snapshot, rather than applied as a second increment.
    snapshot = AllowanceSnapshot(
        base=TaskBaseAllowance(),
        consumed={"tool_calls": 1},
        reserved={},
    )
    replay = evaluate_allowance(snapshot, WorkCharge(tool_calls=0))
    assert replay.allowed
    assert snapshot.consumed["tool_calls"] == 1


def test_allowances_distinguish_episode_task_and_hard_blockers():
    snapshot = AllowanceSnapshot(
        base=TaskBaseAllowance(),
        episode_limits={"tool_calls": 1},
    )
    assert evaluate_allowance(snapshot, WorkCharge(tool_calls=1)).allowed
    assert evaluate_allowance(
        AllowanceSnapshot(
            base=TaskBaseAllowance(),
            episode_used={"tool_calls": 1},
            episode_limits={"tool_calls": 1},
        ),
        WorkCharge(tool_calls=1),
    ).blocker == "episode"
    assert evaluate_allowance(
        AllowanceSnapshot(base=TaskBaseAllowance(), consumed={"tool_calls": 64}),
        WorkCharge(tool_calls=1),
    ).blocker == "task"
    assert evaluate_allowance(
        AllowanceSnapshot(
            base=TaskBaseAllowance(),
            consumed={"output_tokens": 48_000},
        ),
        WorkCharge(output_tokens=4001),
    ).blocker == "hard"


def test_request_output_hard_cap_is_4000():
    assert evaluate_allowance(
        AllowanceSnapshot(), WorkCharge(output_tokens=4000)
    ).allowed
    result = evaluate_allowance(
        AllowanceSnapshot(), WorkCharge(output_tokens=4001)
    )
    assert not result.allowed
    assert result.blocker == "hard"


@pytest.mark.parametrize(
    ("dimension", "limit"),
    [
        ("steps", 32),
        ("tool_calls", 64),
        ("model_turns", 128),
        ("generation_attempts", 256),
        ("output_tokens", 48_000),
        ("active_ms", 86_400_000),
    ],
)
def test_each_dimension_checks_task_boundary(dimension, limit):
    one = WorkCharge(**{dimension: 1})
    assert evaluate_allowance(
        AllowanceSnapshot(consumed={dimension: limit - 1}), one
    ).allowed
    assert evaluate_allowance(
        AllowanceSnapshot(consumed={dimension: limit}), one
    ).blocker == "task"
    assert evaluate_allowance(
        AllowanceSnapshot(consumed={dimension: limit - 1}),
        WorkCharge(**{dimension: 2}),
    ).blocker == "task"


def test_approved_continuation_count_multiplies_task_limit_only():
    snapshot = AllowanceSnapshot(
        base=TaskBaseAllowance(), count=2, consumed={"tool_calls": 127}
    )
    assert evaluate_allowance(snapshot, WorkCharge(tool_calls=1)).allowed
    assert evaluate_allowance(
        AllowanceSnapshot(
            base=TaskBaseAllowance(), count=2, consumed={"tool_calls": 128}
        ),
        WorkCharge(tool_calls=1),
    ).blocker == "task"


def test_hard_blocker_precedes_episode_and_task_blockers():
    snapshot = AllowanceSnapshot(
        consumed={"tool_calls": 64, "output_tokens": 48_000},
        episode_used={"tool_calls": 10},
        episode_limits={"tool_calls": 10},
    )
    result = evaluate_allowance(
        snapshot, WorkCharge(tool_calls=1, output_tokens=4001)
    )
    assert (result.blocker, result.dimension) == ("hard", "output_tokens")


@pytest.mark.parametrize("count", [0, -1, 2**63])
def test_invalid_or_overflowing_allowance_count_fails_closed(count):
    with pytest.raises(ValueError):
        evaluate_allowance(
            AllowanceSnapshot(count=count), WorkCharge(tool_calls=1)
        )


def test_task_base_times_approved_count_cannot_overflow_database_counter():
    with pytest.raises(ValueError, match="database bounds"):
        evaluate_allowance(
            AllowanceSnapshot(
                base=TaskBaseAllowance(output_tokens=2**62), count=2
            ),
            WorkCharge(),
        )


@pytest.mark.parametrize(
    ("dimension", "limit"),
    [
        ("steps", 32),
        ("tool_calls", 64),
        ("model_turns", 128),
        ("generation_attempts", 256),
        ("output_tokens", 48_000),
        ("active_ms", 86_400_000),
    ],
)
def test_execution_grant_grows_every_renewable_dimension_beyond_base(
    dimension, limit
):
    """D10: one grant buys one more base unit on EVERY renewable dimension.

    The pinned base stays pinned, the approved ``count`` stays one and the
    growth comes from the grant ledger, so no client counter and no base-as-
    hard-cap refusal can stop a continued task from charging its next unit.
    """
    base = TaskBaseAllowance()
    granted = {name: getattr(base, name) for name in DIMENSIONS}
    assert evaluate_allowance(
        AllowanceSnapshot(
            base=base, consumed={dimension: limit * 2 - 1}, granted=granted
        ),
        WorkCharge(**{dimension: 1}),
    ).allowed
    assert evaluate_allowance(
        AllowanceSnapshot(base=base, consumed={dimension: limit * 2}),
        WorkCharge(**{dimension: 1}),
    ).blocker == "task"


def test_task_blocker_precedes_episode_blocker_when_both_are_exhausted():
    snapshot = AllowanceSnapshot(
        consumed={"tool_calls": 64},
        episode_used={"tool_calls": 10},
        episode_limits={"tool_calls": 10},
    )
    result = evaluate_allowance(snapshot, WorkCharge(tool_calls=1))
    assert (result.blocker, result.dimension) == ("task", "tool_calls")


@pytest.mark.parametrize(
    "dimension",
    [
        "steps",
        "tool_calls",
        "model_turns",
        "generation_attempts",
        "output_tokens",
        "active_ms",
    ],
)
def test_each_dimension_checks_episode_boundary(dimension):
    snapshot = AllowanceSnapshot(
        episode_limits={dimension: 5},
        episode_used={dimension: 4},
    )
    assert evaluate_allowance(
        snapshot, WorkCharge(**{dimension: 1})
    ).allowed
    at_limit = AllowanceSnapshot(
        episode_limits={dimension: 5},
        episode_used={dimension: 5},
    )
    assert evaluate_allowance(
        at_limit, WorkCharge(**{dimension: 1})
    ).blocker == "episode"
    beyond = AllowanceSnapshot(
        episode_limits={dimension: 5},
        episode_used={dimension: 4},
    )
    assert evaluate_allowance(
        beyond, WorkCharge(**{dimension: 2})
    ).blocker == "episode"


# ---------------------------------------------------------------------------
# Production wiring: the v6 dispatch path charges the task ledger before its
# provider or sandbox call and settles it exactly once - completion in the
# dispatch node, published failure inside the Python report's own release
# transaction. These cases drive the compiled graph's own node bodies over a
# credential-free SQLite lane, and the provider and sandbox legs are probes
# that snapshot the ledger the moment they are called: an ordering claim here
# is a reading of the durable ledger while the call was still owed, never a
# narration of what the code says.


def _v6_dispatch_lane(monkeypatch, *, episode_limits=None, cycle_total_attempts=2, input_frontier=0):
    """One seeded v6 SQLite lane: pinned snapshot, saved plan, live cycle, lease.

    The lane is what a restarted worker sees: every authority the step and
    dispatch nodes read back comes from the records below, and nothing about
    today's installation is consulted once the snapshot is pinned.
    """
    import uuid
    from datetime import UTC, datetime, timedelta

    from src.openship.auth.models import User
    from src.openship.capabilities.catalog import list_capability_manifests
    from src.openship.capabilities.contracts import CapabilityRef
    from src.openship.capabilities.policy import read_effective_tool_policy
    from src.openship.chat.models import Conversation
    from src.openship.config import settings
    from src.openship.runs.models import Run, RunJob
    from src.openship.runs.queue import Claim
    from src.openship.runs.sessions.models import ConversationSession
    from src.openship.runs.tasks.contracts import TaskContext, TaskPlan, TaskStep
    from src.openship.runs.tasks.models import (
        TaskPlanRecord,
        TaskRecord,
        TaskRepairCycle,
    )
    from src.openship.runs.tasks.v6_contracts import (
        ConversationEpisodeLimits,
        ExecutionConfigV6,
    )
    from src.openship.sandboxes.profile_schema import catalog_digest
    from src.openship.workspace.models import Project
    from tests.conftest import TestSessionLocal
    from tests.test_task_profile_selection import _all_profiles, _catalog

    monkeypatch.setattr(settings, "tool_enabled_ids", "python_execute")
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    monkeypatch.setattr(settings, "sandbox_endpoint", "http://sandbox.test")
    monkeypatch.setattr(settings, "sandbox_deployment_id", "task-lane-deployment")
    sandbox_catalog = _catalog(_all_profiles())
    # Keep the installed catalog scoped to this test's monkeypatch lifetime so
    # sibling modules in the same shard do not inherit a non-empty mount.
    monkeypatch.setattr(
        "src.openship.sandboxes.profiles._runtime_catalog", sandbox_catalog
    )
    with TestSessionLocal() as db:
        suffix = uuid.uuid4().hex
        user = User(username=f"allow_{suffix}", email=f"allow_{suffix}@test", password_hash="x")
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name=suffix)
        db.add(project)
        db.flush()
        conversation = Conversation(user_id=user.id, project_id=project.id, title="allowance")
        db.add(conversation)
        db.flush()
        policy = read_effective_tool_policy(db)
        assert policy.state_available
        manifest = next(
            item for item in list_capability_manifests() if item.id == "python_execute"
        )
        python_ref = CapabilityRef(
            id=manifest.id,
            version=manifest.version,
            manifest_digest=manifest.manifest_digest,
        )
        plan = TaskPlan(
            revision=1,
            intent="Chart the supplied observations and report their averages.",
            steps=(
                TaskStep(
                    id="analyze",
                    intent="Chart the observations and report their averages.",
                    capability=python_ref,
                    completion_checks=("The chart and averages both exist.",),
                ),
            ),
            available_capabilities=(python_ref,),
            status="validated",
        )
        catalog = sandbox_catalog
        run = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            status="running",
            kind="chat",
            graph_version=6,
            fence=1,
            tool_policy_revision=policy.revision,
        )
        db.add(run)
        db.flush()
        lease = datetime.now(UTC) + timedelta(minutes=5)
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
        ceilings = {
            "max_plan_steps": 32,
            "max_tool_calls": 64,
            "max_model_turns": 128,
            "max_generation_attempts": 256,
            "max_output_tokens": 48_000,
        }
        ceilings.update(episode_limits or {})
        run.execution_configuration = ExecutionConfigV6(
            runtime_generation="v6-native-1",
            session_id=session.id,
            session_epoch=session.epoch,
            input_frontier=input_frontier,
            allowed_capabilities=(python_ref,),
            aws_read_catalog_digest="a" * 64,
            task_context=TaskContext(
                root_run_id=run.id,
                project_id=project.id,
                conversation_id=conversation.id,
                initiator_id=user.id,
                scope="conversation",
                mode="auto",
                graph_version=6,
                original_intent="Chart the supplied observations and report their averages.",
            ),
            profile_catalog=catalog,
            profile_catalog_digest=catalog_digest(catalog),
            episode_limits=ConversationEpisodeLimits(**ceilings),
        ).model_dump_json()
        db.add(RunJob(run_id=run.id, fence=1, owner_id="allowance-worker", lease_until=lease))
        task = TaskRecord(
            run_id=run.id,
            project_id=project.id,
            conversation_id=conversation.id,
            initiator_id=user.id,
            mode="auto",
            graph_version=6,
            current_revision=1,
            status="planned",
            digest=plan.digest,
        )
        db.add(task)
        db.flush()
        db.add(
            TaskPlanRecord(
                task_id=task.id,
                run_id=run.id,
                revision=1,
                digest=plan.digest,
                status="validated",
                plan_json=plan.model_dump_json(),
            )
        )
        db.add(
            TaskRepairCycle(
                task_id=task.id,
                ordinal=1,
                total_attempts=cycle_total_attempts,
                grant_id=None,
                status="active",
            )
        )
        db.commit()
        claim = Claim(
            run_id=run.id,
            fence=1,
            lease_until=lease,
            worker_id="allowance-worker",
            user_id=user.id,
        )
        execution = ExecutionConfigV6.model_validate_json(run.execution_configuration)
        return {
            "run_id": run.id,
            "project_id": project.id,
            "conversation_id": conversation.id,
            "user_id": user.id,
            "session_id": session.id,
            "task_id": task.id,
            "claim": claim,
            "execution": execution,
            "python_ref": python_ref,
            "policy_revision": policy.revision,
        }


def _allowance_json(value):
    import json

    return json.loads(value or "{}")


def _v6_ledger(db, task_id, run_id=None):
    """One reading of the durable ledger: settled counts, usage, open rows.

    The usage map holds the task-wide totals under their dimension names and
    each run's settled totals under a namespaced key, so the flat reading
    keeps only the dimension-keyed totals and the per-run reading is asked
    for explicitly.
    """
    from src.openship.runs.tasks.allowances import (
        DIMENSIONS,
        TaskAllowanceRecord,
        TaskWorkReservation,
        run_consumed,
    )

    row = db.get(TaskAllowanceRecord, task_id)
    rows = (
        db.query(TaskWorkReservation)
        .filter_by(task_id=task_id)
        .order_by(TaskWorkReservation.reservation_key)
        .all()
    )

    def _non_zero(value):
        return {
            dimension: amount
            for dimension, amount in _allowance_json(value).items()
            if amount
        }

    def _dimension_totals(value):
        return {
            dimension: amount
            for dimension, amount in _allowance_json(value).items()
            if dimension in DIMENSIONS and amount
        }

    usage = _allowance_json(row.usage_json) if row is not None else {}
    ledger = {
        "consumed": _non_zero(row.consumed_json) if row is not None else {},
        "reserved": _non_zero(row.reserved_json) if row is not None else {},
        "usage": _dimension_totals(row.usage_json) if row is not None else {},
        "run_usage": {
            key: value
            for key, value in usage.items()
            if key.startswith("run:")
        },
        "rows": [
            (item.reservation_key, _non_zero(item.charge_json))
            for item in rows
        ],
    }
    if run_id is not None:
        ledger["run_consumed"] = {
            dimension: amount
            for dimension, amount in run_consumed(usage, run_id).items()
            if amount
        }
    return ledger


def _dispatch_consumed(reading):
    """The dispatch dimensions of a consumed reading, excluding active time.

    Unit 12C's monotonic interval admission charges the active_ms dimension
    into the same consumed_json; the exactness claims of this file's
    dispatch tallies are stated against the dispatch dimensions, and the
    interval charge itself is owned by the active-time test module.
    """
    return {
        dimension: amount
        for dimension, amount in reading.items()
        if dimension != "active_ms"
    }


def _lane_model_turn(probe, lane, *, crash=False, prose=False):
    """An async model turn that snapshots the ledger before it answers.

    The snapshot happens while the provider is being called: a row that is
    missing here is a charge that would only have landed after dispatch,
    which is exactly the ordering this unit forbids.
    """

    from src.openship.providers.contracts import ProviderTurnResult, ToolCall
    from src.openship.providers.errors import ProviderError
    from tests.conftest import TestSessionLocal

    async def _run_model_turn(*_args, **_kwargs):
        with TestSessionLocal() as db:
            probe.append(_v6_ledger(db, lane["task_id"]))
        if crash:
            raise ProviderError(
                "provider_unavailable",
                safe_message="the model call died before it committed a turn.",
            )
        if prose:
            return ProviderTurnResult(
                text="The observations are charted and their averages are reported.",
                tool_calls=(),
                selected_profile_id="primary",
                finish_reason="stop",
            )
        return ProviderTurnResult(
            text="",
            tool_calls=(
                ToolCall(
                    provider_call_id="provider-analyze",
                    name="python_execute",
                    arguments={
                        "source": "pass\n",
                        "input_ids": {},
                        "parameters": {},
                        "output_media": {},
                    },
                ),
            ),
            selected_profile_id="primary",
            finish_reason="tool_calls",
        )

    return _run_model_turn


class _LaneGateway:
    """Real admission and a committed durable operation; the sandbox leg probes."""

    def __init__(self, *, lane, probe):
        self.lane = lane
        self.probe = probe
        self.operations = []

    async def _sandbox_leg(self, request):
        import json

        from src.openship.capabilities.contracts import (
            AuthorizationContext,
            PublishedToolResult,
            canonical_digest,
        )
        from src.openship.execution.admission import admit_operation
        from tests.conftest import TestSessionLocal

        with TestSessionLocal() as db:
            self.probe.append(_v6_ledger(db, self.lane["task_id"]))
        authority = AuthorizationContext(
            principal_id=self.lane["user_id"],
            project_id=self.lane["project_id"],
            conversation_id=self.lane["conversation_id"],
            action="execute_tool",
            target_id=str(self.lane["run_id"]),
        )
        with TestSessionLocal() as db:
            operation = admit_operation(
                db,
                request["claim"],
                authority,
                request["logical_call_id"],
                request["ref"],
                request["arguments"],
                request["inputs"],
                request.get("task_step_context"),
            )
            result = {"exit_code": 0, "outputs": [], "stdout": "lane result"}
            operation.status = "succeeded"
            operation.result_json = json.dumps(result)
            operation.result_digest = canonical_digest(result)
            operation.output_artifact_ids = "[]"
            published = PublishedToolResult(
                operation_id=operation.id,
                status="succeeded",
                result=result,
            )
            self.operations.append(operation.id)
            db.commit()
        return published

    async def execute_tool(self, **request):
        return await self._sandbox_leg(request)


def _lane_invocation(lane):
    """The worker's v6 invocation shape, built from this lane's claim."""
    import time
    from types import SimpleNamespace

    from src.openship.providers.attempts import DatabaseAttemptRecorder
    from src.openship.providers.contracts import RunLimits
    from src.openship.providers.control import InvocationControl
    from src.openship.providers.runner import authorize_current_profile
    from src.openship.runs.budget import RunBudget
    from tests.conftest import TestSessionLocal

    return SimpleNamespace(
        claim=lane["claim"],
        control=InvocationControl(
            deadline=time.monotonic() + 60, clock=time.monotonic, stop=lambda: False
        ),
        recorder=DatabaseAttemptRecorder(
            lambda: TestSessionLocal(),
            lane["run_id"],
            lane["claim"].fence,
            commit_each=True,
        ),
        budget=RunBudget(
            TestSessionLocal,
            lane["claim"],
            RunLimits(max_attempts=12, max_output_tokens=4_000),
            lane["execution"],
        ),
        session_factory=TestSessionLocal,
        authorize_profile=authorize_current_profile,
        context=None,
    )


def _lane_state(lane):
    """The serializable state the compiled graph hands its nodes."""
    from src.openship.providers.contracts import RunLimits, RunModelConfig
    from tests.test_agent_tool_loop import _tool_profile

    model_config = RunModelConfig(
        schema_version=1,
        primary=_tool_profile(),
        limits=RunLimits(max_output_tokens=4_000, max_attempts=6),
        binding_origin="submission",
    )
    return {
        "run_id": str(lane["run_id"]),
        "conversation_id": str(lane["conversation_id"]),
        "execution_configuration": lane["execution"].model_dump_json(),
        "model_configuration": model_config.model_dump_json(),
        "tool_policy_revision": lane["policy_revision"],
    }


def test_first_use_pins_no_operator_hard_cap(monkeypatch):
    """D10: the pinned base is not an operator cap, so first use pins none.

    The versioned carrier stays in the base column so the ledger can hold a
    durable cap at all, but an installation that pins none reports none: nothing
    the first use wrote can later masquerade as a ceiling on continuation.
    """
    import json

    from src.openship.runs.tasks.allowances import allowance_row, carried_hard_caps
    from tests.conftest import TestSessionLocal

    lane = _v6_dispatch_lane(monkeypatch)
    with TestSessionLocal() as db:
        row = allowance_row(db, lane["task_id"])
        assert carried_hard_caps(row) == {}
        assert json.loads(row.base_json)[HARD_CAP_CARRIER_KEY] == {}
        db.commit()


def test_execution_grant_admits_work_beyond_the_pinned_base(monkeypatch):
    """D10: the charge path reads the grant ledger, so the base is not a cap."""
    import json
    import uuid
    from datetime import UTC, datetime

    from src.openship.runs.tasks.allowances import allowance_row, reserve_task_work
    from src.openship.runs.tasks.models import TaskDecisionRecord, TaskGrantRecord
    from tests.conftest import TestSessionLocal

    lane = _v6_dispatch_lane(monkeypatch)
    with TestSessionLocal() as db:
        row = allowance_row(db, lane["task_id"])
        row.consumed_json = json.dumps({"tool_calls": 64}, sort_keys=True)
        db.commit()

    # Without a grant the settled work already spent the pinned base, so the
    # next unit of work refuses against the task ledger.
    with (
        pytest.raises(ValueError, match="task_allowance_exhausted:tool_calls"),
        TestSessionLocal() as db,
    ):
        reserve_task_work(
            db,
            claim=lane["claim"],
            task_id=lane["task_id"],
            reservation_key="ungranted-continuation",
            charge=WorkCharge(tool_calls=1),
        )

    # One approved execution grant buys one more base unit, so the SAME work
    # is admitted and the base never behaves as a hard cap.
    with TestSessionLocal() as db:
        decision = TaskDecisionRecord(
            task_id=lane["task_id"],
            run_id=lane["run_id"],
            request_id=uuid.uuid4(),
            kind="execution_continuation",
            plan_revision=1,
            expected_digest="0" * 64,
            state="confirmed",
            request_json="{}",
            expires_at=datetime.now(UTC),
            schema_version=2,
        )
        db.add(decision)
        db.flush()
        db.add(
            TaskGrantRecord(
                task_id=lane["task_id"],
                origin_run_id=lane["run_id"],
                decision_id=decision.id,
                kind="execution_continuation",
                increments_json=json.dumps({"tool_calls": 64}, sort_keys=True),
                allowance_revision=2,
                state="open",
            )
        )
        db.commit()
        reservation = reserve_task_work(
            db,
            claim=lane["claim"],
            task_id=lane["task_id"],
            reservation_key="granted-continuation",
            charge=WorkCharge(tool_calls=1),
        )
        db.commit()
    assert reservation.charges == {
        dimension: 1 if dimension == "tool_calls" else 0 for dimension in DIMENSIONS
    }


def test_persisted_count_beyond_the_approved_grants_refuses(monkeypatch):
    """D10 keeps the anti-tamper guard: a raised count needs grants behind it."""
    from src.openship.runs.tasks.allowances import allowance_row, reserve_task_work
    from tests.conftest import TestSessionLocal

    lane = _v6_dispatch_lane(monkeypatch)
    with TestSessionLocal() as db:
        row = allowance_row(db, lane["task_id"])
        row.count = 2
        db.commit()
    with (
        pytest.raises(ValueError, match="continuation grant authority"),
        TestSessionLocal() as db,
    ):
        reserve_task_work(
            db,
            claim=lane["claim"],
            task_id=lane["task_id"],
            reservation_key="unapproved-continuation",
            charge=WorkCharge(tool_calls=1),
        )


def test_v6_step_charge_before_dispatch(monkeypatch):
    from src.openship.runs.task_graph import build_task_graph
    from src.openship.runs.tasks.allowances import (
        dispatch_reservation_key,
    )
    from src.openship.runs.tasks.models import TaskRecord, TaskStepAttempt
    from src.openship.runs.tasks.state import read_progress
    from src.openship.runs.tasks.task_context import current_task_context
    from tests.conftest import TestSessionLocal

    lane = _v6_dispatch_lane(monkeypatch)
    probe = []
    monkeypatch.setattr(
        "src.openship.runs.task_graph.run_model_turn",
        _lane_model_turn(probe, lane),
    )
    gateway = _LaneGateway(lane=lane, probe=probe)
    graph = build_task_graph(
        None,
        gateway_factory=lambda: gateway,
        invocation_factory=lambda _state: _lane_invocation(lane),
    )
    state = _lane_state(lane)
    step_out = graph.builder.nodes["step"].runnable.invoke(state)
    dispatch_out = graph.builder.nodes["dispatch"].runnable.invoke(
        {**state, "cursor": step_out["cursor"]}
    )

    model_key = dispatch_reservation_key("analyze", 1, "model_turn")
    tool_key = dispatch_reservation_key("analyze", 1, "tool_call")

    # At the provider call the step's model-turn charge is already a
    # committed row while nothing is settled; at the sandbox call the
    # tool-call charge has joined it. Both were owed before the call that
    # may run work, and neither ledger probe follows any I/O.
    assert len(probe) == 2
    assert probe[0]["rows"] == [(model_key, {"steps": 1, "model_turns": 1})]
    assert probe[0]["consumed"] == {}
    assert probe[1]["rows"] == [
        (model_key, {"steps": 1, "model_turns": 1}),
        (tool_key, {"tool_calls": 1}),
    ]
    assert probe[1]["consumed"] == {}

    # The committed attempt outcome settles both charges exactly once.
    with TestSessionLocal() as db:
        settled = _v6_ledger(db, lane["task_id"])
    assert settled["rows"] == []
    assert _dispatch_consumed(settled["consumed"]) == {
        "steps": 1,
        "model_turns": 1,
        "tool_calls": 1,
    }
    assert settled["usage"] == {"steps": 1, "model_turns": 1, "tool_calls": 1}

    # The step work really dispatched and recorded: the ordering claim is
    # about the real path, not about a lane that stopped early.
    with TestSessionLocal() as db:
        attempts = (
            db.query(TaskStepAttempt)
            .filter_by(task_id=lane["task_id"], step_id="analyze")
            .all()
        )
        task = db.get(TaskRecord, lane["task_id"])
    assert len(attempts) == 1
    assert attempts[0].status == "succeeded"
    assert str(attempts[0].operation_id) == str(gateway.operations[0])
    assert task.status == "running", "one committed attempt is not a completed task"

    with TestSessionLocal() as db:
        context = current_task_context(db, run_id=lane["run_id"])
        progress = read_progress(db, run_id=lane["run_id"], context=context)
    assert progress.status == "running"
    assert dispatch_out["cursor"]["step_index"] == 1
    assert step_out["cursor"]["attempt"] == 1


def test_v6_replay_reuses_reservation_no_double_charge(monkeypatch):
    import json

    from src.openship.providers.errors import ProviderError
    from src.openship.runs.task_graph import build_task_graph
    from src.openship.runs.tasks.allowances import (
        dispatch_reservation_key,
    )
    from src.openship.runs.tasks.models import TaskRecord
    from tests.conftest import TestSessionLocal

    lane = _v6_dispatch_lane(monkeypatch)
    probe = []
    gateway = _LaneGateway(lane=lane, probe=probe)
    graph = build_task_graph(
        None,
        gateway_factory=lambda: gateway,
        invocation_factory=lambda _state: _lane_invocation(lane),
    )
    state = _lane_state(lane)

    # Crash between the committed charge and the committed turn: the charge
    # stays durable so the replayed worker cannot forget the work it paid for.
    monkeypatch.setattr(
        "src.openship.runs.task_graph.run_model_turn",
        _lane_model_turn(probe, lane, crash=True),
    )
    with pytest.raises(ProviderError):
        graph.builder.nodes["step"].runnable.invoke(state)
    model_key = dispatch_reservation_key("analyze", 1, "model_turn")
    with TestSessionLocal() as db:
        crashed = _v6_ledger(db, lane["task_id"])
    assert crashed["rows"] == [(model_key, {"steps": 1, "model_turns": 1})]
    assert _dispatch_consumed(crashed["consumed"]) == {}

    # The replayed worker re-enters the step node for the same attempt
    # ordinal: the same key re-admits the same charge (a replay), and the
    # ledger still carries exactly one charge for the attempt.
    monkeypatch.setattr(
        "src.openship.runs.task_graph.run_model_turn",
        _lane_model_turn(probe, lane),
    )
    step_out = graph.builder.nodes["step"].runnable.invoke(state)
    assert probe[1]["rows"] == [
        (model_key, {"steps": 1, "model_turns": 1})
    ], "the replay saw the original charge, not a second one"
    graph.builder.nodes["dispatch"].runnable.invoke(
        {**state, "cursor": step_out["cursor"]}
    )
    tool_key = dispatch_reservation_key("analyze", 1, "tool_call")
    assert probe[2]["rows"] == [
        (model_key, {"steps": 1, "model_turns": 1}),
        (tool_key, {"tool_calls": 1}),
    ]

    with TestSessionLocal() as db:
        settled = _v6_ledger(db, lane["task_id"])
    assert settled["rows"] == []
    assert _dispatch_consumed(settled["consumed"]) == {
        "steps": 1,
        "model_turns": 1,
        "tool_calls": 1,
    }, "the replay charged one attempt, never two"
    assert settled["usage"] == {"steps": 1, "model_turns": 1, "tool_calls": 1}

    with TestSessionLocal() as db:
        task = db.get(TaskRecord, lane["task_id"])
        bindings = json.loads(task.call_bindings_json)
    assert [item["logical_call_id"] for item in bindings] == [
        "model:0:call:0"
    ], "one logical call survives the crash and its replay"
    assert step_out["cursor"]["attempt"] == 1


def test_v6_prose_turn_settles_its_own_charge(monkeypatch):
    """A step that answers in prose settles the model turn it really spent.

    No dispatch follows a prose answer, so the graph owns that turn's release:
    the charge is not left reserved forever, and it is not counted twice.
    """
    from src.openship.runs.task_graph import build_task_graph
    from src.openship.runs.tasks.allowances import dispatch_reservation_key
    from tests.conftest import TestSessionLocal

    lane = _v6_dispatch_lane(monkeypatch)
    probe = []
    monkeypatch.setattr(
        "src.openship.runs.task_graph.run_model_turn",
        _lane_model_turn(probe, lane, prose=True),
    )
    gateway = _LaneGateway(lane=lane, probe=probe)
    graph = build_task_graph(
        None,
        gateway_factory=lambda: gateway,
        invocation_factory=lambda _state: _lane_invocation(lane),
    )
    step_out = graph.builder.nodes["step"].runnable.invoke(_lane_state(lane))

    assert step_out["cursor"]["stopped"] == "no_tool_call"
    assert gateway.operations == [], "a prose answer dispatches no tool"
    # The turn was charged before the provider call...
    assert probe[0]["rows"] == [
        (dispatch_reservation_key("analyze", 1, "model_turn"), {"steps": 1, "model_turns": 1})
    ]
    assert probe[0]["consumed"] == {}
    # ...and the graph released it once the turn was over.
    with TestSessionLocal() as db:
        settled = _v6_ledger(db, lane["task_id"])
    assert settled["rows"] == []
    assert _dispatch_consumed(settled["consumed"]) == {"steps": 1, "model_turns": 1}
    assert settled["usage"] == {"steps": 1, "model_turns": 1}


def test_v6_episode_ceiling_counts_settled_work(monkeypatch):
    """An episode's ceiling is lifetime work, not only work still reserved.

    The episode limits belong to one run. Work this run already settled is
    released from the reservation ledger, but it still spent the episode's
    allowance: the next charge in the same run has to be refused honestly
    instead of quietly starting a fresh episode budget.
    """
    from src.openship.providers.errors import ProviderError
    from src.openship.runs.models import Run
    from src.openship.runs.task_graph import build_task_graph
    from src.openship.runs.tasks.allowances import (
        WorkCharge,
        charge_dispatch_reservation,
        settle_dispatch_reservations,
    )
    from src.openship.runs.tasks.models import TaskRecord
    from tests.conftest import TestSessionLocal

    lane = _v6_dispatch_lane(monkeypatch, episode_limits={"max_model_turns": 1})

    # One model turn inside the episode's ceiling, charged and settled: the
    # reservation is released, the work is spent.
    with TestSessionLocal() as db:
        charge_dispatch_reservation(
            db,
            claim=lane["claim"],
            task_id=lane["task_id"],
            step_id="scratch00",
            attempt_ordinal=1,
            phase="model_turn",
            charge=WorkCharge(model_turns=1),
        )
        db.commit()
    with TestSessionLocal() as db:
        released = settle_dispatch_reservations(
            db,
            claim=lane["claim"],
            task_id=lane["task_id"],
            step_id="scratch00",
            attempt_ordinal=1,
        )
        db.commit()
    assert {
        dimension: amount for dimension, amount in released.items() if amount
    } == {"model_turns": 1}
    with TestSessionLocal() as db:
        spent = _v6_ledger(db, lane["task_id"], lane["run_id"])
    assert spent["rows"] == [], "the settled reservation was released"
    assert spent["run_consumed"] == {"model_turns": 1}, (
        "the run's settled work is still counted against its episode"
    )

    # The next model turn in the same run is over that episode's ceiling.
    probe = []
    monkeypatch.setattr(
        "src.openship.runs.task_graph.run_model_turn",
        _lane_model_turn(probe, lane),
    )
    gateway = _LaneGateway(lane=lane, probe=probe)
    graph = build_task_graph(
        None,
        gateway_factory=lambda: gateway,
        invocation_factory=lambda _state: _lane_invocation(lane),
    )
    with pytest.raises(ProviderError) as refused:
        graph.builder.nodes["step"].runnable.invoke(_lane_state(lane))
    assert refused.value.code == "budget_exceeded"
    assert "episode allowance" in refused.value.safe_message
    assert "model_turns" in refused.value.safe_message

    # The refusal is honest: nothing dispatched, no row left behind for the
    # refused attempt, and the task is neither complete nor successful.
    assert gateway.operations == []
    assert probe == [], "the provider was never called for a refused turn"
    with TestSessionLocal() as db:
        rows = _v6_ledger(db, lane["task_id"], lane["run_id"])
        task = db.get(TaskRecord, lane["task_id"])
        run = db.get(Run, lane["run_id"])
    assert rows["rows"] == []
    assert _dispatch_consumed(rows["consumed"]) == {"model_turns": 1}
    assert task.status == "planned"
    assert run.status == "running"


def test_v6_refused_dispatch_settles_the_model_turn_once(monkeypatch):
    """A refused tool call releases the model turn the attempt already paid for.

    The attempt is over when the tool call is refused, so the turn's
    reservation is released once beside the refusal - never twice, even when
    the published-failure site settles the same attempt afterwards - and a
    replay of the attempt cannot charge the same turn again.
    """
    from src.openship.providers.errors import ProviderError
    from src.openship.runs.models import Run
    from src.openship.runs.task_graph import build_task_graph
    from src.openship.runs.tasks.allowances import (
        WorkCharge,
        charge_dispatch_reservation,
        settle_dispatch_reservations,
    )
    from src.openship.runs.tasks.models import TaskRecord
    from tests.conftest import TestSessionLocal

    lane = _v6_dispatch_lane(monkeypatch, episode_limits={"max_tool_calls": 1})

    # The episode's one tool call is spent by earlier work.
    with TestSessionLocal() as db:
        charge_dispatch_reservation(
            db,
            claim=lane["claim"],
            task_id=lane["task_id"],
            step_id="scratch00",
            attempt_ordinal=1,
            phase="tool_call",
            charge=WorkCharge(tool_calls=1),
        )
        db.commit()
    with TestSessionLocal() as db:
        settle_dispatch_reservations(
            db,
            claim=lane["claim"],
            task_id=lane["task_id"],
            step_id="scratch00",
            attempt_ordinal=1,
        )
        db.commit()

    probe = []
    monkeypatch.setattr(
        "src.openship.runs.task_graph.run_model_turn",
        _lane_model_turn(probe, lane),
    )
    gateway = _LaneGateway(lane=lane, probe=probe)
    graph = build_task_graph(
        None,
        gateway_factory=lambda: gateway,
        invocation_factory=lambda _state: _lane_invocation(lane),
    )
    state = _lane_state(lane)
    step_out = graph.builder.nodes["step"].runnable.invoke(state)
    with pytest.raises(ProviderError) as refused:
        graph.builder.nodes["dispatch"].runnable.invoke(
            {**state, "cursor": step_out["cursor"]}
        )
    assert refused.value.code == "budget_exceeded"
    assert "episode allowance" in refused.value.safe_message
    assert gateway.operations == [], "a refused tool call dispatches nothing"

    # The model turn the attempt paid for was released exactly once: no open
    # reservation is left, and the settled usage counts it once.
    with TestSessionLocal() as db:
        settled = _v6_ledger(db, lane["task_id"], lane["run_id"])
    assert settled["rows"] == []
    assert _dispatch_consumed(settled["consumed"]) == {
        "steps": 1,
        "model_turns": 1,
        "tool_calls": 1,
    }
    assert settled["usage"] == {"steps": 1, "model_turns": 1, "tool_calls": 1}
    assert settled["run_consumed"] == {
        "steps": 1,
        "model_turns": 1,
        "tool_calls": 1,
    }

    # The failure-path site settles the same attempt as well: it finds no
    # reservation left, so the charge is not released a second time.
    with TestSessionLocal() as db:
        again = settle_dispatch_reservations(
            db,
            claim=lane["claim"],
            task_id=lane["task_id"],
            step_id="analyze",
            attempt_ordinal=1,
        )
        db.commit()
    assert again == {}
    with TestSessionLocal() as db:
        twice = _v6_ledger(db, lane["task_id"], lane["run_id"])
    assert twice["consumed"] == settled["consumed"]
    assert twice["usage"] == settled["usage"]
    assert twice["run_consumed"] == settled["run_consumed"]

    # A replay of the same attempt cannot charge the settled turn again: the
    # step's call binding is durable, so the step parks instead of charging.
    replay_out = graph.builder.nodes["step"].runnable.invoke(state)
    assert replay_out["cursor"]["stopped"] == "dispatch_uncertain"
    with TestSessionLocal() as db:
        replayed = _v6_ledger(db, lane["task_id"], lane["run_id"])
        task = db.get(TaskRecord, lane["task_id"])
        run = db.get(Run, lane["run_id"])
    assert replayed["rows"] == []
    assert replayed["consumed"] == settled["consumed"]
    assert task.status == "planned"
    assert run.status == "running"


def test_v6_known_exception_journey_settles_once_and_keeps_repair_allowed(
    monkeypatch,
):
    """One v6 attempt through the known-failure journey settles exactly once.

    The accepted failure mirrors the closed evidence-chain journey
    ``test_checkpoint_c_python_exception_journey_publishes_typed_evidence``:
    the model emits the tool call, the gateway leg raises ``KeyError``, and
    the step publishes a failed attempt. The whole attempt must then pay for
    itself exactly once: the charge-before-dispatch invariant holds before
    the call, the finally-style settlement plus interval close release the
    attempt once, a second settlement site is a no-op, and the task
    allowance stays available so Task 14's bounded repair retry may still
    dispatch - no continuations beyond that bounded repair are granted.
    """
    from src.openship.providers.errors import ProviderError
    from src.openship.runs.task_graph import build_task_graph
    from src.openship.runs.tasks.allowances import (
        TaskAllowanceRecord,
        WorkCharge,
        charge_dispatch_reservation,
        settle_dispatch_reservations,
    )
    from src.openship.runs.tasks.models import TaskStepAttempt
    from tests.conftest import TestSessionLocal

    lane = _v6_dispatch_lane(monkeypatch)

    probe = []
    monkeypatch.setattr(
        "src.openship.runs.task_graph.run_model_turn",
        _lane_model_turn(probe, lane),
    )
    gateway = _LaneGateway(lane=lane, probe=probe)

    async def _failing_sandbox_leg(request):
        # The E4 journey fixture: a known Python exception (KeyError) from
        # the maintained tool leg, not an infrastructure outage.
        raise KeyError("temperature")

    monkeypatch.setattr(_LaneGateway, "_sandbox_leg", _failing_sandbox_leg)
    graph = build_task_graph(
        None,
        gateway_factory=lambda: gateway,
        invocation_factory=lambda _lane: _lane_invocation(lane),
    )
    state = _lane_state(lane)
    step_out = graph.builder.nodes["step"].runnable.invoke(state)
    with pytest.raises(ProviderError) as refused:
        graph.builder.nodes["dispatch"].runnable.invoke(
            {**state, "cursor": step_out["cursor"]}
        )
    assert refused.value.code == "execution_interrupted", (
        "the known gateway failure fails the step honestly: an interrupted "
        "dispatch, never an assumed allowance exhaustion"
    )

    with TestSessionLocal() as db:
        after_failure = _v6_ledger(db, lane["task_id"], lane["run_id"])
        attempts = (
            db.query(TaskStepAttempt)
            .filter_by(task_id=lane["task_id"])
            .all()
        )

    # The interrupted dispatch is honest: the model turn charged before the
    # provider call, the gateway failure ends the node, and the node's own
    # finally settlement releases the attempt's charges exactly once beside
    # the interval close - reserved rows never survive past the attempt that
    # ended - while nothing committed an attempt RESULT (a reserved call with
    # no committed outcome is uncertainty, not a fabricated failure).
    assert probe[0]["rows"] == [
        ("step:analyze:attempt:1:model_turn", {"steps": 1, "model_turns": 1})
    ]
    assert probe[0]["consumed"] == {}
    assert after_failure["rows"] == []
    assert _dispatch_consumed(after_failure["consumed"]) == {
        "steps": 1,
        "model_turns": 1,
        "tool_calls": 1,
    }
    assert _dispatch_consumed(after_failure["usage"]) == {
        "steps": 1,
        "model_turns": 1,
        "tool_calls": 1,
    }
    assert attempts == [], (
        "the interrupted call committed no attempt result: the failure is "
        "durable as settled reserved work, never as a fabricated outcome"
    )

    # Settlement still releases exactly once: the moved site inside the node
    # already released both reservation rows, so this replaying site (the
    # same call a worker makes after the interrupted attempt) is a no-op.
    with TestSessionLocal() as db:
        released = settle_dispatch_reservations(
            db,
            claim=lane["claim"],
            task_id=lane["task_id"],
            step_id="analyze",
            attempt_ordinal=1,
        )
        db.commit()
    assert released == {}, "the settlement site is the row: no row, no release"
    with TestSessionLocal() as db:
        settled = _v6_ledger(db, lane["task_id"], lane["run_id"])
    assert settled["rows"] == []
    assert _dispatch_consumed(settled["consumed"]) == {
        "steps": 1,
        "model_turns": 1,
        "tool_calls": 1,
    }
    assert settled["usage"] == {
        "steps": 1,
        "model_turns": 1,
        "tool_calls": 1,
    }

    # The second settlement site finds no row and is a no-op: together the
    # sites release each charge exactly once, never twice.
    with TestSessionLocal() as db:
        second = settle_dispatch_reservations(
            db,
            claim=lane["claim"],
            task_id=lane["task_id"],
            step_id="analyze",
            attempt_ordinal=1,
        )
        db.commit()
    assert second == {}
    with TestSessionLocal() as db:
        after_second_site = _v6_ledger(db, lane["task_id"], lane["run_id"])
    assert after_second_site["consumed"] == settled["consumed"]
    assert after_second_site["usage"] == settled["usage"]

    # Task 14's precondition: the interrupted call committed nothing, so
    # the reserved charges survive and one bounded repair dispatch (attempt
    # 2 of the same step) is admitted as new work.
    with TestSessionLocal() as db:
        repair = charge_dispatch_reservation(
            db,
            claim=lane["claim"],
            task_id=lane["task_id"],
            step_id="analyze",
            attempt_ordinal=2,
            phase="model_turn",
            charge=WorkCharge(steps=1, model_turns=1),
        )
        db.commit()
    assert not repair.replayed, "the bounded repair dispatch is admitted"
    with TestSessionLocal() as db:
        row = db.get(TaskAllowanceRecord, lane["task_id"])
        repair_state = _v6_ledger(db, lane["task_id"])
    assert row.count == 1, "no continuation grant is implied by the failure"
    assert repair_state["rows"] == [
        ("step:analyze:attempt:2:model_turn", {"model_turns": 1, "steps": 1})
    ], "only the one bounded repair reservation is open"
    assert repair_state["consumed"] == after_second_site["consumed"], (
        "admitting the bounded repair opens a reservation without consuming "
        "it: the interrupted attempt leaks no extra tally and grants no "
        "continuation"
    )


def test_v6_exhausted_allowance_refuses_honestly(monkeypatch):
    from src.openship.providers.errors import ProviderError
    from src.openship.runs.models import Run
    from src.openship.runs.task_graph import build_task_graph
    from src.openship.runs.tasks.allowances import (
        TaskBaseAllowance,
        WorkCharge,
        charge_dispatch_reservation,
        dispatch_reservation_key,
    )
    from src.openship.runs.tasks.models import TaskDecisionRecord, TaskRecord
    from src.openship.runs.tasks.state import read_progress
    from src.openship.runs.tasks.task_context import current_task_context
    from tests.conftest import TestSessionLocal

    lane = _v6_dispatch_lane(monkeypatch)
    base = TaskBaseAllowance()

    # Honest work consumes the task-wide step allowance up to its ceiling:
    # one reserved charge per scratch step, charged by the production helper.
    with TestSessionLocal() as db:
        for scratch in range(base.steps):
            charge_dispatch_reservation(
                db,
                claim=lane["claim"],
                task_id=lane["task_id"],
                step_id=f"scratch{scratch:02d}",
                attempt_ordinal=1,
                phase="model_turn",
                charge=WorkCharge(steps=1),
            )
        db.commit()
    with TestSessionLocal() as db:
        spent = _v6_ledger(db, lane["task_id"])
    assert spent["reserved"] == {"steps": base.steps}, (
        "the task's own step ceiling is spent"
    )
    assert _dispatch_consumed(spent["consumed"]) == {}

    probe = []
    monkeypatch.setattr(
        "src.openship.runs.task_graph.run_model_turn",
        _lane_model_turn(probe, lane),
    )
    gateway = _LaneGateway(lane=lane, probe=probe)
    graph = build_task_graph(
        None,
        gateway_factory=lambda: gateway,
        invocation_factory=lambda _state: _lane_invocation(lane),
    )
    with pytest.raises(ProviderError) as refused:
        graph.builder.nodes["step"].runnable.invoke(_lane_state(lane))
    assert refused.value.code == "budget_exceeded"
    assert "task allowance" in refused.value.safe_message
    assert "steps" in refused.value.safe_message

    # The refusal is honest at every surface: nothing dispatched, no durable
    # status moved toward complete, and the step's own charge left no partial
    # row behind - the scratch reservations stay owed work, not lost tallies.
    assert gateway.operations == []
    with TestSessionLocal() as db:
        scratch_keys = {
            f"step:scratch{scratch:02d}:attempt:1:model_turn"
            for scratch in range(base.steps)
        }
        rows = _v6_ledger(db, lane["task_id"])
        task = db.get(TaskRecord, lane["task_id"])
        run = db.get(Run, lane["run_id"])
    assert {key for key, _charge in rows["rows"]} == scratch_keys
    assert _dispatch_consumed(rows["consumed"]) == {}
    assert task.status == "planned"
    assert run.status == "running"
    assert dispatch_reservation_key("analyze", 1, "model_turn") not in {
        key for key, _charge in rows["rows"]
    }

    # The refusal is a blocker, never a fabricated uncertainty: no durable
    # decision was parked, no work was admitted, and the task is still the
    # task the person asked for.
    with TestSessionLocal() as db:
        context = current_task_context(db, run_id=lane["run_id"])
        progress = read_progress(db, run_id=lane["run_id"], context=context)
        decisions = db.query(TaskDecisionRecord).filter_by(run_id=lane["run_id"]).all()
    assert progress.status == "planned"
    assert decisions == [], "an exhausted allowance never parks a recovery choice"

    # The episode ceiling is a different blocker and says so honestly: its
    # own safe message names the episode allowance, never the task ceiling.
    episode_lane = _v6_dispatch_lane(
        monkeypatch, episode_limits={"max_model_turns": 1}
    )
    with TestSessionLocal() as db:
        charge_dispatch_reservation(
            db,
            claim=episode_lane["claim"],
            task_id=episode_lane["task_id"],
            step_id="scratch00",
            attempt_ordinal=1,
            phase="model_turn",
            charge=WorkCharge(model_turns=1),
        )
        db.commit()
        with pytest.raises(ValueError) as blocked:
            charge_dispatch_reservation(
                db,
                claim=episode_lane["claim"],
                task_id=episode_lane["task_id"],
                step_id="scratch01",
                attempt_ordinal=1,
                phase="model_turn",
                charge=WorkCharge(model_turns=1),
            )
    assert str(blocked.value) == "episode_allowance_exhausted:model_turns"
    episode_gateway = _LaneGateway(lane=episode_lane, probe=[])
    episode_graph = build_task_graph(
        None,
        gateway_factory=lambda: episode_gateway,
        invocation_factory=lambda _state: _lane_invocation(episode_lane),
    )
    with pytest.raises(ProviderError) as episode_refusal:
        episode_graph.builder.nodes["step"].runnable.invoke(
            _lane_state(episode_lane)
        )
    assert episode_refusal.value.code == "budget_exceeded"
    assert "episode allowance" in episode_refusal.value.safe_message
    assert (
        episode_refusal.value.safe_message != refused.value.safe_message
    ), "each blocker names the authority that ran out"
    assert episode_gateway.operations == []


@pytest.mark.asyncio
async def test_v6_failure_settlement_releases_once(monkeypatch, tmp_path):

    import httpx

    from src.openship.execution.gateway import ToolGateway
    from src.openship.execution.models import ToolOperation
    from src.openship.providers.control import InvocationControl
    from src.openship.runs.tasks.allowances import (
        WorkCharge,
        charge_dispatch_reservation,
        dispatch_reservation_key,
        settle_dispatch_reservations,
    )
    from src.openship.runs.tasks.models import TaskStepAttempt
    from tests.test_python_failed_publication import (
        _V6_FAILURE_SOURCE,
        _v6_failure_stream,
    )
    from tests.test_python_source_versions import (
        _v6_python_lane,
        _v6_route_arguments,
        _v6_task_step_context,
    )

    lane, provider, task, python_ref, input_ref = _v6_python_lane(monkeypatch, tmp_path)
    try:
        invocation_context = lane.context()
        # The step attempt pays both dispatch charges first - the same keys
        # the graph's step and dispatch nodes would have committed before
        # their calls.
        charge_dispatch_reservation(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            step_id="analysis",
            attempt_ordinal=1,
            phase="model_turn",
            charge=WorkCharge(steps=1, model_turns=1),
        )
        lane.db.commit()
        charge_dispatch_reservation(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            step_id="analysis",
            attempt_ordinal=1,
            phase="tool_call",
            charge=WorkCharge(tool_calls=1),
        )
        lane.db.commit()
        with lane.db as ledger:
            open_rows = _v6_ledger(ledger, task.id)
        assert open_rows["rows"] == [
            (
                dispatch_reservation_key("analysis", 1, phase),
                {"steps": 1, "model_turns": 1}
                if phase == "model_turn"
                else {"tool_calls": 1},
            )
            for phase in ("model_turn", "tool_call")
        ]
        assert open_rows["consumed"] == {}

        provider.command_response = lambda _body: httpx.Response(
            200, content=_v6_failure_stream()
        )
        published = await ToolGateway(lane.session_factory).execute_tool(
            claim=lane.claim,
            context=invocation_context,
            logical_call_id="model:1:call:1",
            ref=python_ref,
            arguments=_v6_route_arguments(input_ref, _V6_FAILURE_SOURCE),
            inputs=(),
            task_step_context=_v6_task_step_context(task),
            control=InvocationControl(),
        )
        assert published.status == "failed", published.error
        assert published.error.code == "python_exception"

        # The published-failure settlement inside the report's own transaction
        # released both reservation rows beside the operation's slot and
        # staging reservations, and moved one charge to consumed usage.
        lane.db.expire_all()
        settled = _v6_ledger(lane.db, task.id)
        assert settled["rows"] == []
        assert settled["consumed"] == {
            "steps": 1,
            "model_turns": 1,
            "tool_calls": 1,
        }

        # The dispatch node settling the same attempt later finds no rows:
        # the two sites together release each charge exactly once.
        second = settle_dispatch_reservations(
            lane.db,
            claim=lane.claim,
            task_id=task.id,
            step_id="analysis",
            attempt_ordinal=1,
        )
        lane.db.commit()
        assert second == {}
        lane.db.expire_all()
        again = _v6_ledger(lane.db, task.id)
        assert again["rows"] == []
        assert again["consumed"] == settled["consumed"]

        # The failure stays honest: a failed attempt and operation, evidence
        # retained, and no settlement side effect that fabricated a success.
        operation = lane.db.get(ToolOperation, published.operation_id)
        assert operation.status == "failed"
        attempts = (
            lane.db.query(TaskStepAttempt)
            .filter(TaskStepAttempt.operation_id == published.operation_id)
            .all()
        )
        assert len(attempts) == 1
        assert attempts[0].status == "failed"
    finally:
        lane.db.close()
