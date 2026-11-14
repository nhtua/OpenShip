from src.openship.runs.tasks.allowances import (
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
        effective_limits={"tool_calls": 1},
    )
    assert evaluate_allowance(snapshot, WorkCharge(tool_calls=1)).allowed
    assert evaluate_allowance(
        AllowanceSnapshot(
            base=TaskBaseAllowance(),
            consumed={"tool_calls": 1},
            effective_limits={"tool_calls": 1},
        ),
        WorkCharge(tool_calls=1),
    ).blocker == "episode"
    assert evaluate_allowance(
        AllowanceSnapshot(base=TaskBaseAllowance(), consumed={"tool_calls": 64}),
        WorkCharge(tool_calls=1),
    ).blocker == "task"
    assert evaluate_allowance(snapshot, WorkCharge(output_tokens=4001)).blocker == "hard"


def test_request_output_hard_cap_is_4000():
    assert evaluate_allowance(
        AllowanceSnapshot(), WorkCharge(output_tokens=4000)
    ).allowed
    result = evaluate_allowance(
        AllowanceSnapshot(), WorkCharge(output_tokens=4001)
    )
    assert not result.allowed
    assert result.blocker == "hard"
