"""Unit evidence for the one continuing v6 conversation graph.

The connected lane (``test_v6_native_connected.py``) drives this graph through
the application; this module reads the graph itself: the vocabulary it
composes, the routing it can take, the truthful ends a turn can stop at, and
the absence of any second execution engine behind it. Credential-free
throughout - the in-memory saver stands in for the guarded durable saver at
the same injection edge the worker declares.
"""

from __future__ import annotations

import ast

from langgraph.checkpoint.memory import InMemorySaver

from src.openship.runs.conversation_graph import build_conversation_graph
from src.openship.runs.nodes.interpretation import (
    build_nodes as build_interpretation_nodes,
)

#: The modules that compose the v6-native runtime. None of them may reach the
#: bridge to the run-local in-memory task graph.
_NATIVE_SOURCES = (
    "src/openship/runs/conversation_graph.py",
    "src/openship/runs/worker.py",
    "src/openship/runs/nodes/interpretation.py",
    "src/openship/runs/nodes/publication.py",
    "src/openship/runs/sessions/runtime.py",
)
_BRIDGE_SYMBOLS = ("task_turn", "invoke_task_lifecycle", "build_task_graph", "InMemorySaver")


def _source_of(path: str) -> str:
    from pathlib import Path

    return (Path(__file__).parents[1] / path).read_text(encoding="utf-8")


def _bridge_symbols() -> list[str]:
    """Every bridge symbol still named by a module that composes the runtime."""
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
        for symbol in _BRIDGE_SYMBOLS:
            if symbol in names:
                found.append(f"{path}:{symbol}")
    return found


def _graph_builder():
    """The composed graph, as far as its own structure is concerned."""
    return build_conversation_graph(
        InMemorySaver(), runtime_factory=lambda: None
    ).builder


# --- the vocabulary and the routing this one graph can take ---


def test_one_graph_holds_the_whole_stage_vocabulary():
    builder = _graph_builder()
    assert sorted(builder.nodes) == [
        "answer",
        "assess_next",
        "diagnose_failure",
        "dispatch",
        "draft_plan",
        "entry_reconcile",
        "interpret",
        "not_ready",
        "prepare_repair",
        "prepare_wait",
        "publish",
        "publish_plan",
        "refusal",
        "repair_stop",
        "resume_decision",
        "synthesize_answer",
        "task_step",
        "verify",
        "wait",
    ]
    assert {str(edge) for edge in builder.edges} == {
        "('__start__', 'entry_reconcile')",
        "('dispatch', 'verify')",
        "('entry_reconcile', 'interpret')",
        "('not_ready', 'publish')",
        "('prepare_repair', 'task_step')",
        "('prepare_wait', 'wait')",
        "('publish', '__end__')",
        "('refusal', 'publish')",
        "('repair_stop', 'publish')",
        "('synthesize_answer', 'publish')",
        "('verify', 'assess_next')",
    }
    # The wait chain is composed, not static: the parked request interrupts in
    # ``wait``, and only the ledger's read of the committed command in
    # ``resume_decision`` releases it into the stage that choice unlocks.
    assert builder.branches["wait"]["after_wait"].ends == {
        "resume_decision": "resume_decision"
    }
    assert builder.branches["resume_decision"]["after_resume"].ends == {
        "publish": "publish",
        "task_step": "task_step",
        "draft_plan": "draft_plan",
        "diagnose_failure": "diagnose_failure",
        "synthesize_answer": "synthesize_answer",
    }


def test_interpretation_routes_every_stage_once():
    builder = _graph_builder()
    ends = builder.branches["interpret"]["route"].ends
    assert sorted(ends) == ["answer", "not_ready", "plan", "prepare_wait", "refusal", "wait"]
    assert ends == {
        "answer": "answer",
        "wait": "wait",
        "prepare_wait": "prepare_wait",
        "refusal": "refusal",
        "not_ready": "not_ready",
        "plan": "draft_plan",
    }
    assert builder.branches["answer"]["after_answer"].ends == {
        "publish": "publish",
        "end": "__end__",
    }
    # The Copilot boundary: publishing a plan either continues the auto lane
    # or parks the approval wait that asks the user before any step runs.
    assert builder.branches["publish_plan"]["after_publish"].ends == {
        "task_step": "task_step",
        "prepare_wait": "prepare_wait",
    }
    assert builder.nodes["answer"] is not builder.nodes["publish"]


def test_graph_needs_its_runtime_injected_and_nothing_else():
    try:
        build_conversation_graph(InMemorySaver())
    except TypeError as missing:
        assert "runtime_factory" in str(missing)
    else:
        raise AssertionError("the graph builds without its runtime edge")


# --- the truthful ends a turn stops at, before planning lands ---


def test_task_turn_ends_not_ready_without_a_single_dispatch():
    nodes = build_interpretation_nodes(runtime_factory=lambda: None)
    delta = nodes["not_ready"](
        {"interpretation": {"classification": "task", "missing_information": ["a plan"]}}
    )
    assert delta["refusal_code"] == "task_path_not_ready"
    assert delta["finish_reason"] == "not_ready"
    assert "task path is not ready" in delta["assistant_response"]
    assert "No task was created and no tool was dispatched" in delta["assistant_response"]
    assert delta["cursor"] is None and delta["draft"] is None


def test_unreadable_interpretation_refuses_instead_of_defaulting_to_task():
    nodes = build_interpretation_nodes(runtime_factory=lambda: None)
    delta = nodes["refusal"]({})
    assert delta["refusal_code"] == "interpretation_invalid"
    assert delta["finish_reason"] == "refusal"
    assert "started no task and dispatched no tool" in delta["assistant_response"]
    assert delta["cursor"] is None and delta["draft"] is None


def test_nothing_behind_the_graph_builds_a_second_engine():
    assert _bridge_symbols() == []
    graph = build_conversation_graph(
        InMemorySaver(), runtime_factory=lambda: None
    )
    assert graph.checkpointer is not None
    assert sorted(graph.builder.nodes) and len(graph.builder.nodes) == 19
    state_graphs = [
        node
        for node in ast.walk(ast.parse(_source_of("src/openship/runs/conversation_graph.py")))
        if isinstance(node, ast.Name) and node.id == "StateGraph"
    ]
    assert len(state_graphs) == 1
