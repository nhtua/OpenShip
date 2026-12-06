"""Plan routing follows the forced reasoning block, never the classification alone.

The interpretation envelope rejects unknown top-level keys, so the reasoning
verdict rides inside ``explanation`` and opens with
``reasoning: single-hop|multi-step — <complexity assessment>``. Only a
multi-step verdict (a multi-tool or multi-stage intent such as
search -> fetch -> process -> continue) emits the ``task`` stage the graph
routes to ``plan``; a single-hop ``what is OpenShip?`` turn stays on the
``answer`` stage, so zero plan events are written for it.
"""

from inspect import getsource

from src.openship.runs.nodes.interpretation import (
    _ASSESSMENT_KEYS,
    _interpretation_prompt,
    _plan_stage_of,
    _reasoning_is_multi_step,
)


def test_prompt_forces_reasoning_inside_explanation():
    """The prompt requires the reasoning assessment before classifying."""
    prompt = getsource(_interpretation_prompt)
    assert "reasoning: single-hop|multi-step" in prompt
    assert "Begin explanation with" in prompt
    assert "before classifying" in prompt


def test_multi_step_intent_earns_task_stage():
    """'search X then fetch top result and summarize' plans."""
    explanation = (
        "reasoning: multi-step — the request chains search, fetch and "
        "summarize stages, so it needs several capabilities in sequence."
    )
    assert _reasoning_is_multi_step(explanation)
    assert _plan_stage_of("task", explanation) == "task"
    assert _plan_stage_of("informational", explanation) == "task"


def test_single_hop_question_stays_on_answer_stage():
    """'what is OpenShip?' answers with zero plan events."""
    explanation = (
        "reasoning: single-hop — one factual question a single answer "
        "covers; no tool chain or continuation follows."
    )
    assert not _reasoning_is_multi_step(explanation)
    assert _plan_stage_of("informational", explanation) == "answer"
    assert _plan_stage_of("task", explanation) == "task"


def test_reasoning_marker_cannot_escape_explanation_shape():
    """The verdict still rides the maintained explanation key, no new keys."""
    assert "explanation" in _ASSESSMENT_KEYS
    assert "reasoning" not in _ASSESSMENT_KEYS
