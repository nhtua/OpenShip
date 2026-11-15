from __future__ import annotations

import uuid

import pytest
from pydantic import ValidationError

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.capabilities.contracts import LoopLimits, OperationInputPin
from src.openship.runs.sessions.admission import _admitted_v6_loop_limits


def test_admission_preserves_resolved_limits_above_defaults():
    high = LoopLimits(
        max_tool_calls=25,
        max_model_turns=31,
        max_generation_attempts=37,
        max_output_tokens_per_request=9000,
        max_total_output_tokens=50000,
    )
    assert _admitted_v6_loop_limits(high) == high


def test_admission_does_not_widen_resolved_limits_below_defaults():
    low = LoopLimits(
        max_tool_calls=1,
        max_model_turns=2,
        max_generation_attempts=2,
        max_output_tokens_per_request=1000,
        max_total_output_tokens=2000,
    )

    assert _admitted_v6_loop_limits(low) == low


def test_operation_input_pin_is_immutable_and_carries_exact_authority():
    pin = OperationInputPin(
        binding_id=uuid.uuid4(),
        task_id=uuid.uuid4(),
        plan_id=uuid.uuid4(),
        plan_digest="a" * 64,
        plan_revision=2,
        step_id="consume",
        session_id=uuid.uuid4(),
        session_epoch=3,
        artifact=ArtifactRef(
            id=uuid.uuid4(), sha256="b" * 64, size_bytes=4, media_type="text/plain"
        ),
    )
    with pytest.raises(ValidationError):
        pin.step_id = "other"
