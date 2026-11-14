import hashlib
import io
from uuid import uuid4

from PIL import Image

from src.openship.runs.tasks.checks import evaluate_criterion
from src.openship.runs.tasks.v6_contracts import (
    DateCoverageCriterion,
    EvidenceBinding,
    ImageStructureCriterion,
    JsonShapeCriterion,
    NumericValueCriterion,
    RequiredKeysCriterion,
    RowCountCriterion,
    SemanticCriterion,
)


def binding(data: bytes) -> tuple[EvidenceBinding, dict]:
    ref = uuid4()
    check = EvidenceBinding(
        kind="artifact", ref=ref, expected_sha256=hashlib.sha256(data).hexdigest()
    )
    return check, {ref: data}


def criterion(kind, binding, **kwargs):
    kinds = {
        JsonShapeCriterion: "json_shape",
        RequiredKeysCriterion: "required_keys",
        NumericValueCriterion: "numeric_value",
        RowCountCriterion: "row_count",
        DateCoverageCriterion: "date_coverage",
        ImageStructureCriterion: "image_structure",
        SemanticCriterion: "semantic",
    }
    return kind(
        criterion_id="check",
        kind=kinds[kind],
        required=True,
        evidence_bindings=(binding,),
        **kwargs,
    )


def test_required_keys_and_json_shape_check_actual_json():
    data = b'{"present": null}'
    ref, evidence = binding(data)
    check = criterion(RequiredKeysCriterion, ref, keys=("present", "missing"))
    result = evaluate_criterion(check, evidence=evidence)
    assert result.status == "failed"


def test_required_keys_pass_only_when_actual_bound_object_contains_keys():
    data = b'{"present": 0}'
    ref, evidence = binding(data)
    check = criterion(RequiredKeysCriterion, ref, keys=("present",))
    result = evaluate_criterion(check, evidence=evidence)
    assert result.status == "passed"
    assert result.evidence_refs == (ref.ref,)


def test_ambiguous_numeric_json_is_unverified():
    data = b'{"x": 2, "y": 2}'
    ref, evidence = binding(data)
    check = criterion(NumericValueCriterion, ref, minimum=2, maximum=2)
    assert evaluate_criterion(check, evidence=evidence).status == "needs_input"


def test_single_reported_number_is_unverified_without_reviewed_path_or_target():
    data = b'{"reported_mean": 3.5}'
    ref, evidence = binding(data)
    check = criterion(NumericValueCriterion, ref, minimum=0, maximum=10)
    assert evaluate_criterion(check, evidence=evidence).status == "needs_input"


def test_numeric_json_rejects_non_finite_values():
    data = b'{"x": NaN}'
    ref, evidence = binding(data)
    check = criterion(NumericValueCriterion, ref, minimum=0, maximum=10)
    assert evaluate_criterion(check, evidence=evidence).status == "needs_input"


def test_duplicate_json_keys_are_unverified():
    data = b'{"x": 1, "x": 2}'
    ref, evidence = binding(data)
    check = criterion(RequiredKeysCriterion, ref, keys=("x",))
    assert evaluate_criterion(check, evidence=evidence).status == "needs_input"


def test_row_count_csv_does_not_assume_header_convention():
    data = b"a,b\n1,2\n3,4\n"
    ref, evidence = binding(data)
    check = criterion(RowCountCriterion, ref, minimum=3, maximum=3)
    assert evaluate_criterion(check, evidence=evidence).status == "needs_input"


def test_headerless_csv_cannot_pass_without_header_convention():
    data = b"1,2\n3,4\n"
    ref, evidence = binding(data)
    check = criterion(RowCountCriterion, ref, minimum=1, maximum=1)
    assert evaluate_criterion(check, evidence=evidence).status == "needs_input"


def test_malformed_csv_cannot_pass():
    data = b'a,b\n"unterminated,1\n'
    ref, evidence = binding(data)
    check = criterion(RowCountCriterion, ref, minimum=0, maximum=10)
    assert evaluate_criterion(check, evidence=evidence).status == "needs_input"


def test_date_range_without_column_is_unverified():
    data = b"date\n2026-01-01\n"
    ref, evidence = binding(data)
    check = criterion(DateCoverageCriterion, ref, start="2026-01-01", end="2026-01-01")
    assert evaluate_criterion(check, evidence=evidence).status == "needs_input"


def test_semantic_check_never_claims_model_authority():
    ref, evidence = binding(b"")
    check = criterion(SemanticCriterion, ref, question="Does this look right?")
    assert evaluate_criterion(check, evidence=evidence).status == "needs_input"


def test_image_structure_decodes_image_and_checks_dimensions():
    output = io.BytesIO()
    Image.new("RGB", (2, 3)).save(output, format="PNG")
    ref, evidence = binding(output.getvalue())
    check = criterion(ImageStructureCriterion, ref, minimum_width=3, minimum_height=2)
    assert evaluate_criterion(check, evidence=evidence).status == "failed"


def test_malformed_image_is_unverified():
    ref, evidence = binding(b"\x89PNG\r\n\x1a\nnot-an-image")
    check = criterion(ImageStructureCriterion, ref, minimum_width=1, minimum_height=1)
    assert evaluate_criterion(check, evidence=evidence).status == "needs_input"


def test_missing_or_digest_mismatched_evidence_fails_closed():
    ref, evidence = binding(b'{"x":1}')
    check = criterion(RequiredKeysCriterion, ref, keys=("x",))
    assert evaluate_criterion(check, evidence={}).status == "needs_input"
    wrong = check.model_copy(
        update={
            "evidence_bindings": (ref.model_copy(update={"expected_sha256": "0" * 64}),)
        }
    )
    assert evaluate_criterion(wrong, evidence=evidence).status == "failed"


def test_multiple_bindings_and_missing_digest_cannot_pass():
    ref, evidence = binding(b'{"x":1}')
    second = EvidenceBinding(kind="artifact", ref=uuid4(), expected_sha256="0" * 64)
    check = criterion(RequiredKeysCriterion, ref, keys=("x",))
    multiple = check.model_copy(update={"evidence_bindings": (ref, second)})
    assert evaluate_criterion(multiple, evidence=evidence).status == "needs_input"

    no_digest = check.model_copy(
        update={
            "evidence_bindings": (ref.model_copy(update={"expected_sha256": None}),)
        }
    )
    assert evaluate_criterion(no_digest, evidence=evidence).status == "failed"


def test_actual_artifact_byte_limit_is_enforced(monkeypatch):
    ref, evidence = binding(b'{"x":1}')
    check = criterion(RequiredKeysCriterion, ref, keys=("x",))
    monkeypatch.setattr(
        "src.openship.runs.tasks.checks.settings.artifact_upload_max_bytes", 4
    )
    assert evaluate_criterion(check, evidence=evidence).status == "failed"
