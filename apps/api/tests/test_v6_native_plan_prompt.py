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
"""

from src.openship.runs.nodes.planning import _DRAFT_ENVELOPE_LINES
from src.openship.runs.tasks.inference import _DRAFT_STEP_KEYS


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
