"""Task 8F composed-flow coverage.

The gate-off contract is covered here. The round-two composed journey and
compiled binding-refusal scenarios remain open; the component tests are not
substituted for those end-to-end cases.
"""

from __future__ import annotations

import pytest

from src.openship.config import settings
from src.openship.runs.dispatch import UnsupportedGraphVersion, resolve_graph
from src.openship.runs.tasks.v6_contracts import ExecutionConfigV6


def test_chat_v6_task_path_is_refused_when_planning_gate_is_off(monkeypatch):
    """The production default is off; tests enable it only when needed."""
    execution = ExecutionConfigV6.model_construct(graph_kind="chat", graph_version=6)
    monkeypatch.setattr(settings, "planning_v2_enabled", False)

    with pytest.raises(UnsupportedGraphVersion):
        resolve_graph("chat", 6, execution)
