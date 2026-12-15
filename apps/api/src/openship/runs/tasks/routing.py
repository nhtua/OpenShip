"""Deterministic task switching for the bounded v5 task graph.

This module only chooses the next validated action. It performs no model
inference, dispatch, persistence or authority check; callers supply the
policy and budget decisions and remain responsible for enforcing them.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Literal

from .contracts import TaskAction, TaskAssessment, TaskLimits, TaskPlan, TaskProgress
from .v6_contracts import TaskPlanV2, TaskPlanV3, TaskStepV2, canonical_plan_bytes

_RISK_TIER_RANK: dict[str, int] = {
    "read_only_local": 0,
    "read_only_external": 1,
    "mutating_local": 2,
    "mutating_external": 3,
}

_LIMITS = TaskLimits()
_TERMINAL_STATUSES = frozenset({"unknown", "blocked", "failed", "cancelled"})
_UNSAFE_DISPOSITIONS = frozenset({"denied", "policy_revoked", "budget_exhausted"})
_UNSAFE_FAILURES = frozenset({"denied", "policy", "budget"})


def _stop(reason: str) -> TaskAction:
    return TaskAction(kind="stop", reason=reason)


def _wait(reason: str, *, wait_kind: str = "decision") -> TaskAction:
    return TaskAction(kind="wait", wait_kind=wait_kind, reason=reason)


def has_open_uncertainty(
    progress: TaskProgress, *, planned_step_ids: frozenset[str] | None = None
) -> bool:
    """Work may have dispatched without a settled outcome, on durable rows only.

    A bound logical call whose step attempt never settled is uncertainty, not
    absence: the call may have run, and Task 15's diagnosis plus abort/repeat/
    continue choice owns that, so no switch here may re-run or skip it. An
    attempt recorded as uncertain or an uncertain last disposition says the
    same; a settled interrupted attempt is a known outcome and stays out.

    ``planned_step_ids`` names the steps the CURRENT plan owns. A v6 revision
    replaces the plan's step set while the task's call bindings keep every
    revision's bindings, and the projection's attempts only cover the current
    plan's steps - so a caller that reads both sides of that comparison for a
    current-plan step scopes the bindings to the same set, and a binding for a
    step the current plan no longer names stays out either way.
    """
    if progress.last_disposition == "uncertain":
        return True
    if any(attempt.status == "uncertain" for attempt in progress.attempts):
        return True
    settled = {(attempt.step_id, attempt.attempt) for attempt in progress.attempts}
    bindings = progress.call_bindings
    if planned_step_ids is not None:
        bindings = tuple(
            binding for binding in bindings if binding.step_id in planned_step_ids
        )
    return any(
        (binding.step_id, binding.attempt) not in settled
        and binding.step_id not in progress.skipped_steps
        for binding in bindings
    )


def _step_action(kind: str, step_id: str, reason: str) -> TaskAction:
    return TaskAction(kind=kind, step_id=step_id, reason=reason)


def _repair_made_no_progress(progress: TaskProgress, step_id: str) -> bool:
    """Whether the step's last two attempts carry the same evidence identity.

    A repair that repeats the same inputs and the same recorded result changed
    nothing: comparing the normalized attempt identity, not a model's words,
    is what stops the loop instead of spending the remaining ceiling.
    """
    attempts = sorted(
        (
            attempt
            for attempt in progress.attempts
            if attempt.step_id == step_id and attempt.status == "failed"
        ),
        key=lambda attempt: attempt.attempt,
    )
    if len(attempts) < 2:
        return False
    left, right = attempts[-2], attempts[-1]
    return (
        left.input_digest == right.input_digest
        and left.result_digest == right.result_digest
    )


def _is_mutating_tier(risk_tier: str) -> bool:
    return risk_tier.startswith("mutating_")


def _requires_mutating_gate(risk_tier: str, *, mode: str = "copilot") -> bool:
    """Whether mutating steps at ``risk_tier`` require plan-gate approval in ``mode``."""
    if mode == "auto":
        return risk_tier == "mutating_external"
    return _is_mutating_tier(risk_tier)


def _step_risk_tier(step: TaskStepV2) -> str:
    """Resolve one step's CapabilityDescriptor risk_tier, defaulting read_only_local."""
    if step.capability is None:
        return "read_only_local"
    try:
        from ...capabilities.definitions import get_tool_definition_by_id

        return get_tool_definition_by_id(step.capability.id).to_descriptor().risk_tier
    except LookupError:
        return "read_only_local"


def _classify_v6_revision(
    previous: TaskPlanV2 | TaskPlanV3,
    proposed: TaskPlanV2 | TaskPlanV3,
    *,
    mode: str = "copilot",
) -> Literal["repair", "material", "expanded_scope"]:
    if type(previous) is not type(proposed):
        return "expanded_scope"

    prior = {step.id: step for step in previous.steps}
    proposed_by_id = {step.id: step for step in proposed.steps}

    prior_cap_ids = {
        step.capability.id for step in previous.steps if step.capability is not None
    }
    if isinstance(previous, TaskPlanV3):
        prior_cap_ids |= set(previous.approved_capabilities)
    proposed_cap_ids = {
        step.capability.id for step in proposed.steps if step.capability is not None
    }
    if isinstance(proposed, TaskPlanV3):
        proposed_cap_ids |= set(proposed.approved_capabilities)
    if not proposed_cap_ids <= prior_cap_ids:
        return "expanded_scope"

    prior_tiers = {step.id: _step_risk_tier(step) for step in previous.steps}
    proposed_tiers = {step.id: _step_risk_tier(step) for step in proposed.steps}
    prev_max_rank = max(
        (_RISK_TIER_RANK.get(tier, 0) for tier in prior_tiers.values()),
        default=0,
    )
    if isinstance(previous, TaskPlanV3):
        prev_max_rank = max(prev_max_rank, _RISK_TIER_RANK.get(previous.max_risk_tier, 0))
    if isinstance(proposed, TaskPlanV3) and (
        _RISK_TIER_RANK.get(proposed.max_risk_tier, 0) > prev_max_rank
    ):
        return "expanded_scope"

    for step in proposed.steps:
        tier = proposed_tiers[step.id]
        if _RISK_TIER_RANK.get(tier, 0) > prev_max_rank:
            return "expanded_scope"
        if step.execution_mode == "for_each" and _requires_mutating_gate(tier, mode=mode):
            return "expanded_scope"
        earlier = prior.get(step.id)
        if _requires_mutating_gate(tier, mode=mode) and (
            earlier is None or not _requires_mutating_gate(prior_tiers[earlier.id], mode=mode)
        ):
            return "expanded_scope"

    archived_ids = (
        {
            archived_id
            for milestone in proposed.milestones
            for archived_id in milestone.archived_step_ids
        }
        if isinstance(proposed, TaskPlanV3)
        else set()
    )
    for step_id, earlier in prior.items():
        if not _requires_mutating_gate(prior_tiers[step_id], mode=mode):
            continue
        if step_id in archived_ids and step_id not in proposed_by_id:
            continue
        current = proposed_by_id.get(step_id)
        if current is None or not _requires_mutating_gate(proposed_tiers[step_id], mode=mode):
            return "expanded_scope"
        if (
            current.runtime_params != earlier.runtime_params
            or current.output_aliases != earlier.output_aliases
        ):
            return "expanded_scope"

    material = (
        proposed.goal != previous.goal
        or proposed.constraints != previous.constraints
        or set(proposed_by_id) != set(prior)
        or (
            isinstance(previous, TaskPlanV3)
            and isinstance(proposed, TaskPlanV3)
            and proposed.milestones != previous.milestones
        )
    )
    if not material:
        for step in proposed.steps:
            earlier = prior[step.id]
            if (
                step.dependencies != earlier.dependencies
                or step.capability != earlier.capability
                or step.profile_id != earlier.profile_id
                or step.completion_criteria != earlier.completion_criteria
                or step.output_aliases != earlier.output_aliases
                or step.execution_mode != earlier.execution_mode
                or step.for_each != earlier.for_each
                or step.milestone_id != earlier.milestone_id
            ):
                material = True
                break
    return "material" if material else "repair"


def classify_revision(
    previous: TaskPlan | TaskPlanV2 | TaskPlanV3,
    proposed: TaskPlan | TaskPlanV2 | TaskPlanV3,
    *,
    mode: str = "copilot",
) -> Literal["repair", "material", "expanded_scope"]:
    """Which revision boundary a proposed plan crosses.

    A repair keeps the same steps, capabilities and profile choices and changes
    only what a step works on, so it stays inside the reviewed scope. For
    ``TaskPlanV2`` / ``TaskPlanV3``, ``expanded_scope`` triggers when a new
    capability ID is introduced (outside ``approved_capabilities``), a step
    escalates risk tier above the previous maximum, or a gated mutating tier
    (``mutating_external`` in ``auto`` mode; any ``mutating_*`` in ``copilot``)
    is used with ``for_each``, escalated into, added, removed (without
    archival), or has its ``runtime_params`` or aliases changed; refining or
    adding non-gated steps within already-approved capabilities classifies as
    ``material`` (or ``repair`` when step definitions stay intact).
    """
    is_v6_prev = isinstance(previous, (TaskPlanV2, TaskPlanV3))
    is_v6_prop = isinstance(proposed, (TaskPlanV2, TaskPlanV3))
    if is_v6_prev or is_v6_prop:
        if not is_v6_prev or not is_v6_prop:
            return "expanded_scope"
        return _classify_v6_revision(previous, proposed, mode=mode)

    prior = {step.id: step for step in previous.steps}
    if {step.id for step in proposed.steps} != set(prior):
        return "expanded_scope"
    prior_capabilities = {
        (item.id, item.version, item.manifest_digest)
        for item in previous.available_capabilities
    }
    if any(
        (item.id, item.version, item.manifest_digest) not in prior_capabilities
        for item in proposed.available_capabilities
    ):
        return "expanded_scope"
    if not set(proposed.available_profiles) <= set(previous.available_profiles):
        return "expanded_scope"
    material = False
    for step in proposed.steps:
        earlier = prior[step.id]
        if not set(step.expected_outputs) <= set(earlier.expected_outputs):
            return "expanded_scope"
        if (
            step.depends_on != earlier.depends_on
            or step.capability != earlier.capability
            or step.profile_id != earlier.profile_id
        ):
            material = True
    return "material" if material else "repair"


def partition_revision_steps(
    previous: TaskPlanV2 | TaskPlanV3,
    proposed: TaskPlanV2 | TaskPlanV3,
    *,
    verified_step_ids: Iterable[str] = (),
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return ``(unaffected_verified, invalidated)`` across a v6 plan revision.

    A verified step stays unaffected only when its own canonical step definition
    is byte-identical to ``previous``, every ancestor in ``proposed`` is too, and
    plan-level goal/summary/constraints did not move — or, for ``TaskPlanV3``
    rolling-horizon archival, when the step was settled and explicitly archived
    into ``milestone.archived_step_ids`` while goal and constraints stayed intact.
    Any changed step or descendant of a changed step is invalidated.
    """
    goal_or_constraints_changed = (
        proposed.goal != previous.goal
        or proposed.constraints != previous.constraints
    )
    plan_level_changed = goal_or_constraints_changed or proposed.summary != previous.summary
    prior_steps = {step.id: step for step in previous.steps}
    new_steps = {step.id: step for step in proposed.steps}
    archived_ids = (
        {
            archived_id
            for milestone in proposed.milestones
            for archived_id in milestone.archived_step_ids
        }
        if isinstance(proposed, TaskPlanV3)
        else set()
    )
    verified = [step_id for step_id in verified_step_ids if isinstance(step_id, str)]
    verified_set = set(verified)
    affected_cache: dict[str, bool] = {}

    def _is_affected(step_id: str) -> bool:
        cached = affected_cache.get(step_id)
        if cached is not None:
            return cached
        if step_id in archived_ids and step_id in verified_set and not goal_or_constraints_changed:
            affected_cache[step_id] = False
            return False
        if plan_level_changed:
            affected_cache[step_id] = True
            return True
        new = new_steps.get(step_id)
        old = prior_steps.get(step_id)
        if new is None or old is None or canonical_plan_bytes(new) != canonical_plan_bytes(old):
            affected_cache[step_id] = True
            return True
        affected = any(_is_affected(dep) for dep in new.dependencies)
        affected_cache[step_id] = affected
        return affected

    kept = tuple(
        step_id
        for step_id in verified
        if step_id in new_steps and not _is_affected(step_id)
    )
    kept_set = set(kept)
    invalidated = tuple(
        dict.fromkeys(
            [
                *(
                    step_id
                    for step_id in verified
                    if step_id not in kept_set and step_id not in archived_ids
                ),
                *(step.id for step in proposed.steps if _is_affected(step.id)),
            ]
        )
    )
    return kept, invalidated


def _attempt_ceiling_allows(progress: TaskProgress, step_id: str, ceilings) -> bool:
    """The shared per-step attempt ceiling, one initial attempt plus repairs.

    The import stays local so this switcher keeps its module imports contract
    only: the ceiling lives with the task clocks, not beside them.
    """
    from .clock import attempt_ceiling_allows

    return attempt_ceiling_allows(progress, step_id, limits=ceilings)


def _all_verified(progress: TaskProgress) -> bool:
    """Only verified work covers a step: a user's skip is never verified success."""
    return bool(progress.step_ids) and set(progress.step_ids) <= set(
        progress.verified_steps
    )


def _next_unverified(progress: TaskProgress) -> str | None:
    """The next step still owed work, skipping steps the user chose to skip.

    Skipped steps stay unverified, so they are never selected for work again;
    what still has to run is decided from the plan order.
    """
    settled = set(progress.verified_steps) | set(progress.skipped_steps)
    for step_id in progress.step_ids:
        if step_id not in settled:
            return step_id
    return None


def _dependency_gap(progress: TaskProgress, step_id: str) -> str | None:
    """A dependency of this step that verified work does not cover.

    The projection groups work per step with its dependency edges, so the
    exact unvalidated input is named when the caller passes one; a bare
    ``TaskProgress`` only pins plan order, where every earlier step is a
    dependency. A step whose dependency was skipped (or never verified) has
    an input nothing validated: continuing there would execute on unvalidated
    inputs, which stays a wait or a visible plan revision instead.
    """
    verified = set(progress.verified_steps)
    steps = getattr(progress, "steps", ())
    if steps:
        for step in steps:
            if step.id != step_id:
                continue
            for dependency in step.depends_on:
                if dependency not in verified:
                    return dependency
        return None
    for previous in progress.step_ids:
        if previous == step_id:
            break
        if previous not in verified:
            return previous
    return None


def _unverified_result(progress: TaskProgress) -> str | None:
    verified = set(progress.verified_steps)
    for step_id in progress.step_ids:
        if step_id in verified:
            continue
        if any(
            attempt.step_id == step_id and attempt.status == "succeeded"
            for attempt in progress.attempts
        ):
            return step_id
    return None


def _verify_or_stop(progress: TaskProgress, reason: str) -> TaskAction:
    step_id = _unverified_result(progress) or _next_unverified(progress)
    if step_id is None:
        return _stop(reason)
    return _step_action("verify", step_id, "verify committed step evidence")


def _continue(progress: TaskProgress) -> TaskAction:
    result_step = _unverified_result(progress)
    if result_step is not None:
        return _step_action("verify", result_step, "verify committed step evidence")
    step_id = _next_unverified(progress)
    if step_id is None:
        if _all_verified(progress):
            return TaskAction(kind="finish", reason="all required steps are verified")
        if set(progress.step_ids) <= set(progress.verified_steps) | set(
            progress.skipped_steps
        ):
            return _stop("skipped work leaves required deliverables uncovered")
        return _stop("there is no eligible step to execute")
    gap = _dependency_gap(progress, step_id)
    if gap is not None:
        if gap in set(progress.skipped_steps):
            return _wait(
                "a skipped dependency leaves this step's required inputs unvalidated"
            )
        return _step_action("execute", gap, "execute the dependency first")
    return _step_action("execute", step_id, "execute the next verified plan step")


def _classification_action(assessment: TaskAssessment) -> TaskAction | None:
    """What an assessment's classification alone decides.

    A run that has no plan yet (revision 0) is judged by what its first
    assessment says: a greeting stops, a clarification parks focused input, a
    blocker asks for what it needs. A run that already has a plan keeps the
    status-first order, so a cancelled or blocked task is never revived.
    """
    if assessment.classification == "blocked":
        if assessment.missing_information:
            return _wait("a blocker requires user input")
        return _stop("the task is blocked by terminal evidence")
    if assessment.classification == "clarification":
        return _wait("a clarification is required")
    if assessment.classification == "informational":
        return _stop("informational submissions do not execute planned work")
    return None


def select_action(
    progress: TaskProgress,
    assessment: TaskAssessment | None,
    *,
    policy_allows: bool,
    budget_allows: bool,
    limits: TaskLimits | None = None,
    mode: str | None = None,
) -> TaskAction:
    """Select exactly one eligible action without inferring or dispatching.

    `limits` lets the caller pass the effective ceilings it validated with the
    budget instead of the contract defaults; it narrows a ceiling only.
    `mode` is the mode this run captured at admission: a Copilot run must
    confirm a proposed plan before any step executes, an Auto run advances
    only because its caller already validated the policy that permits this
    transition. No mode means the caller owns the gate, which is what every
    pre-v5 switch does.
    """
    ceilings = limits if limits is not None else _LIMITS
    if mode is not None and mode not in {"auto", "copilot"}:
        raise ValueError("mode must be auto or copilot")
    if not policy_allows:
        return _stop("policy does not allow this transition")
    if not budget_allows:
        return _stop("the task budget does not allow this transition")

    if progress.pending_decision is not None:
        wait_kind = (
            "configuration"
            if progress.pending_decision.kind == "configuration"
            else "decision"
        )
        return _wait("a pending decision must be resolved", wait_kind=wait_kind)
    if progress.status == "waiting":
        return _wait("the task is waiting for durable input")

    if assessment is not None and progress.current_revision == 0:
        decided = _classification_action(assessment)
        if decided is not None:
            return decided

    if progress.status in _TERMINAL_STATUSES:
        return _stop(f"the task is {progress.status} and cannot advance")
    # A model that calls the work a denied, policy or budget failure outranks
    # the durable uncertainty: those failures stop, they do not park a choice.
    if assessment is not None and assessment.failure in _UNSAFE_FAILURES:
        return _stop("denied, policy or budget failures never replay")
    if has_open_uncertainty(progress):
        return _wait(
            "work may have dispatched without a settled result",
            wait_kind="decision",
        )
    if progress.last_disposition in _UNSAFE_DISPOSITIONS:
        return _stop("the last disposition forbids new dispatch")

    if assessment is not None:
        decided = _classification_action(assessment)
        if decided is not None:
            return decided
        if assessment.failure == "uncertain":
            return _wait(
                "an uncertain failure needs the durable recovery choice",
                wait_kind="decision",
            )
        if assessment.failure in _UNSAFE_FAILURES:
            return _stop("denied, policy or budget failures never replay")
        if assessment.failure == "known":
            step_id = assessment.step_id or _next_unverified(progress)
            if step_id is None or step_id not in progress.step_ids:
                return _stop("no bounded step can be repaired")
            if step_id in progress.verified_steps:
                return _stop("verified steps are not repaired")
            if step_id in set(progress.skipped_steps):
                return _stop("a step the user skipped is not repaired here")
            if (
                progress.counters.repairs_by_step.get(step_id, 0)
                >= ceilings.max_repairs_per_step
            ):
                return _stop("the step repair ceiling is exhausted")
            if _repair_made_no_progress(progress, step_id):
                return _stop("the same evidence repeated without progress")
            if not _attempt_ceiling_allows(progress, step_id, ceilings):
                return _stop("the step attempt ceiling is exhausted")
            return _step_action("repair", step_id, "repair a known, bounded failure")
        if assessment.failure == "material":
            return TaskAction(
                kind="revise",
                reason="a material revision requires a new validated plan",
            )
        if (
            progress.last_disposition == "known_failure"
            or progress.last_disposition == "material_revision"
        ):
            return _stop("the recorded disposition requires a specific assessment")

    if progress.status == "verification_pending":
        return _verify_or_stop(progress, "there is no step left to verify")
    if progress.status == "completed":
        if _all_verified(progress):
            return TaskAction(kind="finish", reason="all required steps are verified")
        return _verify_or_stop(progress, "completion is not yet verified")

    if progress.last_disposition in {"known_failure", "material_revision"}:
        return _stop("the recorded disposition requires an assessment")

    if (
        mode == "copilot"
        and progress.status == "planned"
        and _next_unverified(progress) is not None
    ):
        return _wait(
            "a proposed plan requires confirmation before any step runs",
            wait_kind="decision",
        )

    return _continue(progress)
