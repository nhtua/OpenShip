"""Deterministic task switching never infers, dispatches or bypasses a wait."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from src.openship.runs.tasks.contracts import (
    TaskAction,
    TaskAssessment,
    TaskAttempt,
    TaskCounters,
    TaskDecision,
    TaskProgress,
)
from src.openship.runs.tasks.routing import select_action

REQUEST_ID = UUID("55555555-5555-5555-5555-555555555555")
OPERATION_ID = UUID("66666666-6666-6666-6666-666666666666")


def decision(*, kind: str = "plan_confirmation", revision: int = 1) -> TaskDecision:
    return TaskDecision(
        request_id=REQUEST_ID,
        kind=kind,
        plan_revision=revision,
        expected_digest="c" * 64,
        expires_at=datetime.now(UTC) + timedelta(hours=24),
    )


def progress(
    *,
    status: str = "planned",
    step_ids: tuple[str, ...] = ("inspect", "render"),
    verified_steps: tuple[str, ...] = (),
    attempts: tuple[TaskAttempt, ...] = (),
    pending_decision: TaskDecision | None = None,
    counters: TaskCounters | None = None,
    last_disposition: str = "none",
    current_revision: int = 1,
) -> TaskProgress:
    return TaskProgress(
        current_revision=current_revision,
        status=status,
        step_ids=step_ids,
        verified_steps=verified_steps,
        attempts=attempts,
        pending_decision=pending_decision,
        counters=counters or TaskCounters(),
        last_disposition=last_disposition,
    )


def select(
    task_progress: TaskProgress,
    assessment: TaskAssessment | None = None,
    *,
    policy: bool = True,
    budget: bool = True,
) -> TaskAction:
    return select_action(
        task_progress,
        assessment,
        policy_allows=policy,
        budget_allows=budget,
    )


def test_waiting_progress_selects_a_wait_action():
    waiting_progress = progress(status="waiting", pending_decision=decision())
    action = select(waiting_progress)
    assert action.kind == "wait"
    assert action.wait_kind == "decision"

    configuration = progress(
        status="waiting",
        pending_decision=decision(kind="configuration"),
    )
    assert select(configuration).wait_kind == "configuration"

    # A waiting status without a recorded request still parks, never executes.
    assert select(progress(status="waiting")).kind == "wait"


def test_unverified_progress_never_selects_finish():
    completed_but_unverified = progress(status="completed")
    action = select(completed_but_unverified)
    assert action.kind != "finish"
    assert action.kind == "verify"
    assert action.step_id == "inspect"

    verification_pending = progress(status="verification_pending")
    assert select(verification_pending).kind == "verify"

    succeeded_unverified = progress(
        status="running",
        attempts=(
            TaskAttempt(
                step_id="inspect",
                attempt=1,
                status="succeeded",
                operation_id=OPERATION_ID,
                result_digest="a" * 64,
            ),
        ),
    )
    assert select(succeeded_unverified).kind == "verify"


def test_verified_completion_finishes_and_empty_plans_stop():
    finished = progress(
        status="completed",
        verified_steps=("inspect", "render"),
    )
    assert select(finished).kind == "finish"

    empty = progress(step_ids=())
    assert select(empty).kind == "stop"


def test_unknown_unsafe_denied_and_exhausted_states_never_execute():
    for status in ("unknown", "blocked", "failed", "cancelled"):
        action = select(progress(status=status))
        assert action.kind in {"stop", "wait"}
        assert action.kind != "execute"
        assert action.kind != "repair"

    for disposition in ("uncertain", "denied", "policy_revoked", "budget_exhausted"):
        action = select(
            progress(status="running", last_disposition=disposition),
            TaskAssessment(classification="task", explanation="Continue."),
        )
        # Task 15 splits the shape: an uncertain disposition parks the durable
        # recovery choice; a denied, revoked or exhausted one stops outright.
        if disposition == "uncertain":
            assert action.kind == "wait"
        else:
            assert action.kind == "stop"
        assert action.kind != "execute"
        assert action.kind != "repair"

    assert select(progress(), policy=False).kind == "stop"
    assert select(progress(), budget=False).kind == "stop"
    assert (
        select(
            progress(status="waiting", pending_decision=decision()), policy=False
        ).kind
        == "stop"
    )


def test_known_failure_repairs_within_the_bounded_limit():
    known = TaskAssessment(
        classification="task",
        explanation="The output path was wrong.",
        evidence_refs=("operation:" + "1" * 64,),
        failure="known",
        step_id="render",
    )
    repair = select(progress(status="running"), known)
    assert repair.kind == "repair"
    assert repair.step_id == "render"

    exhausted = progress(
        status="running",
        counters=TaskCounters(repairs_by_step={"render": 2}),
    )
    assert select(exhausted, known).kind == "stop"


@pytest.mark.parametrize("failure", ["uncertain", "denied", "policy", "budget"])
def test_uncertain_and_denied_failures_never_repair_or_execute(failure):
    assessment = TaskAssessment(
        classification="task",
        explanation="Do not replay this failure.",
        evidence_refs=("operation:" + "1" * 64,),
        failure=failure,
        step_id="render",
    )
    action = select(progress(status="running"), assessment)
    # Task 15: an uncertain reading hands the step to the durable abort/repeat/
    # continue choice, so it waits instead of stopping; a denied, policy or
    # budget failure has no choice to offer and stops.
    if failure == "uncertain":
        assert action.kind == "wait"
    else:
        assert action.kind == "stop"
    assert action.kind not in {"execute", "repair"}


def test_material_revision_is_proposed_not_executed():
    assessment = TaskAssessment(
        classification="task",
        explanation="A different data source is needed.",
        evidence_refs=("artifact:" + "1" * 64,),
        failure="material",
        step_id="render",
    )
    action = select(progress(status="running"), assessment)
    assert action.kind == "revise"
    assert action.kind not in {"execute", "repair"}


def test_clarification_and_blocked_states_wait_or_stop():
    clarification = TaskAssessment(
        classification="clarification",
        explanation="Which date range?",
        missing_information=("date range",),
    )
    assert select(progress(), clarification).kind == "wait"

    blocked_with_question = TaskAssessment(
        classification="blocked",
        explanation="The source is unavailable.",
        evidence_refs=("operation:" + "1" * 64,),
        missing_information=("a valid source",),
    )
    assert select(progress(), blocked_with_question).kind == "wait"

    terminal_blocker = TaskAssessment(
        classification="blocked",
        explanation="The requested capability is unsupported.",
        evidence_refs=("policy:" + "1" * 64,),
    )
    assert select(progress(), terminal_blocker).kind == "stop"

    informational = TaskAssessment(
        classification="informational",
        explanation="This was just a question.",
    )
    assert select(progress(), informational).kind == "stop"


def test_planned_work_dispatches_only_the_next_unverified_step():
    action = select(progress())
    assert action.kind == "execute"
    assert action.step_id == "inspect"

    after_first = progress(
        status="running",
        verified_steps=("inspect",),
    )
    assert select(after_first).step_id == "render"


def test_switch_does_not_infer_or_dispatch():
    task_progress = progress(status="running")
    assessment = TaskAssessment(classification="task", explanation="Continue.")
    snapshot = task_progress.model_dump(mode="json")
    first = select(task_progress, assessment)
    second = select(task_progress, assessment)
    assert first == second
    assert task_progress.model_dump(mode="json") == snapshot
    assert first.kind == "execute"

    import src.openship.runs.tasks.routing as routing_module

    assert not hasattr(routing_module, "dispatch_tool")
    assert not hasattr(routing_module, "invoke_model")
    assert routing_module.select_action.__module__ == "src.openship.runs.tasks.routing"


def _register_mutating_dummy(tool_id: str, *, risk_tier: str = "mutating_external"):
    from pydantic import BaseModel, ConfigDict

    from src.openship.capabilities.contracts import (
        CapabilityIOTraits,
        CapabilityManifestV2,
        CapabilityRef,
        canonical_digest,
    )
    from src.openship.capabilities.definitions import (
        ToolDefinitionEntry,
        implementation_digest_for,
        register_tool_definition,
    )

    class _Args(BaseModel):
        model_config = ConfigDict(extra="forbid")
        target: str = "staging"

    class _Res(BaseModel):
        model_config = ConfigDict(extra="forbid")
        ok: bool = True

    impl_files = ("tests/test_task_routing.py",)
    fields = {
        "schema_version": 2,
        "id": tool_id,
        "version": "1.0.0",
        "implementation_digest": implementation_digest_for(impl_files),
        "description": "Synthetic mutating capability for routing tests.",
        "input_schema": _Args.model_json_schema(),
        "output_schema": _Res.model_json_schema(),
        "effect": "read_only_local",
        "enablement_requirements": ("operator_enabled",),
        "limits": {"timeout_seconds": 10},
        "outputs": (),
        "connector_kinds": (),
        "operations": ("apply",),
        "target_kinds": (),
        "execution_kind": "maintained",
    }
    manifest = CapabilityManifestV2(**fields, manifest_digest=canonical_digest(fields))
    entry = ToolDefinitionEntry(
        manifest=manifest,
        description=manifest.description,
        argument_model=_Args,
        result_model=_Res,
        handler=lambda _a, _c, _k: {"ok": True},
        implementation_files=impl_files,
        summary="Mutating test tool.",
        risk_tier=risk_tier,
        io_traits=CapabilityIOTraits(max_output_aliases=2),
        verification_mode="execution_outcome",
    )
    register_tool_definition(entry)
    return CapabilityRef(
        id=manifest.id, version=manifest.version, manifest_digest=manifest.manifest_digest
    )


def test_classify_revision_v2_gates_on_capability_scope_risk_tier_and_mutating_targets():
    from src.openship.capabilities.catalog import list_capability_manifests
    from src.openship.capabilities.contracts import CapabilityRef
    from src.openship.capabilities.definitions import unregister_tool_definition
    from src.openship.runs.tasks.routing import classify_revision
    from src.openship.runs.tasks.v6_contracts import TaskPlanV2, TaskStepV2

    manifests = {item.id: item for item in list_capability_manifests()}

    def _ref(cap_id: str) -> CapabilityRef:
        m = manifests[cap_id]
        return CapabilityRef(id=m.id, version=m.version, manifest_digest=m.manifest_digest)

    search_ref = _ref("brave_web_search")
    py_ref = _ref("python_execute")
    read_ref = _ref("workspace_read_file")
    mut_id = "dummy_mutating_deploy"
    mut_ref = _register_mutating_dummy(mut_id, risk_tier="mutating_external")

    try:
        base_search = TaskStepV2(
            id="s1",
            title="Search",
            capability=search_ref,
            runtime_params={"query": "dell"},
        )
        base_plan = TaskPlanV2(
            revision=1,
            goal="Research laptops",
            summary="Search and summarize",
            steps=(base_search,),
        )

        # 1) Repair: only runtime_params change on read_only_* step.
        repaired_search = base_search.model_copy(
            update={"runtime_params": {"query": "refurbished dell"}}
        )
        assert (
            classify_revision(
                base_plan,
                base_plan.model_copy(
                    update={"revision": 2, "steps": (repaired_search,)}
                ),
            )
            == "repair"
        )

        # 2) Material (NOT expanded_scope): adding new read_only_* step IDs & output_aliases
        # within already-present capabilities and <= max risk tier.
        extra_search = TaskStepV2(
            id="s2",
            title="Follow-up search",
            dependencies=("s1",),
            capability=search_ref,
            runtime_params={"query": "dell latitude"},
        )
        synth_step = TaskStepV2(
            id="s3",
            title="Synthesize",
            dependencies=("s2",),
            capability=None,
        )
        assert (
            classify_revision(
                base_plan,
                base_plan.model_copy(
                    update={"revision": 2, "steps": (base_search, extra_search, synth_step)}
                ),
            )
            == "material"
        )

        py_step = TaskStepV2(
            id="s1",
            title="Analyze",
            capability=py_ref,
            output_aliases=("a.json",),
        )
        py_plan = TaskPlanV2(
            revision=1,
            goal="Analyze",
            summary="Analyze",
            steps=(py_step,),
        )
        # Review C4: python_execute is a mutating_local step now, so in copilot
        # mode an alias change on its step is a gated mutating edit and crosses
        # the scope boundary, exactly like the dummy mutating step below.
        assert (
            classify_revision(
                py_plan,
                py_plan.model_copy(
                    update={
                        "revision": 2,
                        "steps": (py_step.model_copy(update={"output_aliases": ("a.json", "b.json")}),),
                    }
                ),
            )
            == "expanded_scope"
        )

        # The original case-2 intent survives on a read-only step: an alias
        # change within an already-present capability and <= max risk tier is
        # material, not expanded_scope.
        ro_step = TaskStepV2(
            id="r1",
            title="Read",
            capability=read_ref,
            output_aliases=("r.json",),
        )
        ro_plan = TaskPlanV2(
            revision=1,
            goal="Read",
            summary="Read",
            steps=(ro_step,),
        )
        assert (
            classify_revision(
                ro_plan,
                ro_plan.model_copy(
                    update={
                        "revision": 2,
                        "steps": (ro_step.model_copy(update={"output_aliases": ("r.json", "r2.json")}),),
                    }
                ),
            )
            == "material"
        )

        # 3) expanded_scope (a): adding a capability ID not present in previous.
        assert (
            classify_revision(
                py_plan,
                py_plan.model_copy(
                    update={
                        "revision": 2,
                        "steps": (
                            py_step,
                            TaskStepV2(
                                id="s2",
                                title="Read",
                                capability=read_ref,
                            ),
                        ),
                    }
                ),
            )
            == "expanded_scope"
        )

        # 4) expanded_scope (b): introducing a capability ID absent from the
        # previous plan expands scope even when the previous capability already
        # sits at the top mutating_local tier (python_execute after review C4).
        assert (
            classify_revision(
                py_plan,
                py_plan.model_copy(
                    update={
                        "revision": 2,
                        "steps": (
                            py_step,
                            TaskStepV2(id="s2", title="Search", capability=search_ref),
                        ),
                    }
                ),
            )
            == "expanded_scope"
        )

        # 5) expanded_scope (c): mutating_* escalation, addition, removal, runtime_params, or aliases.
        mut_step = TaskStepV2(
            id="m1",
            title="Deploy",
            capability=mut_ref,
            runtime_params={"target": "staging"},
            output_aliases=("deploy.json",),
        )
        mut_plan = TaskPlanV2(
            revision=1,
            goal="Deploy",
            summary="Deploy",
            steps=(base_search, mut_step),
        )
        # Escalating read-only s1 into mutating_* even when mut_ref is already in plan:
        assert (
            classify_revision(
                mut_plan,
                mut_plan.model_copy(
                    update={
                        "revision": 2,
                        "steps": (base_search.model_copy(update={"capability": mut_ref}), mut_step),
                    }
                ),
            )
            == "expanded_scope"
        )
        # Adding a new mutating_* step:
        assert (
            classify_revision(
                mut_plan,
                mut_plan.model_copy(
                    update={
                        "revision": 2,
                        "steps": (
                            base_search,
                            mut_step,
                            TaskStepV2(id="m2", title="Deploy 2", capability=mut_ref),
                        ),
                    }
                ),
            )
            == "expanded_scope"
        )
        # Removing a mutating_* step:
        assert (
            classify_revision(
                mut_plan,
                mut_plan.model_copy(update={"revision": 2, "steps": (base_search,)}),
            )
            == "expanded_scope"
        )
        # Changing runtime_params on a mutating_* step:
        assert (
            classify_revision(
                mut_plan,
                mut_plan.model_copy(
                    update={
                        "revision": 2,
                        "steps": (
                            base_search,
                            mut_step.model_copy(update={"runtime_params": {"target": "prod"}}),
                        ),
                    }
                ),
            )
            == "expanded_scope"
        )
        # Changing output_aliases on a mutating_* step:
        assert (
            classify_revision(
                mut_plan,
                mut_plan.model_copy(
                    update={
                        "revision": 2,
                        "steps": (
                            base_search,
                            mut_step.model_copy(
                                update={"output_aliases": ("deploy.json", "audit.json")}
                            ),
                        ),
                    }
                ),
            )
            == "expanded_scope"
        )
        # Unknown capability safely defaults to read_only_local (addition within same unknown cap is material):
        unknown_ref = CapabilityRef(
            id="unregistered_read_tool", version="1.0.0", manifest_digest="a" * 64
        )
        unk_plan = TaskPlanV2(
            revision=1,
            goal="Unknown",
            summary="Unknown",
            steps=(TaskStepV2(id="u1", title="U1", capability=unknown_ref),),
        )
        assert (
            classify_revision(
                unk_plan,
                unk_plan.model_copy(
                    update={
                        "revision": 2,
                        "steps": (
                            TaskStepV2(id="u1", title="U1", capability=unknown_ref),
                            TaskStepV2(id="u2", title="U2", capability=unknown_ref),
                        ),
                    }
                ),
            )
            == "material"
        )
    finally:
        unregister_tool_definition(mut_id)


def test_classify_revision_v3_auto_allows_mutating_local_while_mutating_external_gates():
    from src.openship.capabilities.catalog import list_capability_manifests
    from src.openship.capabilities.contracts import CapabilityRef
    from src.openship.capabilities.definitions import unregister_tool_definition
    from src.openship.runs.tasks.routing import classify_revision
    from src.openship.runs.tasks.v6_contracts import (
        ForEachSpec,
        MilestoneV3,
        TaskPlanV3,
        TaskStepV2,
    )

    manifests = {item.id: item for item in list_capability_manifests()}
    py_m = manifests["python_execute"]
    py_ref = CapabilityRef(id=py_m.id, version=py_m.version, manifest_digest=py_m.manifest_digest)
    local_id = "dummy_mutating_local_routing"
    ext_id = "dummy_mutating_external_routing"
    local_ref = _register_mutating_dummy(local_id, risk_tier="mutating_local")
    ext_ref = _register_mutating_dummy(ext_id, risk_tier="mutating_external")

    try:
        m1 = MilestoneV3(id="m1", title="Run", phase="act", status="active")
        py_step = TaskStepV2(id="s1", title="Analyze", milestone_id="m1", capability=py_ref)
        local_step = TaskStepV2(
            id="s2",
            title="Write local",
            milestone_id="m1",
            dependencies=("s1",),
            capability=local_ref,
            runtime_params={"target": "staging"},
            output_aliases=("out.json",),
        )
        base_auto = TaskPlanV3(
            revision=1,
            goal="Local mutation",
            summary="Local mutation",
            approved_capabilities=("python_execute", local_id),
            max_risk_tier="mutating_local",
            milestones=(m1,),
            steps=(py_step,),
        )

        # Auto mode: adding a mutating_local step (single or for_each) is material, not expanded_scope.
        assert (
            classify_revision(
                base_auto,
                base_auto.model_copy(update={"revision": 2, "steps": (py_step, local_step)}),
                mode="auto",
            )
            == "material"
        )
        for_each_local = local_step.model_copy(
            update={
                "execution_mode": "for_each",
                "for_each": ForEachSpec(
                    source_step_id="s1",
                    items_path="$.items[*]",
                    item_binding={"target": "$item"},
                    max_items=5,
                    on_item_error="fail",
                ),
            }
        )
        assert (
            classify_revision(
                base_auto,
                base_auto.model_copy(update={"revision": 2, "steps": (py_step, for_each_local)}),
                mode="auto",
            )
            == "material"
        )

        # Auto mode: updating runtime_params on mutating_local is repair; updating aliases or removing is material.
        local_plan = base_auto.model_copy(update={"steps": (py_step, local_step)})
        assert (
            classify_revision(
                local_plan,
                local_plan.model_copy(
                    update={
                        "revision": 2,
                        "steps": (
                            py_step,
                            local_step.model_copy(update={"runtime_params": {"target": "prod"}}),
                        ),
                    }
                ),
                mode="auto",
            )
            == "repair"
        )
        assert (
            classify_revision(
                local_plan,
                local_plan.model_copy(
                    update={
                        "revision": 2,
                        "steps": (
                            py_step,
                            local_step.model_copy(
                                update={"output_aliases": ("out.json", "audit.json")}
                            ),
                        ),
                    }
                ),
                mode="auto",
            )
            == "material"
        )
        assert (
            classify_revision(
                local_plan,
                local_plan.model_copy(update={"revision": 2, "steps": (py_step,)}),
                mode="auto",
            )
            == "material"
        )

        # Copilot mode: mutating_local additions, for_each, and param edits still expand scope.
        assert (
            classify_revision(
                base_auto,
                base_auto.model_copy(update={"revision": 2, "steps": (py_step, local_step)}),
                mode="copilot",
            )
            == "expanded_scope"
        )
        assert (
            classify_revision(
                local_plan,
                local_plan.model_copy(update={"revision": 2, "steps": (py_step, for_each_local)}),
                mode="copilot",
            )
            == "expanded_scope"
        )
        assert (
            classify_revision(
                local_plan,
                local_plan.model_copy(
                    update={
                        "revision": 2,
                        "steps": (
                            py_step,
                            local_step.model_copy(update={"runtime_params": {"target": "prod"}}),
                        ),
                    }
                ),
                mode="copilot",
            )
            == "expanded_scope"
        )

        # Auto mode: mutating_external still triggers expanded_scope on add, for_each, and param edits.
        ext_step = TaskStepV2(
            id="e1",
            title="External mutate",
            milestone_id="m1",
            dependencies=("s1",),
            capability=ext_ref,
            runtime_params={"target": "staging"},
        )
        assert (
            classify_revision(
                base_auto,
                base_auto.model_copy(update={"revision": 2, "steps": (py_step, ext_step)}),
                mode="auto",
            )
            == "expanded_scope"
        )
        ext_plan = base_auto.model_copy(
            update={
                "approved_capabilities": ("python_execute", local_id, ext_id),
                "max_risk_tier": "mutating_external",
                "steps": (py_step, ext_step),
            }
        )
        assert (
            classify_revision(
                ext_plan,
                ext_plan.model_copy(
                    update={
                        "revision": 2,
                        "steps": (
                            py_step,
                            ext_step.model_copy(update={"runtime_params": {"target": "prod"}}),
                        ),
                    }
                ),
                mode="auto",
            )
            == "expanded_scope"
        )
    finally:
        unregister_tool_definition(local_id)
        unregister_tool_definition(ext_id)


def test_an_unplanned_python_step_gates_in_auto_mode():
    """Review C4 / spec A2: python_execute is a mutating_local step.

    In auto mode the plan gate fires only for mutating_external per-step, but
    a revision that brings a python step into a plan which never approved the
    mutating tier still crosses the scope boundary (expanded_scope), so the
    plan gate stops it before dispatch. The same step proceeds without a gate
    only inside a plan that names python_execute and declares the
    mutating_local tier - the shape the auto planner produces.
    """
    from src.openship.capabilities.catalog import list_capability_manifests
    from src.openship.capabilities.contracts import CapabilityRef
    from src.openship.runs.tasks.routing import classify_revision
    from src.openship.runs.tasks.v6_contracts import (
        MilestoneV3,
        TaskPlanV3,
        TaskStepV2,
    )

    manifests = {item.id: item for item in list_capability_manifests()}
    py_m = manifests["python_execute"]
    py_ref = CapabilityRef(
        id=py_m.id, version=py_m.version, manifest_digest=py_m.manifest_digest
    )

    m1 = MilestoneV3(id="m1", title="Run", phase="act", status="active")
    read_step = TaskStepV2(id="s1", title="Inspect", milestone_id="m1")
    py_step = TaskStepV2(id="s2", title="Analyze", milestone_id="m1", capability=py_ref)
    with_py = (read_step, py_step)

    # plan_approved=False: the plan never approved python_execute, so a
    # revision adding the python step is expanded_scope and the plan gate
    # stops it before dispatch.
    unapproved = TaskPlanV3(
        revision=1,
        goal="Inspect then analyze",
        summary="Inspect, then analyze",
        approved_capabilities=(),
        max_risk_tier="read_only_local",
        milestones=(m1,),
        steps=(read_step,),
    )
    proposed = unapproved.model_copy(update={"revision": 2, "steps": with_py})
    assert classify_revision(unapproved, proposed, mode="auto") == "expanded_scope"

    # The capability id is approved but the tier is not (the pre-C4 planner
    # shape): the python step still escalates past the approved maximum tier,
    # so auto mode gates it as well.
    id_only = unapproved.model_copy(update={"approved_capabilities": ("python_execute",)})
    proposed_id_only = id_only.model_copy(update={"revision": 2, "steps": with_py})
    assert classify_revision(id_only, proposed_id_only, mode="auto") == "expanded_scope"

    # plan_approved=True: the plan names python_execute and declares the
    # mutating_local tier, so the same addition is material and the planned
    # step proceeds without a gate.
    approved = id_only.model_copy(update={"max_risk_tier": "mutating_local"})
    proposed_approved = approved.model_copy(update={"revision": 2, "steps": with_py})
    assert classify_revision(approved, proposed_approved, mode="auto") == "material"
