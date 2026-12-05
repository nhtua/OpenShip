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
  ``workspace_read_file`` step, because a download alone leaves the selected
  input without a committed read origin.
"""

from src.openship.runs.nodes.planning import _DRAFT_ENVELOPE_LINES
from src.openship.runs.tasks.inference import (
    _DRAFT_STEP_KEYS,
    _KIND_CHECK_KEYS,
    _OPERATION_WORDS,
)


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


def test_envelope_requires_a_read_origin_before_a_consumer() -> None:
    text = _envelope_text()
    assert "workspace_read_file" in text, "a consumer must select an earlier read step"
    assert "download is not a read" in text.lower(), "a download alone never authorizes bytes"


def test_envelope_bounds_image_structure_floors_to_the_step_canvas() -> None:
    text = _envelope_text()
    assert "minimum_width" in text, "the reviewed-check line still names the floor fields"
    assert "at or below its own step's rendered canvas" in text, (
        "an image_structure floor the code cannot render fails the judge honestly"
    )
    assert "(figsize*dpi)" in text, "the floor must match the code's figsize*dpi canvas"
