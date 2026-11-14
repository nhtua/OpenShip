import pytest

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
