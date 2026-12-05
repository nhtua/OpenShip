from uuid import uuid4

import pytest
from pydantic import TypeAdapter, ValidationError

from src.openship.capabilities.contracts import decode_execution_config
from src.openship.runs.tasks.contracts import (
    ExecutionConfigV5,
    TaskContext,
    TaskLimits,
)
from src.openship.runs.tasks.v6_contracts import (
    CompletionCriterion,
    ConversationEpisodeLimits,
    ExecutionConfigV6,
    TaskPlanV2,
    TaskProgressV2,
)
from src.openship.runs.tasks.v6_projections import TaskSummaryV2
from src.openship.sandboxes.profile_schema import ProfileCatalog, catalog_digest


def _v6_payload():
    catalog = ProfileCatalog.model_validate({"schema_version": 1, "profiles": {}})
    context = TaskContext(
        root_run_id=uuid4(),
        project_id=uuid4(),
        conversation_id=uuid4(),
        initiator_id=uuid4(),
        scope="conversation",
        mode="copilot",
        graph_version=6,
        original_intent="Inspect the supplied data.",
    )
    return ExecutionConfigV6(
        runtime_generation="v6-native-1",
        session_id=uuid4(),
        session_epoch=1,
        input_frontier=0,
        aws_read_catalog_digest="a" * 64,
        task_context=context,
        profile_catalog=catalog,
        profile_catalog_digest=catalog_digest(catalog),
        episode_limits=ConversationEpisodeLimits(
            max_plan_steps=9,
            max_tool_calls=10,
            max_model_turns=20,
            max_generation_attempts=24,
            max_output_tokens=48000,
        ),
    ).model_dump(mode="json")


def test_v6_decodes_without_reinterpreting_v5():
    v6 = decode_execution_config(_v6_payload())
    assert isinstance(v6, ExecutionConfigV6)
    assert v6.schema_version == 6

    with pytest.raises(ValueError):
        decode_execution_config({"schema_version": 99})

    assert TaskLimits().max_steps == 8
    catalog = ProfileCatalog.model_validate({"schema_version": 1, "profiles": {}})
    context = TaskContext(
        root_run_id=uuid4(),
        project_id=uuid4(),
        conversation_id=uuid4(),
        initiator_id=uuid4(),
        scope="conversation",
        mode="copilot",
        graph_version=5,
        original_intent="Inspect the supplied data.",
    )
    v5_payload = ExecutionConfigV5(
        aws_read_catalog_digest="a" * 64,
        task_context=context,
        profile_catalog=catalog,
        profile_catalog_digest=catalog_digest(catalog),
    ).model_dump(mode="json")
    assert isinstance(decode_execution_config(v5_payload), ExecutionConfigV5)


def test_v6_module_lazy_attribute_exposes_execution_config():
    from src.openship.capabilities.contracts import ExecutionConfigV6 as LazyV6

    assert LazyV6 is ExecutionConfigV6


def test_execution_config_v6_is_frozen_and_forbids_extra_fields():
    config = ExecutionConfigV6(
        runtime_generation="v6-native-1",
        aws_read_catalog_digest="a" * 64,
        session_id=uuid4(),
        session_epoch=1,
        input_frontier=0,
        task_context=TaskContext(
            root_run_id=uuid4(),
            project_id=uuid4(),
            conversation_id=uuid4(),
            initiator_id=uuid4(),
            scope="conversation",
            mode="copilot",
            graph_version=6,
            original_intent="Inspect data.",
        ),
        profile_catalog=ProfileCatalog.model_validate(
            {"schema_version": 1, "profiles": {}}
        ),
        profile_catalog_digest=catalog_digest(
            ProfileCatalog.model_validate({"schema_version": 1, "profiles": {}})
        ),
        episode_limits=ConversationEpisodeLimits(
            max_plan_steps=9,
            max_tool_calls=10,
            max_model_turns=20,
            max_generation_attempts=24,
            max_output_tokens=48000,
        ),
    )
    with pytest.raises(ValidationError):
        config.session_epoch = 2
    with pytest.raises(ValidationError):
        ExecutionConfigV6(
            runtime_generation="v6-native-1",
            session_id=uuid4(),
            session_epoch=1,
            input_frontier=0,
            episode_limits={
                "max_plan_steps": 9,
                "max_tool_calls": 10,
                "max_model_turns": 20,
                "max_generation_attempts": 24,
                "max_output_tokens": 48000,
            },
            historical_conversation=[],
        )


def test_episode_limits_have_no_defaults_and_require_positive_values():
    with pytest.raises(ValidationError):
        ConversationEpisodeLimits()
    with pytest.raises(ValidationError):
        ConversationEpisodeLimits(
            max_plan_steps=0,
            max_tool_calls=1,
            max_model_turns=1,
            max_generation_attempts=1,
            max_output_tokens=1,
        )
    limits = ConversationEpisodeLimits(
        max_plan_steps=1,
        max_tool_calls=1,
        max_model_turns=1,
        max_generation_attempts=1,
        max_output_tokens=1,
    )
    with pytest.raises(ValidationError):
        limits.max_tool_calls = 2


def test_task_plan_v2_allows_nine_steps_but_rejects_zero():
    steps = [
        {
            "id": f"step-{index}",
            "title": "Do work",
            "dependencies": (),
            "completion_criteria": (),
        }
        for index in range(9)
    ]
    plan = TaskPlanV2.model_validate(
        {
            "revision": 1,
            "goal": "Complete work",
            "summary": "Nine steps",
            "steps": tuple(steps),
        }
    )
    assert len(plan.steps) == 9
    with pytest.raises(ValidationError):
        TaskPlanV2.model_validate(
        {"revision": 1, "goal": "Complete work", "summary": "Empty", "steps": ()}
        )


@pytest.mark.parametrize(
    "kind,parameters",
    [
        ("json_shape", {"required_keys": ("name",)}),
        ("required_keys", {"keys": ("name",)}),
        ("numeric_value", {"minimum": 0, "maximum": 10}),
        ("row_count", {"minimum": 1, "maximum": 100}),
        ("date_coverage", {"start": "2026-01-01", "end": "2026-12-31"}),
        ("image_structure", {"minimum_width": 1, "minimum_height": 1}),
        ("semantic", {"question": "Does the result answer the goal?"}),
    ],
)
def test_completion_criterion_accepts_each_typed_kind(kind, parameters):
    criterion = TypeAdapter(CompletionCriterion).validate_python(
        {
            "kind": kind,
            "criterion_id": "result-check",
            "required": True,
            "evidence_bindings": ({"kind": "artifact", "ref": uuid4()},),
            **parameters,
        }
    )
    assert criterion.kind == kind


def test_completion_criterion_rejects_unknown_kind_and_semantic_without_question():
    base = {
        "criterion_id": "result-check",
        "required": True,
        "evidence_bindings": ({"kind": "artifact", "ref": uuid4()},),
    }
    with pytest.raises(ValidationError):
        TypeAdapter(CompletionCriterion).validate_python({**base, "kind": "expression"})
    with pytest.raises(ValidationError):
        TypeAdapter(CompletionCriterion).validate_python({**base, "kind": "semantic"})


def test_completion_criterion_rejects_unbounded_negative_parameter():
    with pytest.raises(ValidationError):
        TypeAdapter(CompletionCriterion).validate_python(
            {
                "kind": "numeric_value",
                "criterion_id": "result-check",
                "required": True,
                "evidence_bindings": ({"kind": "artifact", "ref": uuid4()},),
                "minimum": -1,
                "maximum": 10,
            }
        )


def test_v6_task_models_are_frozen_and_reject_extra_fields():
    with pytest.raises(ValidationError):
        TaskPlanV2.model_validate(
            {
                "revision": 1,
                "goal": "Complete work",
                "summary": "Plan",
                "steps": [
                    {
                        "id": "step-one",
                        "title": "Do work",
                        "dependencies": [],
                        "completion_criteria": [],
                        "shell": "echo unsafe",
                    }
                ],
            }
        )


def test_task_progress_accepts_repair_exhausted_disposition_reason():
    progress = TaskProgressV2(
        task_id=uuid4(),
        origin_run_id=uuid4(),
        current_run_id=uuid4(),
        plan_revision=1,
        disposition="blocked",
        reason="repair_exhausted",
    )
    assert progress.reason == "repair_exhausted"


def test_task_summary_round_trips_allowance_lines_and_rejects_extra_fields():
    summary = TaskSummaryV2(
        task_id=uuid4(),
        origin_run_id=uuid4(),
        current_run_id=uuid4(),
        plan_revision=1,
        disposition="partial",
        step_count=9,
        attempt_count=3,
        cycle_count=1,
        source_links=(),
        report_links=(),
        verified_outputs=(),
        allowance_lines=(
            {
                "dimension": "tool_calls",
                "consumed": 3,
                "reserved": 1,
                "effective_limit": 10,
                "hard_cap": 16,
            },
        ),
        pending_decision_id=None,
    )
    assert TaskSummaryV2.model_validate_json(summary.model_dump_json()) == summary
    with pytest.raises(ValidationError):
        TaskSummaryV2.model_validate(
            {**summary.model_dump(mode="python"), "internal_state": "hidden"}
        )
