"""Unit evidence for the v6-native worker's one-graph execution.

The connected lane drives the real :class:`Worker` end to end; this module
proves the worker-level facts the rewrite changed: the root thread is the
session's own, no per-run thread is persisted for a v6 run, the injected
saver is the only saver, and nothing anywhere in the worker's composition
rebuilds the run-local in-memory task graph. Credential-free: the model
transport is the maintained static script transport over pre-generated
response JSON, and the artifact root is the case's own directory.
"""

from __future__ import annotations

import ast
import inspect
import uuid

from src.openship.runs.models import Run
from src.openship.runs.sessions.models import ConversationSession
from src.openship.runs.worker import Worker
from tests.conftest import TestSessionLocal
from tests.fixtures.planning_v2.native_journey import NativeJourney

#: The names the bridge to the run-local in-memory task graph used. None may
#: survive in the modules that compose the native runtime.
_BRIDGE_SYMBOLS = ("task_turn", "invoke_task_lifecycle", "build_task_graph", "InMemorySaver")
_NATIVE_SOURCES = (
    "src/openship/runs/worker.py",
    "src/openship/runs/conversation_graph.py",
    "src/openship/runs/sessions/runtime.py",
)


def _source_of(path: str) -> str:
    from pathlib import Path

    return (Path(__file__).parents[1] / path).read_text(encoding="utf-8")


def _bridge_symbols() -> list[str]:
    found: list[str] = []
    for path in _NATIVE_SOURCES:
        tree = ast.parse(_source_of(path))
        names = {
            node.attr if isinstance(node, ast.Attribute) else node.id
            for node in ast.walk(tree)
            if isinstance(node, (ast.Name, ast.Attribute))
        }
        names |= {
            alias.asname or alias.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.Import, ast.ImportFrom))
            for alias in node.names
        }
        found += [f"{path}:{symbol}" for symbol in _BRIDGE_SYMBOLS if symbol in names]
    return found


def _state_graphs(path: str) -> int:
    """How many graph builders a module composes."""
    return sum(
        1
        for node in ast.walk(ast.parse(_source_of(path)))
        if isinstance(node, ast.Name) and node.id == "StateGraph"
    )


def _one_journey(monkeypatch, client, authorized_client, tmp_path):
    """One native journey whose every external edge is a fixture edge."""
    return NativeJourney(
        monkeypatch, client, authorized_client, tmp_path, scenario="ordinary-two-turns"
    )


# --- the bridge is gone: nothing builds a run-local saver or task graph ---


def test_worker_never_builds_a_run_local_saver_or_task_graph(
    client, authorized_client, monkeypatch, tmp_path
):
    run_local_savers: list[str] = []

    def counting_in_memory_saver(*args, **kwargs):
        run_local_savers.append("in-memory")
        raise AssertionError("the bridge's run-local saver door must stay closed")

    task_graphs: list[str] = []

    def counting_build_task_graph(*args, **kwargs):
        task_graphs.append("task-graph")
        raise AssertionError("the bridge's task-graph door must stay closed")

    monkeypatch.setattr("langgraph.checkpoint.memory.InMemorySaver", counting_in_memory_saver)
    monkeypatch.setattr("src.openship.runs.task_graph.build_task_graph", counting_build_task_graph)

    journey = _one_journey(monkeypatch, client, authorized_client, tmp_path)
    conversation_id = journey.create_conversation(title="One graph")
    assert journey.submit("first turn")["status_code"] == 202
    assert journey.drain() == [True]
    assert journey.threads == [_session_id_of(conversation_id)]
    assert run_local_savers == []
    assert task_graphs == []
    assert _bridge_symbols() == []
    assert journey.live_factory_calls == []


def test_worker_persists_no_per_run_thread_for_a_v6_run(
    client, authorized_client, monkeypatch, tmp_path
):
    journey = _one_journey(monkeypatch, client, authorized_client, tmp_path)
    conversation_id = journey.create_conversation(title="Session thread")
    assert journey.submit("first turn")["status_code"] == 202
    assert journey.drain() == [True]
    session_id = _session_id_of(conversation_id)
    assert journey.threads == [session_id]
    with TestSessionLocal() as db:
        runs = db.query(Run).filter_by(conversation_id=uuid.UUID(conversation_id)).all()
    assert len(runs) == 1
    assert runs[0].graph_version == 6
    assert runs[0].graph_thread_id == session_id
    assert ":" not in runs[0].graph_thread_id
    assert str(runs[0].session_id) == session_id


def test_worker_runtime_offers_only_the_graph_stages():
    factory = inspect.getsource(Worker._v6_runtime_factory)
    for stage in (
        "interpret = ",
        "draft_plan = ",
        "step_turn = ",
        "answer = ",
        "def publish(",
        "def dispatch(",
    ):
        assert stage in factory
    for bridge in ("def task_turn(", "def invoke_task_lifecycle("):
        assert bridge not in factory
    assert '"fallbacks": ()' in factory
    assert _state_graphs("src/openship/runs/worker.py") == 0
    assert _bridge_symbols() == []


def _session_id_of(conversation_id: str) -> str:
    with TestSessionLocal() as db:
        sessions = (
            db.query(ConversationSession)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .all()
        )
    assert len(sessions) == 1
    return str(sessions[0].id)
