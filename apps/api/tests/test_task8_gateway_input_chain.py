"""Gateway projection coverage for task-input staging refusals."""

import uuid

import pytest

from src.openship.execution.gateway import ToolGateway


@pytest.mark.parametrize(
    "code",
    [
        "task_input_binding_revoked",
        "task_input_scope_mismatch",
        "task_input_plan_changed",
        "task_input_session_changed",
        "task_input_digest_changed",
    ],
)
def test_gateway_interruption_preserves_task_input_refusal_code(code):
    result = ToolGateway(lambda: None)._interrupted(uuid.uuid4(), code)

    assert result.error.code == code
    assert result.error.message
    assert "temporarily unavailable" not in result.error.message
