"""The v6 draft envelope must name the whole CLOSED step-key set.

Task 3 of the v6-native completion plan closes the prompt/validator drift that
made the wages-CSV prompt return ``plan_invalid``: the draft envelope showed a
subset of the validator's step keys, so a good plan answered with v5 spellings
(``depends_on``, ``expected_outputs``, ``completion_checks``) and the closed-set
check refused it. These units pin the envelope text itself, credential-free and
without a SessionRuntime, because the envelope is now one module-level tuple.

The honesty floors pinned here:

* Every key of ``_DRAFT_STEP_KEYS`` is named in the envelope, including the two
  the v5 prompt omitted (``dependencies`` and ``input_selectors``).
* The envelope states the step key set as CLOSED and names the v5 spellings the
  model kept emitting, so the model cannot answer with a foreign key.
* ``{capabilities}`` stays the envelope's only hole, filled from the runtime.

The two chart-turn drifts pinned here (same fail-closed doors, stated contract):

* Every ``input_names`` rule the door enforces is named: inputs resolve against
  admitted artifacts exactly once, so a ``message:``/``operation:`` token - which
  the citation surface shows the model right beside the artifacts - is a citation
  in prose, never an input.
* Every kind of ``_KIND_CHECK_KEYS``, every field each kind accepts and every
  word of ``_OPERATION_WORDS`` the numeric binder accepts is spelled out, so the
  model cannot draft a ``numeric_value`` check for a request that named no
  output file and no answer key, or a ``semantic``/``image_structure`` check
  missing the question and minimum dimensions the door demands.
* The envelope states the flat check shape (kind is a bare word, its fields sit
  beside it) and the read-origin rule: a consumer selects an earlier
  ``workspace_read`` step, because a download alone leaves the selected
  input without a committed read origin.
"""

from types import SimpleNamespace
from uuid import uuid4

from src.openship.capabilities.catalog import list_capability_manifests
from src.openship.capabilities.contracts import CapabilityRef
from src.openship.runs.nodes.planning import _DRAFT_ENVELOPE_LINES, _draft_prompt
from src.openship.runs.sessions.evidence import EvidenceCatalog, _catalog_digest
from src.openship.runs.tasks.inference import (
    _DRAFT_STEP_KEYS,
    _KIND_CHECK_KEYS,
    _OPERATION_WORDS,
)
from src.openship.sandboxes.profiles import reset_runtime_catalog, runtime_catalog


def _envelope_text() -> str:
    return "\n".join(_DRAFT_ENVELOPE_LINES)


def test_envelope_names_every_step_key_the_validator_allows() -> None:
    text = _envelope_text()
    unnamed = sorted(key for key in _DRAFT_STEP_KEYS if key not in text)
    assert unnamed == [], f"envelope omits {unnamed}"


def test_envelope_names_the_two_keys_v5_omitted() -> None:
    text = _envelope_text()
    assert "dependencies" in text, "the closed set allows dependencies"
    assert "input_selectors" in text, "the closed set allows input_selectors"
    assert "step_id" in text, "an input_selectors object names its step_id"
    assert "alias" in text, "an input_selectors object names its alias"


def test_envelope_states_the_dependencies_and_selector_shapes() -> None:
    text = _envelope_text()
    assert "ids of earlier steps" in text, "dependencies are ids, not titles"
    assert "exactly step_id and alias" in text, "selector keys are closed too"


def test_envelope_declares_the_step_key_set_closed() -> None:
    text = _envelope_text()
    assert "closed" in text, "the model must know the set admits nothing else"
    assert "nothing else" in text, "the closed set is stated, not implied"


def test_envelope_names_the_v5_spellings_it_refuses() -> None:
    text = _envelope_text()
    for foreign in ("depends_on", "expected_outputs", "completion_checks"):
        assert foreign in text, f"the envelope must refuse {foreign} by name"


def test_capabilities_is_the_only_hole_and_fills() -> None:
    text = _envelope_text()
    assert text.count("{capabilities}") == 1, "one capability hole, no more"
    filled = text.format(capabilities="csv.summarize, csv.filter")
    assert "{capabilities}" not in filled, "the hole is filled"
    assert "csv.summarize, csv.filter" in filled, "the allowed ids reach the model"


def test_envelope_keeps_message_tokens_out_of_input_names() -> None:
    text = _envelope_text()
    assert "never a message:" in text, "a message token cites, it is never an input"
    assert "operation:" in text, "an operation token is not an input either"
    assert "artifact:<id>:<sha>" in text, "an artifact input names its admitted token"


def test_envelope_names_every_reviewed_check_kind_the_door_accepts() -> None:
    text = _envelope_text()
    unnamed = sorted(kind for kind in _KIND_CHECK_KEYS if kind not in text)
    assert unnamed == [], f"envelope omits check kinds {unnamed}"


def test_envelope_states_the_numeric_binding_contract() -> None:
    text = _envelope_text()
    for phrase in ("explicit answer key", "under key", "output file", "column named beside it"):
        assert phrase in text, f"the numeric contract leaves {phrase} unstated"


def test_envelope_names_every_operation_word_the_binder_accepts() -> None:
    text = _envelope_text()
    missing = sorted(
        word
        for words in _OPERATION_WORDS.values()
        for word in words
        if word not in text
    )
    assert missing == [], f"envelope omits operation words {missing}"


def test_envelope_names_every_field_each_check_kind_accepts() -> None:
    text = _envelope_text()
    unnamed = sorted(
        f"{kind}.{field}"
        for kind, fields in _KIND_CHECK_KEYS.items()
        for field in fields
        if field not in text
    )
    assert unnamed == [], f"envelope omits check fields {unnamed}"


def test_envelope_states_descriptor_driven_rules_with_no_hardcoded_tools() -> None:
    text = _envelope_text()
    for hardcoded in ("download_file", "workspace_read", "python_execute"):
        assert hardcoded not in text, f"envelope must not hardcode tool {hardcoded}"
    for trait in (
        "max_output_aliases",
        "requires_prior_read",
        "produces_artifact",
        "profile_required",
        "verification_mode",
        "runtime_params",
    ):
        assert trait in text, f"envelope must state schema-driven rule for {trait}"


def test_draft_prompt_renders_tier1_catalog_without_hardcoded_tools() -> None:
    reset_runtime_catalog()
    manifest = next(
        item for item in list_capability_manifests() if item.id == "brave_web_search"
    )
    ref = CapabilityRef(
        id=manifest.id,
        version=manifest.version,
        manifest_digest=manifest.manifest_digest,
    )
    runtime = SimpleNamespace(
        execution=SimpleNamespace(
            allowed_capabilities=(ref,),
            profile_catalog=runtime_catalog(),
        )
    )
    session_id = uuid4()
    run_id = uuid4()
    catalog = EvidenceCatalog(
        session_id=session_id,
        run_id=run_id,
        admitted_message_ids=(),
        message_refs=(),
        artifact_refs=(),
        result_refs=(),
        digest=_catalog_digest(
            {
                "session_id": str(session_id),
                "run_id": str(run_id),
                "admitted_message_ids": [],
                "message_refs": [],
                "artifact_refs": [],
                "result_refs": [],
            }
        ),
    )
    prompt = _draft_prompt(runtime, catalog)
    for forbidden in ("download_file", "workspace_read", "python_execute"):
        assert forbidden not in prompt
    assert "brave_web_search:" in prompt
    assert "Search the public web with Brave Search." in prompt
    assert "risk_tier=read_only_external" in prompt
    assert "produces_artifact=false" in prompt
    assert "max_output_aliases=0" in prompt
    assert "requires_prior_read=false" in prompt
    assert "exposes_iterable_path=$.items[*].url" in prompt
    assert "verification_mode=execution_outcome" in prompt
    assert "profile_required=false" in prompt
    assert "Returns up to 10 ranked web search results" not in prompt
    assert "runtime_params" in prompt
    assert "zero admitted artifacts" in prompt


def test_envelope_bounds_image_structure_floors_to_the_step_canvas() -> None:
    text = _envelope_text()
    assert "minimum_width" in text, "the reviewed-check line still names the floor fields"
    assert "at or below its own step's rendered canvas" in text, (
        "an image_structure floor the code cannot render fails the judge honestly"
    )
    assert "(figsize*dpi)" in text, "the floor must match the code's figsize*dpi canvas"


def test_envelope_documents_for_each_and_milestones_and_replan_prompt() -> None:
    from src.openship.runs.tasks.memory import (
        MemoryFindingV1,
        WorkingMemoryV1,
        render_working_memory_prompt,
    )
    from src.openship.runs.tasks.v6_contracts import (
        MilestoneV3,
        TaskPlanV3,
        TaskStepV2,
    )

    text = _envelope_text()
    for key in ("execution_mode", "for_each", "milestones", "milestone_id"):
        assert key in text, f"envelope omits {key}"

    reset_runtime_catalog()
    manifest = next(
        item for item in list_capability_manifests() if item.id == "brave_web_search"
    )
    ref = CapabilityRef(
        id=manifest.id,
        version=manifest.version,
        manifest_digest=manifest.manifest_digest,
    )
    runtime = SimpleNamespace(
        execution=SimpleNamespace(
            allowed_capabilities=(ref,),
            profile_catalog=runtime_catalog(),
        )
    )
    session_id = uuid4()
    run_id = uuid4()
    catalog = EvidenceCatalog(
        session_id=session_id,
        run_id=run_id,
        admitted_message_ids=(),
        message_refs=(),
        artifact_refs=(),
        result_refs=(),
        digest=_catalog_digest(
            {
                "session_id": str(session_id),
                "run_id": str(run_id),
                "admitted_message_ids": [],
                "message_refs": [],
                "artifact_refs": [],
                "result_refs": [],
            }
        ),
    )
    prior_plan = TaskPlanV3(
        revision=1,
        goal="Find cheap refurbished Dell laptops",
        summary="Frontier 1 search",
        approved_capabilities=("brave_web_search",),
        max_risk_tier="read_only_external",
        milestones=(
            MilestoneV3(id="m1", title="Search listings", phase="explore", status="completed", archived_step_ids=()),
            MilestoneV3(id="m2", title="Fetch pages", phase="inspect", status="pending"),
        ),
        steps=(
            TaskStepV2(
                id="s1",
                title="Search web",
                milestone_id="m1",
                capability=ref,
                runtime_params={"query": "refurbished Dell laptop"},
            ),
        ),
    )
    mem_prompt = render_working_memory_prompt(
        WorkingMemoryV1(
            findings=(
                MemoryFindingV1(
                    id="s1:1:0",
                    step_id="s1",
                    source_url="https://deals.example/dell",
                    untrusted=True,
                    content="Dell Latitude $349",
                ),
            )
        )
    )
    prompt = _draft_prompt(
        runtime,
        catalog,
        working_memory_prompt=mem_prompt,
        existing_plan=prior_plan,
        revision_reason="Plan next frontier for pending milestones: m2",
    )
    assert "Replan horizon reason: Plan next frontier for pending milestones: m2" in prompt
    assert "Existing rolling-horizon milestones" in prompt
    assert "m1 [phase=explore, status=completed" in prompt
    assert "m2 [phase=inspect, status=pending" in prompt
    assert "Prior frontier steps: s1" in prompt
    assert '<untrusted_data source="https://deals.example/dell">' in prompt
    assert "Dell Latitude $349" in prompt


def test_envelope_requires_milestones_and_clarifies_for_each_item_binding() -> None:
    text = _envelope_text()
    filled = text.format(capabilities="brave_web_search, web_fetch")
    assert "optional milestones" not in filled
    assert "milestones (required rolling-horizon list of 1..12 objects" in filled
    assert "item_binding keys such as $item" not in filled
    assert 'item_binding is a JSON object mapping a target capability parameter key to "$item" or "$item.<field>"' in filled
    assert '{"<param>": "$item"}' in filled
    assert "at most the 2 most relevant and trustworthy source URLs" in filled


def test_tier1_catalog_renders_compact_input_schema_params_without_descriptions() -> None:
    from src.openship.runs.nodes.planning import _format_input_schema_params

    schema = {
        "type": "object",
        "required": ["url", "mode"],
        "description": "SHOULD_NOT_APPEAR",
        "usage_notes": "TIER2_LEAK_GUARD",
        "properties": {
            "url": {
                "type": "string",
                "minLength": 1,
                "maxLength": 2048,
                "description": "Secret property description",
            },
            "max_chars": {
                "type": "integer",
                "minimum": 256,
                "maximum": 8192,
                "usage_notes": "Secret property usage_notes",
            },
            "mode": {
                "type": "string",
                "enum": ["fast", "full"],
            },
            "tag": {
                "anyOf": [{"type": "string", "maxLength": 16}, {"type": "null"}],
            },
            "items": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "maxItems": 5,
            },
            "kind": {"const": "v1"},
        },
    }
    rendered = _format_input_schema_params(schema)
    assert "url:str(len 1..2048)" in rendered
    assert "max_chars?:int(256..8192)" in rendered
    assert "mode:str(enum=fast|full)" in rendered
    assert "tag?:str(len <=16)|null" in rendered
    assert "items?:array[str](items 1..5)" in rendered
    assert 'kind?:const="v1"' in rendered
    for forbidden in ("SHOULD_NOT_APPEAR", "TIER2_LEAK_GUARD", "Secret property"):
        assert forbidden not in rendered

    reset_runtime_catalog()
    fetch_manifest = next(
        item for item in list_capability_manifests() if item.id == "web_fetch"
    )
    ref = CapabilityRef(
        id=fetch_manifest.id,
        version=fetch_manifest.version,
        manifest_digest=fetch_manifest.manifest_digest,
    )
    runtime = SimpleNamespace(
        execution=SimpleNamespace(
            allowed_capabilities=(ref,),
            profile_catalog=runtime_catalog(),
        )
    )
    session_id = uuid4()
    run_id = uuid4()
    catalog = EvidenceCatalog(
        session_id=session_id,
        run_id=run_id,
        admitted_message_ids=(),
        message_refs=(),
        artifact_refs=(),
        result_refs=(),
        digest=_catalog_digest(
            {
                "session_id": str(session_id),
                "run_id": str(run_id),
                "admitted_message_ids": [],
                "message_refs": [],
                "artifact_refs": [],
                "result_refs": [],
            }
        ),
    )
    prompt = _draft_prompt(runtime, catalog)
    assert "web_fetch:" in prompt
    assert "params=" in prompt
    assert "url:str" in prompt
    assert "max_chars?:int(256..8192)" in prompt

