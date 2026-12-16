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

from ...capabilities.catalog import list_capability_manifests
from ...capabilities.contracts import CapabilityDescriptor, CapabilityRef
from ...capabilities.definitions import get_tool_definition, get_tool_definition_by_id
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
    format_selected_attachments,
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
from ..tasks.memory import read_working_memory, render_working_memory_prompt
from ..tasks.models import TaskPlanRecord
from ..tasks.routing import _requires_mutating_gate, _step_risk_tier, classify_revision
from ..tasks.state import _project as project_task_progress
from ..tasks.state import save_plan
from ..tasks.task_context import TaskExecutionContext
from ..tasks.v6_contracts import (
    TaskPlanV2,
    TaskPlanV3,
    parse_canonical_plan,
    read_canonical_plan,
)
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
        "summary, constraints, milestones (required rolling-horizon list of 1..12 objects with "
        "id, title, phase in explore|inspect|act|verify|synthesize, optional status in "
        "pending|active|completed|skipped, and optional archived_step_ids) "
        "and steps. Each step names id, title, optional intent, optional milestone_id "
        "(one declared milestone id), optional profile_id "
        "(an available sandbox profile when profile_required=true), capability (one of {capabilities}), "
        "input_names (when used, ONLY names of the admitted artifacts above), "
        "runtime_params (optional JSON object for query, URL, or parameter arguments), "
        "optional execution_mode (single or for_each, default single), "
        "optional for_each (required when execution_mode is for_each: source_step_id, "
        "items_path, item_binding, max_items 1..20, on_item_error skip|fail), "
        "dependencies (ids of earlier steps), input_selectors (objects with exactly step_id and "
        "alias), output_aliases and reviewed_checks."
    ),
    (
        "The step key set is closed: a step may name only the keys listed above and "
        "nothing else. Never depends_on, expected_outputs or completion_checks."
    ),
    (
        "An input_names entry names ONLY an admitted artifact - the display name above or its "
        "artifact:<id>:<sha> token - never a message: or operation: token: those "
        "cite the turn in prose, and the validator resolves an input against the "
        "admitted artifacts exactly once. Pass query, URL, or parameter arguments in "
        "runtime_params (matching the capability's parameters), never in input_names. "
        "A step that consumes an earlier step's output names that producer and alias in "
        "input_selectors instead."
    ),
    (
        "Follow each capability's declared Tier-1 traits: declare at most max_output_aliases "
        "entries in output_aliases (referenced by output_alias or input_selectors, never "
        "input_names or evidence_ref). When a capability declares requires_prior_read=true "
        "and consumes an earlier step via input_selectors, select a producer step whose "
        "capability has produces_artifact=true. Set profile_id only when profile_required=true. "
        "Use execution_mode=for_each with a bounded for_each spec only when fanning out over "
        "an earlier step whose exposes_iterable_path is not none, where item_binding is a JSON "
        'object mapping a target capability parameter key to "$item" or "$item.<field>" '
        '(e.g., {{"<param>": "$item"}}). '
        "For web research tasks, do not blindly for_each-fetch every search result; prefer a "
        "rolling-horizon search frontier first so follow-up single web_fetch steps pick at most "
        "the 2 most relevant and trustworthy source URLs after reviewing search snippets (or "
        "cap for_each max_items to 2 when direct fan-out is required). "
        "When verification_mode is execution_outcome or observation_schema, leave "
        "reviewed_checks empty ([]) unless explicit output criteria are required; reserve "
        "reviewed_checks for explicit checks such as json_shape, required_keys, "
        "image_structure, numeric_value, or predicated semantic."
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


def _capability_descriptor_for_ref(ref: CapabilityRef) -> tuple[bool, CapabilityDescriptor | None]:
    """Resolve a pinned capability ref to (model_selectable, CapabilityDescriptor)."""
    manifests_by_id = {
        (item.id, item.version, item.manifest_digest): item
        for item in list_capability_manifests()
    }
    manifest = manifests_by_id.get((ref.id, ref.version, ref.manifest_digest))
    try:
        entry = (
            get_tool_definition(manifest)
            if manifest is not None
            else get_tool_definition_by_id(ref.id)
        )
    except LookupError:
        return True, None
    return entry.model_selectable, entry.to_descriptor()


_SCHEMA_TYPE_NAMES = {
    "integer": "int",
    "string": "str",
    "boolean": "bool",
    "number": "number",
    "array": "array",
    "object": "object",
}


def _resolve_schema_node(node: dict, defs: dict, seen: frozenset[str] = frozenset()) -> dict:
    ref = node.get("$ref")
    if isinstance(ref, str):
        for prefix in ("#/$defs/", "#/definitions/"):
            if ref.startswith(prefix):
                name = ref[len(prefix) :]
                if name not in seen and isinstance(defs.get(name), dict):
                    resolved = _resolve_schema_node(defs[name], defs, seen | {name})
                    # Preserve local constraints (never description/usage_notes).
                    return {**resolved, **{k: v for k, v in node.items() if k != "$ref"}}
    return node


def _format_range(
    lo: float | None,
    ex_lo: float | None,
    hi: float | None,
    ex_hi: float | None,
    *,
    prefix: str = "",
) -> str | None:
    if lo is not None and hi is not None:
        return f"{prefix}{lo}..{hi}"
    parts: list[str] = []
    if lo is not None:
        parts.append(f"{prefix}>={lo}")
    elif ex_lo is not None:
        parts.append(f"{prefix}>{ex_lo}")
    if hi is not None:
        parts.append(f"{prefix}<={hi}")
    elif ex_hi is not None:
        parts.append(f"{prefix}<{ex_hi}")
    return ",".join(parts) if parts else None


def _format_schema_type(node: dict, defs: dict, seen: frozenset[str] = frozenset()) -> str:
    node = _resolve_schema_node(node, defs, seen)
    if "const" in node:
        return f"const={json.dumps(node['const'])}"

    branches = node.get("anyOf") or node.get("oneOf")
    if isinstance(branches, list) and branches:
        parts: list[str] = []
        has_null = False
        for branch in branches:
            if not isinstance(branch, dict):
                continue
            resolved = _resolve_schema_node(branch, defs, seen)
            if resolved.get("type") == "null":
                has_null = True
                continue
            rendered = _format_schema_type(resolved, defs, seen)
            if rendered and rendered not in parts:
                parts.append(rendered)
        if has_null and "null" not in parts:
            parts.append("null")
        return "|".join(parts) or "any"

    schema_type = node.get("type")
    if isinstance(schema_type, list):
        type_label = "|".join(_SCHEMA_TYPE_NAMES.get(str(t), str(t)) for t in schema_type)
    elif isinstance(schema_type, str):
        if schema_type == "array":
            items = node.get("items")
            item_desc = (
                _format_schema_type(items, defs, seen) if isinstance(items, dict) else "any"
            )
            type_label = f"array[{item_desc}]"
        else:
            type_label = _SCHEMA_TYPE_NAMES.get(schema_type, schema_type)
    else:
        type_label = ""

    details: list[str] = []
    num_range = _format_range(
        node.get("minimum"),
        node.get("exclusiveMinimum"),
        node.get("maximum"),
        node.get("exclusiveMaximum"),
    )
    if num_range:
        details.append(num_range)
    len_range = _format_range(node.get("minLength"), None, node.get("maxLength"), None, prefix="len ")
    if len_range:
        details.append(len_range)
    items_range = _format_range(node.get("minItems"), None, node.get("maxItems"), None, prefix="items ")
    if items_range:
        details.append(items_range)

    enum_values = node.get("enum")
    if isinstance(enum_values, list) and enum_values:
        enum_str = "|".join(str(v) for v in enum_values)
        if not type_label and not details:
            return f"enum({enum_str})"
        details.append(f"enum={enum_str}")

    base = type_label or "any"
    return f"{base}({', '.join(details)})" if details else base


def _format_input_schema_params(input_schema: dict | None) -> str:
    """Format compact Tier-1 parameter constraints from JSON Schema without descriptions."""
    if not isinstance(input_schema, dict):
        return "none"
    props = input_schema.get("properties")
    if not isinstance(props, dict) or not props:
        return "none"
    defs = input_schema.get("$defs") or input_schema.get("definitions") or {}
    if not isinstance(defs, dict):
        defs = {}
    required = {
        item for item in (input_schema.get("required") or ()) if isinstance(item, str)
    }
    entries: list[str] = []
    for name, prop_schema in props.items():
        if not isinstance(name, str):
            continue
        opt = "" if name in required else "?"
        type_desc = (
            _format_schema_type(prop_schema, defs)
            if isinstance(prop_schema, dict)
            else "any"
        )
        entries.append(f"{name}{opt}:{type_desc}")
    return "; ".join(entries) or "none"


def _tier1_capability_catalog(
    execution,
) -> tuple[str, tuple[str, ...]]:
    """Return (comma_joined_ids, Tier-1 capability summary lines) for allowed_capabilities."""
    selectable_ids: list[str] = []
    catalog_lines: list[str] = []
    for ref in sorted(execution.allowed_capabilities, key=lambda item: item.id):
        selectable, descriptor = _capability_descriptor_for_ref(ref)
        if not selectable:
            continue
        selectable_ids.append(ref.id)
        if descriptor is None:
            catalog_lines.append(f"- {ref.id}")
            continue
        iterable = descriptor.io_traits.exposes_iterable_path or "none"
        params = _format_input_schema_params(descriptor.input_schema)
        catalog_lines.append(
            f"- {descriptor.id}: {descriptor.summary} "
            f"[risk_tier={descriptor.risk_tier}, "
            f"produces_artifact={str(descriptor.io_traits.produces_artifact).lower()}, "
            f"max_output_aliases={descriptor.io_traits.max_output_aliases}, "
            f"requires_prior_read={str(descriptor.io_traits.requires_prior_read).lower()}, "
            f"exposes_iterable_path={iterable}, "
            f"verification_mode={descriptor.verification_mode}, "
            f"profile_required={str(descriptor.profile_requirement.required).lower()}, "
            f"params={params}]"
        )
    header = (
        ("Admitted capability catalog (Tier-1 summaries):", *catalog_lines)
        if catalog_lines
        else ("Admitted capability catalog (Tier-1 summaries): none.",)
    )
    return (", ".join(selectable_ids) or "none"), header


def _draft_prompt(
    runtime: SessionRuntime,
    catalog: EvidenceCatalog,
    *,
    working_memory_prompt: str = "",
    existing_plan: TaskPlanV2 | TaskPlanV3 | None = None,
    revision_reason: str | None = None,
    verified_archive_ids: tuple[str, ...] = (),
) -> str:
    """The one question the planning stage asks, in the conversation shape."""
    capabilities, tier1_lines = _tier1_capability_catalog(runtime.execution)
    citations = render_stage_prompt(catalog, purpose="draft_plan")
    attached = format_selected_attachments(
        catalog, getattr(runtime.execution, "selected_artifacts", ()) or ()
    )
    lines = [
        "Stage: draft the executable plan for the admitted turn.",
        citations.prompt,
        *((attached,) if attached else ()),
        (
            "You are the planning stage of one continuing conversation run. "
            "Answer with text only, exactly one JSON object and no prose around it."
        ),
        *(
            line.format(capabilities=capabilities)
            for line in _DRAFT_ENVELOPE_LINES
        ),
        *tier1_lines,
        *_sandbox_profile_lines(runtime.execution),
    ]
    if not catalog.artifact_refs:
        lines.append(
            "This turn has zero admitted artifacts: omit input_names (or pass []) on every "
            "step; pass query, URL, or parameter arguments in runtime_params and wire "
            "prior step outputs via input_selectors."
        )
    if revision_reason:
        lines.append(f"Replan horizon reason: {revision_reason}")
    if isinstance(existing_plan, TaskPlanV3):
        lines.append(
            "Existing rolling-horizon milestones (preserve milestone IDs, mark completed "
            "milestones as completed, and list ONLY verified prior step IDs in archived_step_ids; "
            "never put failed or unverified step IDs in archived_step_ids—drop or replace them in steps):"
        )
        lines.append(
            "Verified archivable step IDs (allowed in archived_step_ids): "
            + (", ".join(verified_archive_ids) if verified_archive_ids else "none")
        )
        for milestone in existing_plan.milestones:
            archived = (
                ", ".join(milestone.archived_step_ids)
                if milestone.archived_step_ids
                else "none"
            )
            lines.append(
                f"- {milestone.id} [phase={milestone.phase}, status={milestone.status}, "
                f"archived_step_ids={archived}]: {milestone.title}"
            )
        lines.append(
            "Prior frontier steps: "
            + ", ".join(step.id for step in existing_plan.steps)
        )
    if working_memory_prompt:
        lines.append(working_memory_prompt)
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
        existing_plan: TaskPlanV2 | TaskPlanV3 | None = None
        working_memory_prompt = ""
        eligible_archive_ids: frozenset[str] = frozenset()
        verified_archive_ids: tuple[str, ...] = ()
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
                prior_row = (
                    db.query(TaskPlanRecord)
                    .filter_by(
                        task_id=existing_task.id,
                        revision=existing_task.current_revision,
                    )
                    .one_or_none()
                )
                existing_plan = read_canonical_plan(prior_row)
                progress = project_task_progress(db, existing_task)
                eligible_archive_ids = frozenset(
                    (set(progress.verified_steps) - set(progress.skipped_steps))
                    | set(progress.archived_step_ids)
                )
                verified_archive_ids = tuple(sorted(eligible_archive_ids))
                working_memory_prompt = render_working_memory_prompt(
                    read_working_memory(existing_task)
                )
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
        revision_reason = (state.get("task_cursor") or {}).get("revision_reason")
        prompt = _draft_prompt(
            runtime,
            catalog,
            working_memory_prompt=working_memory_prompt,
            existing_plan=existing_plan,
            revision_reason=(
                str(revision_reason) if isinstance(revision_reason, str) else None
            ),
            verified_archive_ids=verified_archive_ids,
        )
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
                    require_v3=True,
                )
                if isinstance(plan, TaskPlanV3):
                    invalid_archived = sorted(
                        {
                            archived_id
                            for milestone in plan.milestones
                            for archived_id in milestone.archived_step_ids
                        }
                        - eligible_archive_ids
                    )
                    if invalid_archived:
                        allowed = ", ".join(verified_archive_ids) or "none"
                        raise ProviderError(
                            "invalid_response",
                            safe_message=(
                                "archived_step_ids may list only verified prior steps "
                                f"({allowed}); remove unverified step(s): "
                                f"{', '.join(invalid_archived)}."
                            ),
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
            plan = parse_canonical_plan(raw_plan)
        except (ValueError, TypeError) as invalid:
            raise ProviderError("invalid_request", cause=invalid) from invalid
        session_factory = runtime.session_factory
        if session_factory is None:
            raise ProviderError("configuration_error")
        with session_factory() as db:
            existing_task = task_for_run(db, runtime.run_id)
            previous_plan: TaskPlanV2 | TaskPlanV3 | None = None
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
        mode = runtime.execution.task_context.mode
        revision_class = (
            None
            if new_turn_plan
            else (
                classify_revision(previous_plan, plan, mode=mode)
                if previous_plan is not None
                else None
            )
        )
        has_mutating_gate = any(
            _requires_mutating_gate(_step_risk_tier(step), mode=mode)
            for step in plan.steps
        )
        requires_gate = (
            revision_class == "expanded_scope"
            or has_mutating_gate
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
        plan = parse_canonical_plan(raw_plan)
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
