"""The planning stage of the one continuing conversation graph.

One canonical executable plan contract: the model drafts a plan, the server
validates it into one :class:`TaskPlanV2` over the admitted records, the
maintained writer stores exactly those canonical bytes, and every later
reader - execution and verification - reads the same document back. The
stage shares the interpretation stage's citation catalog: both render the
same tokens over the same admitted message and upload identities.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Callable

from pydantic import ValidationError

from ...providers.contracts import ChatMessage, ModelRequest
from ...providers.errors import ProviderError
from ...sandboxes.profiles import (
    MANAGED_PROFILE_IDS,
    eligible_profiles,
)
from ..sessions.context import build_session_context, build_stage_context
from ..sessions.eligibility import STATE_VERSION
from ..sessions.evidence import (
    EvidenceCatalog,
    EvidenceReferenceError,
    render_stage_prompt,
)
from ..sessions.runtime import SessionRuntime
from ..sessions.stages import (
    StageKey,
)
from ..sessions.state import ConversationEntry, ConversationState
from ..tasks.allowances import (
    WorkCharge,
    charge_dispatch_reservation,
    release_dispatch_reservations,
    settle_dispatch_reservations,
)
from ..tasks.inference import (
    _correction_prompt,
    _envelope,
    _unwrap,
    validate_plan_draft,
)
from ..tasks.models import TaskPlanRecord
from ..tasks.routing import classify_revision
from ..tasks.state import save_plan
from ..tasks.task_context import TaskExecutionContext
from ..tasks.v6_contracts import TaskPlanV2, read_canonical_plan
from ..tasks.v6_decisions import PROMPT_LIMIT
from ..tasks.v6_state import task_for_run
from .execution import _allowance_refusal

logger = logging.getLogger(__name__)


def _digest(value) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def _stage_key(
    entries: tuple[ConversationEntry, ...],
    runtime: SessionRuntime,
    catalog: EvidenceCatalog,
    *,
    purpose: str,
    surface: str,
    plan_revision: int = 1,
    attempt: int = 1,
) -> StageKey:
    """One stage's identity: the admitted context and the catalog it cites."""
    bound = [entry.model_dump(mode="json") for entry in entries]
    return StageKey(
        session_id=runtime.execution.session_id,
        epoch=runtime.execution.session_epoch,
        run_id=runtime.run_id,
        purpose=purpose,
        plan_revision=plan_revision,
        step_id=purpose,
        attempt=attempt,
        input_digest=_digest({"entries": bound, "surface": surface}),
        evidence_digest=_digest([item.model_dump(mode="json") for item in catalog.artifact_refs]),
        model_binding=json.dumps(runtime.model_binding, separators=(",", ":")),
    )


def _plan_refusal_code(error: Exception) -> str:
    if isinstance(error, EvidenceReferenceError):
        return "evidence_reference_invalid"
    message = str(getattr(error, "safe_message", "") or error).lower()
    if any(
        marker in message
        for marker in (
            "admitted catalog",
            "evidence reference",
            "output alias",
            "step_output",
            "step output",
            "csv_input",
            "declared input output",
        )
    ):
        return "evidence_reference_invalid"
    return "plan_invalid"


def _sandbox_profile_lines(execution) -> tuple[str, ...]:
    """The managed sandbox profiles this run may offer, with their metadata."""
    catalog = execution.profile_catalog
    eligible = eligible_profiles(catalog, MANAGED_PROFILE_IDS)
    if not eligible:
        return ()
    lines = ["Available sandbox profiles:"]
    for profile_id in eligible:
        meta = catalog.profiles[profile_id].metadata
        lines.append(
            f"- {profile_id} ({meta.label}): use for "
            f"{', '.join(meta.use_for) or 'general'}; limitations: "
            f"{', '.join(meta.limitations) or 'none'}"
        )
    return tuple(lines)


#: The draft envelope in static pieces so a credential-free unit test can assert
#: the contract without building a SessionRuntime. ``{capabilities}`` is the only
#: hole the prompt fills in. The step keys it names are exactly ``_DRAFT_STEP_KEYS``
#: in inference.py, and the set is stated as CLOSED: the validator refuses any step
#: key outside it, so an unnamed key (or a v5 spelling such as ``depends_on``) turns
#: a good plan into ``plan_invalid``.
#:
#: The lines after the key set close the two drifts the dev stack hit on a chart
#: turn ("draw image of a bar chart for avg temperature with this data <url>"):
#: the model answered with the admitted ``message:`` token as an ``input_names``
#: entry, which ``_resolve_input_name`` refuses because it resolves inputs against
#: the admitted artifacts exactly once (that refusal surfaced as
#: ``evidence_reference_invalid``); and it drafted a ``numeric_value`` check for a
#: request that stated no output file and no answer key, so ``_request_binding``
#: answered None and the check abstained (``plan_invalid``). Both doors stay
#: fail-closed: the prompt states the contract the door already enforces.
_DRAFT_ENVELOPE_LINES = (
    (
        "Its only top-level key is plan, whose value names goal (a brief restatement "
        "using the user's request terms; put step/implementation details in summary), "
        "summary, constraints "
        "and steps. Each step names id, title, optional intent, optional profile_id "
        "(an available sandbox profile), capability (one of {capabilities}), "
        "input_names (when used, only names of the admitted artifacts above), dependencies (ids of "
        "earlier steps), input_selectors (objects with exactly step_id and "
        "alias), output_aliases and reviewed_checks."
    ),
    (
        "The step key set is closed: a step may name only the keys listed above and "
        "nothing else. Never depends_on, expected_outputs or completion_checks."
    ),
    (
        "An input_names entry names only an admitted artifact - the display name above or its "
        "artifact:<id>:<sha> token - never a message: or operation: token: those "
        "cite the turn in prose, and the validator resolves an input against the "
        "admitted artifacts exactly once. A step that consumes an earlier step's output "
        "names that producer and alias in input_selectors instead."
    ),
    (
        "A step that consumes a file's bytes - python_execute or any CSV work - "
        "selects an earlier workspace_read_file step, never the step that only stored it: "
        "the read step's capability is workspace_read_file, its input_names "
        "name the admitted artifact or its input_selectors name the earlier step's alias, "
        "and it publishes an output alias of its own. The consuming step's input_selectors "
        "then name that read step and that alias. A download is not a read "
        "origin, so a plan that runs python over a downloaded file plans download, then "
        "the workspace read, then the python step. A download_file or "
        "workspace_read_file step publishes a single file: declare at most one "
        "output_alias (referenced by output_alias or input_selectors, never "
        "input_names or evidence_ref), and leave reviewed_checks empty ([]) "
        "(row_count and date_coverage checks cannot verify CSV files without "
        "header/column disambiguation and halt as needs_input; reserve "
        "reviewed_checks for JSON or PNG outputs using json_shape, required_keys, "
        "image_structure, numeric_value, or predicated semantic checks)."
    ),
    (
        "A reviewed check is one FLAT object: criterion_id, required, kind as a bare "
        "word, and every kind except semantic names exactly one binding beside them - "
        "output_alias (one of the step's own output_aliases) or evidence_ref. semantic "
        "cites at least one binding instead: output_alias, evidence_ref, evidence_refs "
        "or input_names. Never nest the kind's fields inside kind or wrap a binding in a "
        "binding object. An image_structure check reads criterion_id chart_size, "
        "required true, kind image_structure, output_alias chart_png, minimum_width 800, "
        "minimum_height 500 as six flat keys. Each kind names only its own "
        "fields, and names the ones it needs: json_shape a non-empty required_keys "
        "(top-level keys of a JSON object, never a top-level array or nested-only item keys—for a list/table use a top-level wrapper key like top5); "
        "required_keys a non-empty keys (top-level JSON object keys); row_count integer minimum and maximum; "
        "date_coverage start and end; image_structure integer minimum_width and minimum_height "
        "at or below its own step's rendered canvas (figsize*dpi); "
        "semantic a non-empty question that a required one must pair with a reviewed predicate "
        "- one of equal_normalized|contains|set_inclusion|field_match|numeric_agree - at least "
        "one binding and that predicate's fields: contains left_path and expected_values, "
        "set_inclusion column and expected_values, equal_normalized and numeric_agree left_path "
        "and right_path, field_match left_path and right_path or right_column; never emit a "
        "required semantic check without a predicate (it cannot be verified and halts the run). "
        "numeric_value csv_input (one of the step's input_names), "
        "csv_column, csv_operation in count|sum|mean|min|max, json_path and output_alias. "
        "A check never names a literal numeric target."
    ),
    (
        "Name a numeric_value check only when the admitted request above states that "
        "question outright: exactly one operation word (mean/average, sum/total, "
        "min/minimum/lowest/smallest, max/maximum/highest/largest or count/many), the "
        "column named beside it, the one output file the request asked to write, and an "
        "explicit answer key (under key X or key: X). The plan never supplies it: "
        "a turn asking for a chart, an image or a summary gets no numeric_value check, so bind its check to image_structure, "
        "json_shape or semantic instead."
    ),
)


def _draft_prompt(runtime: SessionRuntime, catalog: EvidenceCatalog) -> str:
    """The one question the planning stage asks, in the conversation shape."""
    capabilities = ", ".join(sorted(ref.id for ref in runtime.execution.allowed_capabilities))
    citations = render_stage_prompt(catalog, purpose="draft_plan")
    lines = [
        "Stage: draft the executable plan for the admitted turn.",
        citations.prompt,
        (
            "You are the planning stage of one continuing conversation run. "
            "Answer with text only, exactly one JSON object and no prose around it."
        ),
        *(
            line.format(capabilities=capabilities)
            for line in _DRAFT_ENVELOPE_LINES
        ),
        *_sandbox_profile_lines(runtime.execution),
    ]
    if not catalog.artifact_refs:
        lines.append(
            "This turn has zero admitted artifacts: omit input_names (or pass []) on every "
            "step and wire downloaded or produced files strictly via input_selectors."
        )
    return "\n".join(lines)


def build_nodes(
    *,
    runtime_factory: Callable[[], SessionRuntime],
    corrections: int = 0,
) -> dict[str, Callable]:
    """The named stage nodes this module owns, over one live runtime factory."""
    if not isinstance(corrections, int) or isinstance(corrections, bool) or corrections < 0:
        raise ValueError("corrections must not be negative")

    def draft_plan(state: dict) -> dict:
        runtime = runtime_factory()
        entries = tuple(
            ConversationEntry.model_validate_json(json.dumps(item))
            for item in state.get("entries") or ()
        )
        session_factory = runtime.session_factory
        if session_factory is None:
            raise ProviderError("configuration_error")
        # The planning stage names its evidence from the durable ledger: a
        # runtime without one cannot say which admitted turn it plans, so it
        # refuses before any model call rather than guessing an identity.
        ledger = session_factory()
        if ledger is None:
            raise ProviderError("configuration_error")
        conversation_state = ConversationState(
            session_id=runtime.execution.session_id,
            conversation_id=runtime.execution.task_context.conversation_id,
            project_id=runtime.execution.task_context.project_id,
            epoch=runtime.execution.session_epoch,
            graph_version=6,
            state_version=STATE_VERSION,
            entries=entries,
            input_frontier=runtime.execution.input_frontier,
            artifact_refs=runtime.execution.selected_artifacts,
        )
        with ledger as db:
            existing_task = task_for_run(db, runtime.run_id)
            if existing_task is not None and existing_task.current_revision >= 1:
                # Dynamic revision: build a fresh StageContext over current
                # committed evidence instead of replaying interpret's stale ref.
                # A pre-plan clarification shell (digest None, no plan row) is
                # the same lane: the maintained writer fills the NEXT revision,
                # so the shell's first plan lands on the task it already owns.
                next_revision = existing_task.current_revision + 1
                task_id = existing_task.id
                stage_context = build_stage_context(
                    db,
                    state=conversation_state,
                    runtime=runtime,
                    purpose="plan",
                    input_ref=None,
                )
            else:
                input_ref = (state.get("cursor") or {}).get("stage_input_ref")
                if input_ref is None:
                    raise ProviderError(
                        "configuration_error",
                        safe_message=(
                            "this stage was not handed the admitted receipt its "
                            "interpretation committed."
                        ),
                    )
                next_revision = 1
                stage_context = build_stage_context(
                    db,
                    state=conversation_state,
                    runtime=runtime,
                    purpose="plan",
                    input_ref=input_ref,
                )
                task_id = uuid.uuid5(
                    runtime.execution.session_id,
                    f"task:{stage_context.catalog.admitted_message_ids[0]}",
                )
        catalog = stage_context.catalog
        prompt = _draft_prompt(runtime, catalog)
        # A post-task replanning turn (revision > 1) owes the task's cumulative
        # allowance beside the run budget the stage door pays; a pre-task rev-1
        # draft has no task allowance pinned yet and stays on the run budget.
        charge_task_allowance = existing_task is not None
        stage_key = _stage_key(
            entries,
            runtime,
            catalog,
            purpose="draft_plan",
            surface=prompt,
            plan_revision=next_revision,
        )

        class Unreadable(Exception):
            def __init__(self, code: str, error: ProviderError, raw_text: str) -> None:
                self.code = code
                self.error = error
                self.raw_text = raw_text
                super().__init__(error.safe_message)

        correction_messages: list[ChatMessage] = []

        def build_request():
            base = build_session_context(
                conversation_state,
                execution=runtime.execution,
                model_config=runtime.model_config,
                active_run_id=runtime.run_id,
                episode_run_ids=getattr(runtime, "episode_run_ids", ()),
            )
            return ModelRequest(
                messages=base.messages
                + (ChatMessage(role="user", content=prompt),)
                + tuple(correction_messages),
                max_output_tokens=runtime.model_config.limits.max_output_tokens,
                tools=(),
                tool_choice="none",
            )

        def parse(generated):
            text = generated if isinstance(generated, str) else _text_of(generated)
            try:
                draft = _unwrap(_envelope(text).get("plan"), "plan")
                plan = validate_plan_draft(
                    draft,
                    task_id=task_id,
                    revision=next_revision,
                    execution=runtime.execution,
                    catalog=catalog,
                )
            except (ProviderError, EvidenceReferenceError) as refused:
                error = (
                    refused
                    if isinstance(refused, ProviderError)
                    else ProviderError(
                        "invalid_response",
                        safe_message=str(refused),
                        cause=refused,
                    )
                )
                raise Unreadable(_plan_refusal_code(refused), error, text) from refused
            return {"plan": plan.model_dump(mode="json"), "task_id": str(task_id)}

        # One charge scope per revision: the maintained key re-admits a
        # correction retry as a replay, never a second tally.
        draft_scope = f"draft_plan:{next_revision}"

        def admit(_request) -> None:
            if not charge_task_allowance:
                return
            with runtime.session_factory() as db:
                try:
                    charge_dispatch_reservation(
                        db,
                        claim=runtime.claim,
                        task_id=task_id,
                        step_id=draft_scope,
                        attempt_ordinal=1,
                        phase="model_turn",
                        charge=WorkCharge(model_turns=1),
                    )
                    db.commit()
                except ValueError as blocked:
                    db.rollback()
                    raise _allowance_refusal(blocked) from blocked

        def settle_draft() -> None:
            if not charge_task_allowance:
                return
            with runtime.session_factory() as db:
                settle_dispatch_reservations(
                    db,
                    claim=runtime.claim,
                    task_id=task_id,
                    step_id=draft_scope,
                    attempt_ordinal=1,
                )
                db.commit()

        def release_draft() -> None:
            if not charge_task_allowance:
                return
            with runtime.session_factory() as db:
                release_dispatch_reservations(
                    db,
                    claim=runtime.claim,
                    task_id=task_id,
                    step_id=draft_scope,
                    attempt_ordinal=1,
                )
                db.commit()

        payload = None
        for attempt in range(corrections + 1):
            try:
                payload = runtime.run_stage(
                    "draft_plan",
                    build_request,
                    key=stage_key,
                    parse=parse,
                    before=admit,
                )
                settle_draft()
                break
            except Unreadable as refused:
                logger.warning(
                    "draft_plan refused (run_id=%s, attempt=%s, code=%s): %s (cause=%r)",
                    runtime.run_id,
                    attempt,
                    refused.code,
                    refused.error.safe_message,
                    refused.error.cause,
                )
                if attempt >= corrections:
                    # The draft is not one this stage declares: the turn ends
                    # truthfully with no task row and no dispatch.
                    settle_draft()
                    return {
                        "cursor": {
                            "stage": "refusal",
                            "run_id": str(runtime.run_id),
                            "refusal_code": refused.code,
                        },
                        "refusal_code": refused.code,
                        "task_id": None,
                        "plan": None,
                    }
                if refused.raw_text.strip():
                    correction_messages.append(
                        ChatMessage(role="assistant", content=refused.raw_text)
                    )
                correction_messages.append(
                    ChatMessage(role="user", content=_correction_prompt(refused.error))
                )
            except ProviderError:
                release_draft()
                raise
        return {
            "task_id": payload["task_id"],
            "plan": payload["plan"],
            "cursor": {
                "stage": "publish_plan",
                "run_id": str(runtime.run_id),
                # Forwarded so publish_plan knows whether this revision came
                # from a fresh user turn (anytime replanning) or from a mid-turn
                # revise, which still owes the previous plan's step set. Only
                # interpretation says so: it stamps ``new_turn_plan`` beside the
                # receipt it commits. A cursor that merely carries a
                # ``stage_input_ref`` does not claim a fresh turn - an extending
                # run keeps one run_id whose plan revisions evolve 1..n, and the
                # stage replays that stale ref only as an admission pointer
                # (draft_plan builds a fresh StageContext for it), so the
                # revision still owes the previous plan's step set and has to be
                # classified.
                "new_turn_plan": bool(
                    (state.get("cursor") or {}).get("new_turn_plan")
                ),
            },
        }

    def publish_plan(state: dict) -> dict:
        runtime = runtime_factory()
        raw_plan = state.get("plan")
        raw_task_id = state.get("task_id")
        if not raw_plan or not raw_task_id:
            raise ProviderError("configuration_error")
        try:
            plan = TaskPlanV2.model_validate_json(json.dumps(raw_plan))
        except ValidationError as invalid:
            raise ProviderError("invalid_request", cause=invalid) from invalid
        session_factory = runtime.session_factory
        if session_factory is None:
            raise ProviderError("configuration_error")
        with session_factory() as db:
            existing_task = task_for_run(db, runtime.run_id)
            previous_plan: TaskPlanV2 | None = None
            if existing_task is not None and existing_task.current_revision >= 1:
                prior_row = (
                    db.query(TaskPlanRecord)
                    .filter_by(
                        task_id=existing_task.id,
                        revision=existing_task.current_revision,
                    )
                    .one_or_none()
                )
                previous_plan = read_canonical_plan(prior_row)
                expected_revision = existing_task.current_revision
                context = TaskExecutionContext.from_admitted(
                    run_id=runtime.run_id,
                    execution=runtime.execution,
                    task_id=existing_task.id,
                    plan_revision=existing_task.current_revision,
                    plan_digest=prior_row.digest if prior_row is not None else None,
                )
            else:
                expected_revision = 0
                context = TaskExecutionContext.from_admitted(
                    run_id=runtime.run_id,
                    execution=runtime.execution,
                    task_id=None,
                    plan_revision=0,
                )
            new_turn_plan = bool((state.get("cursor") or {}).get("new_turn_plan"))
            projection = save_plan(
                db,
                runtime.claim,
                plan,
                expected_revision=expected_revision,
                context=context,
                new_turn_plan=new_turn_plan,
            )
            db.commit()
        revision_class = (
            None
            if new_turn_plan
            else (
                classify_revision(previous_plan, plan)
                if previous_plan is not None
                else None
            )
        )
        mode = runtime.execution.task_context.mode
        requires_gate = (
            revision_class == "expanded_scope"
            or (revision_class == "material" and mode == "copilot")
            or (revision_class is None and mode == "copilot")
        )
        cursor = {
            "stage": "plan_gate" if requires_gate else "task_step",
            "run_id": str(runtime.run_id),
            "task_id": str(plan.task_id),
            "plan_revision": plan.revision,
        }
        if revision_class is not None:
            cursor["revision_class"] = revision_class
        if requires_gate:
            # A gated plan parks a durable approval wait instead of ending at a
            # stub stop: the cursor names the request kind and the bounded ask
            # the person reads, so ``prepare_wait`` lands it before the interrupt.
            cursor["wait_kind"] = "plan_confirmation"
            cursor["prompt"] = (
                f"Plan revision {plan.revision} for {plan.goal} is published and "
                f"awaits your approval: {', '.join(step.id for step in plan.steps)} "
                "are named but no tool ran and nothing was changed."
            )[:PROMPT_LIMIT]
        return {
            "task_id": str(plan.task_id),
            "plan": plan.model_dump(mode="json"),
            "task_cursor": {
                "step_index": 0,
                "verified": list(projection.verified_steps),
            },
            "cursor": cursor,
        }

    def plan_gate(state: dict) -> dict:
        """A Copilot plan or gated revision stops before dispatch until approved.

        Publication never enters execution on a gated plan/revision. The plan
        is published (the durable ledger carries it) and this stage ends the
        episode at the approval boundary: no step, operation or input binding
        is created, and nothing is dressed up as a result.
        """
        raw_plan = state.get("plan")
        if not raw_plan:
            raise ProviderError("configuration_error")
        plan = TaskPlanV2.model_validate_json(json.dumps(raw_plan))
        steps = ", ".join(step.id for step in plan.steps)
        revision_class = (state.get("cursor") or {}).get("revision_class")
        if revision_class is not None:
            return {
                "assistant_response": (
                    f"Plan revision {plan.revision} ({revision_class}) for "
                    f"{plan.goal} is published and waits for your approval: "
                    f"{steps} are named but no tool ran and nothing was changed."
                ),
                "finish_reason": (
                    "plan_approval_required"
                    if revision_class == "expanded_scope"
                    else "copilot_plan_waits"
                ),
                "cursor": None,
            }
        return {
            "assistant_response": (
                f"The plan for {plan.goal} is published and waits for your "
                f"approval: {steps} are named but no tool ran and nothing was "
                "changed."
            ),
            "finish_reason": "copilot_plan_waits",
            "cursor": None,
        }

    return {
        "draft_plan": draft_plan,
        "publish_plan": publish_plan,
        "plan_gate": plan_gate,
    }


def _text_of(result) -> str:
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        return str(result.get("text") or result.get("assistant_response") or "")
    return str(getattr(result, "text", None) or getattr(result, "assistant_response", "") or "")
