from __future__ import annotations

import uuid

import pytest
from pydantic import ValidationError

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.capabilities.contracts import LoopLimits, OperationInputPin
from src.openship.execution.admission import _input_refs
from src.openship.runs.sessions.admission import _admitted_v6_loop_limits
from src.openship.runs.sessions.context import build_session_context
from src.openship.runs.tasks.contracts import TaskLimits


def test_admission_preserves_effective_task_limits_above_loop_defaults():
    high = TaskLimits(
        max_tool_calls=16,
        max_model_turns=20,
        max_generation_attempts=24,
        max_output_tokens_per_request=4000,
        max_total_output_tokens=48000,
    )
    resolved = LoopLimits(
        deadline_seconds=900, max_tool_calls=16, max_model_turns=20,
        max_generation_attempts=24, max_output_tokens_per_request=4000,
        max_total_output_tokens=48000,
    )
    admitted = _admitted_v6_loop_limits(
        high, resolved, deadline_seconds=900
    )
    assert admitted.max_tool_calls == high.max_tool_calls
    assert admitted.max_model_turns == high.max_model_turns
    assert admitted.max_generation_attempts == high.max_generation_attempts
    assert admitted.max_output_tokens_per_request == high.max_output_tokens_per_request
    assert admitted.max_total_output_tokens == high.max_total_output_tokens
    assert admitted.deadline_seconds == 900


def test_admission_does_not_widen_effective_limits_below_task_defaults():
    low = TaskLimits(
        max_tool_calls=1,
        max_model_turns=2,
        max_generation_attempts=2,
        max_output_tokens_per_request=1000,
        max_total_output_tokens=2000,
    )
    resolved = LoopLimits(
        deadline_seconds=90, max_tool_calls=1, max_model_turns=2,
        max_generation_attempts=2, max_output_tokens_per_request=1000,
        max_total_output_tokens=2000,
    )
    admitted = _admitted_v6_loop_limits(
        low, resolved, deadline_seconds=90
    )
    assert admitted.max_tool_calls == low.max_tool_calls
    assert admitted.max_model_turns == low.max_model_turns
    assert admitted.max_generation_attempts == low.max_generation_attempts
    assert admitted.max_output_tokens_per_request == low.max_output_tokens_per_request
    assert admitted.max_total_output_tokens == low.max_total_output_tokens
    assert admitted.deadline_seconds == 90


@pytest.mark.parametrize(
    ("field", "strict"),
    [
        ("max_tool_calls", 1),
        ("max_model_turns", 2),
        ("max_generation_attempts", 1),
        ("max_output_tokens_per_request", 512),
        ("max_total_output_tokens", 1024),
        ("deadline_seconds", 60),
    ],
)
def test_admission_preserves_each_stricter_resolved_ceiling(field, strict):
    effective = TaskLimits()
    resolved = LoopLimits().model_copy(update={field: strict})
    admitted = _admitted_v6_loop_limits(
        effective, resolved, deadline_seconds=LoopLimits().deadline_seconds
    )
    assert getattr(admitted, field) == strict


def test_operation_input_pin_is_immutable_and_carries_exact_authority():
    pin = OperationInputPin(
        binding_id=uuid.uuid4(),
        task_id=uuid.uuid4(),
        plan_id=uuid.uuid4(),
        plan_digest="a" * 64,
        plan_revision=1_000_001,
        step_id="consume",
        session_id=uuid.uuid4(),
        session_epoch=1_000_001,
        artifact=ArtifactRef(
            id=uuid.uuid4(), sha256="b" * 64, size_bytes=4, media_type="text/plain"
        ),
    )
    with pytest.raises(ValidationError):
        pin.step_id = "other"


def test_operation_input_pin_rejects_invalid_step_identity():
    values = {
        "binding_id": uuid.uuid4(),
        "task_id": uuid.uuid4(),
        "plan_id": uuid.uuid4(),
        "plan_digest": "a" * 64,
        "plan_revision": 2,
        "step_id": "bad step",
        "session_id": uuid.uuid4(),
        "session_epoch": 3,
        "artifact": ArtifactRef(
            id=uuid.uuid4(), sha256="b" * 64, size_bytes=4, media_type="text/plain"
        ),
    }
    with pytest.raises(ValidationError):
        OperationInputPin.model_validate(values)


@pytest.mark.parametrize(
    "changes",
    [
        {"plan_digest": "bad"},
        {"binding_id": "not-a-uuid"},
        {"artifact": {"id": "bad"}},
        {"session_epoch": "3"},
        {"unexpected": "field"},
    ],
)
def test_operation_input_pin_rejects_malformed_payload(changes):
    values = {
        "binding_id": uuid.uuid4(),
        "task_id": uuid.uuid4(),
        "plan_id": uuid.uuid4(),
        "plan_digest": "a" * 64,
        "plan_revision": 2,
        "step_id": "consume",
        "session_id": uuid.uuid4(),
        "session_epoch": 3,
        "artifact": ArtifactRef(
            id=uuid.uuid4(), sha256="b" * 64, size_bytes=4, media_type="text/plain"
        ),
    }
    values.update(changes)
    with pytest.raises(ValidationError):
        OperationInputPin.model_validate(values)


def test_operation_input_pin_requires_all_identity_fields():
    with pytest.raises(ValidationError):
        OperationInputPin.model_validate({})


def test_admitted_input_ref_retains_its_resolved_binding_pin():
    artifact = ArtifactRef(
        id=uuid.uuid4(), sha256="c" * 64, size_bytes=7, media_type="text/plain"
    )
    pin = OperationInputPin(
        binding_id=uuid.uuid4(),
        task_id=uuid.uuid4(),
        plan_id=uuid.uuid4(),
        plan_digest="a" * 64,
        plan_revision=4,
        step_id="consume",
        session_id=uuid.uuid4(),
        session_epoch=9,
        artifact=artifact,
    )

    persisted = _input_refs((artifact,), pins=(pin,))

    assert persisted == (
        {
            "artifact": artifact.model_dump(mode="json"),
            "pin": pin.model_dump(mode="json"),
        },
    )


def test_session_context_honors_admitted_per_request_output_ceiling():
    from types import SimpleNamespace

    from src.openship.runs.tasks.v6_contracts import ConversationEpisodeLimits

    execution = SimpleNamespace(
        episode_limits=ConversationEpisodeLimits(
            max_plan_steps=8,
            max_tool_calls=16,
            max_model_turns=20,
            max_generation_attempts=24,
            max_output_tokens=48000,
        ),
        loop_limits=LoopLimits(max_output_tokens_per_request=777),
    )
    model_config = SimpleNamespace(
        limits=SimpleNamespace(max_output_tokens=4000, max_context_bytes=100000)
    )
    state = SimpleNamespace(
        input_frontier=1,
        entries=(
            SimpleNamespace(
                sequence=1,
                id=uuid.uuid4(),
                message=SimpleNamespace(
                    model_dump=lambda **_: {"role": "user", "content": "hello"}
                ),
            ),
        ),
    )
    assert build_session_context(
        state, execution=execution, model_config=model_config
    ).max_output_tokens == 777
