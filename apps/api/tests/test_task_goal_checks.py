import hashlib
import io
import struct
import zlib
from uuid import uuid4

import pytest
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


def png_chunk(kind: bytes, payload: bytes) -> bytes:
    body = kind + payload
    return (
        struct.pack(">I", len(payload))
        + body
        + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
    )


def png_with_chunks(before_idat=(), after_idat=()) -> bytes:
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\x00\x00\x00")
    return (
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(b"IHDR", ihdr)
        + b"".join(png_chunk(kind, payload) for kind, payload in before_idat)
        + png_chunk(b"IDAT", idat)
        + b"".join(png_chunk(kind, payload) for kind, payload in after_idat)
        + png_chunk(b"IEND", b"")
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


def test_json_rejects_non_finite_constant():
    data = b'{"x": NaN}'
    ref, evidence = binding(data)
    check = criterion(RequiredKeysCriterion, ref, keys=("x",))
    assert evaluate_criterion(check, evidence=evidence).status == "needs_input"


def test_duplicate_json_keys_are_unverified():
    data = b'{"x": 1, "x": 2}'
    ref, evidence = binding(data)
    check = criterion(RequiredKeysCriterion, ref, keys=("x",))
    assert evaluate_criterion(check, evidence=evidence).status == "needs_input"


def test_json_overflow_float_is_unverified():
    data = b'{"nested":{"x": 1e999}}'
    ref, evidence = binding(data)
    check = criterion(RequiredKeysCriterion, ref, keys=("nested",))
    assert evaluate_criterion(check, evidence=evidence).status == "needs_input"


def test_negative_json_overflow_float_is_unverified():
    data = b'{"x": -1e999}'
    ref, evidence = binding(data)
    check = criterion(RequiredKeysCriterion, ref, keys=("x",))
    assert evaluate_criterion(check, evidence=evidence).status == "needs_input"


def test_deeply_nested_json_is_unverified_not_an_exception():
    data = b'{"x":' + b"[" * 10_000 + b"0" + b"]" * 10_000 + b"}"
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


def test_valid_single_frame_image_meeting_dimensions_passes():
    output = io.BytesIO()
    Image.new("RGB", (2, 3), color="blue").save(output, format="PNG")
    ref, evidence = binding(output.getvalue())
    check = criterion(ImageStructureCriterion, ref, minimum_width=2, minimum_height=3)
    assert evaluate_criterion(check, evidence=evidence).status == "passed"


def test_malformed_image_is_unverified():
    ref, evidence = binding(b"\x89PNG\r\n\x1a\nnot-an-image")
    check = criterion(ImageStructureCriterion, ref, minimum_width=1, minimum_height=1)
    assert evaluate_criterion(check, evidence=evidence).status == "needs_input"


def test_multiframe_apng_is_unverified():
    output = io.BytesIO()
    Image.new("RGB", (1, 1)).save(
        output,
        format="PNG",
        save_all=True,
        append_images=[Image.new("RGB", (1, 1), color="red")],
    )
    ref, evidence = binding(output.getvalue())
    check = criterion(ImageStructureCriterion, ref, minimum_width=1, minimum_height=1)
    result = evaluate_criterion(check, evidence=evidence)
    assert result.status == "needs_input"


def test_pillow_decompression_bomb_warning_stays_unverified(monkeypatch):
    output = io.BytesIO()
    Image.new("RGB", (2, 3), color="blue").save(output, format="PNG")
    ref, evidence = binding(output.getvalue())
    check = criterion(ImageStructureCriterion, ref, minimum_width=1, minimum_height=1)
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 1)
    assert evaluate_criterion(check, evidence=evidence).status == "needs_input"


def test_png_with_valid_chunk_crc_but_corrupt_idat_is_unverified():
    def chunk(kind: bytes, payload: bytes) -> bytes:
        body = kind + payload
        return (
            struct.pack(">I", len(payload))
            + body
            + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    data = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", b"not a zlib stream")
        + chunk(b"IEND", b"")
    )
    ref, evidence = binding(data)
    check = criterion(ImageStructureCriterion, ref, minimum_width=1, minimum_height=1)
    assert evaluate_criterion(check, evidence=evidence).status == "needs_input"


def test_png_truncated_adler32_with_valid_chunk_crc_is_unverified():
    def chunk(kind: bytes, payload: bytes) -> bytes:
        body = kind + payload
        return (
            struct.pack(">I", len(payload))
            + body
            + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    compressed_scanline = zlib.compress(b"\x00\x00\x00\x00")
    truncated_stream = compressed_scanline[:-4]
    data = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", truncated_stream)
        + chunk(b"IEND", b"")
    )
    ref, evidence = binding(data)
    check = criterion(ImageStructureCriterion, ref, minimum_width=1, minimum_height=1)
    assert evaluate_criterion(check, evidence=evidence).status == "needs_input"


@pytest.mark.parametrize(
    ("before_idat", "after_idat"),
    [
        ((), ((b"fdAT", b"\x00\x00\x00\x00orphan"),)),
        (((b"fcTL", struct.pack(">IIIIIHHBB", 0, 1, 1, 0, 0, 1, 10, 0, 0)),), ()),
        ((), ((b"tRNS", b"\x00\x00\x00"),)),
        (((b"sRGB", b"\x00"), (b"sRGB", b"\x00")), ()),
        (((b"abcd", b"x"),), ()),
    ],
    ids=(
        "orphan-fdat",
        "orphan-fctl",
        "transparency-after-idat",
        "duplicate-srgb",
        "invalid-reserved-bit",
    ),
)
def test_png_unsupported_chunk_sequences_are_unverified(before_idat, after_idat):
    ref, evidence = binding(png_with_chunks(before_idat, after_idat))
    check = criterion(ImageStructureCriterion, ref, minimum_width=1, minimum_height=1)
    assert evaluate_criterion(check, evidence=evidence).status == "needs_input"


def test_png_with_standard_ancillary_chunks_passes():
    before_idat = (
        (b"sRGB", b"\x00"),
        (b"gAMA", struct.pack(">I", 45455)),
        (b"pHYs", struct.pack(">IIB", 5906, 5906, 1)),
        (b"tEXt", b"Software\x00Matplotlib version3.11.2"),
    )
    after_idat = ((b"tEXt", b"Comment\x00rendered chart"),)
    ref, evidence = binding(png_with_chunks(before_idat, after_idat))
    check = criterion(ImageStructureCriterion, ref, minimum_width=1, minimum_height=1)
    result = evaluate_criterion(check, evidence=evidence)
    assert result.status == "passed"


def test_image_over_pixel_limit_is_unverified_before_decode(monkeypatch):
    def chunk(kind: bytes, payload: bytes) -> bytes:
        body = kind + payload
        return (
            struct.pack(">I", len(payload))
            + body
            + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", 5000, 5000, 8, 2, 0, 0, 0)
    data = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", b"")
        + chunk(b"IEND", b"")
    )
    ref, evidence = binding(data)
    check = criterion(ImageStructureCriterion, ref, minimum_width=1, minimum_height=1)
    loads = []
    original_load = Image.Image.load

    def track_load(image, *args, **kwargs):
        loads.append(image.size)
        return original_load(image, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "load", track_load)
    assert evaluate_criterion(check, evidence=evidence).status == "needs_input"
    assert loads == []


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


def numeric_pair(json_data: bytes, csv_data: bytes) -> tuple[tuple[EvidenceBinding, ...], dict]:
    json_ref = uuid4()
    csv_ref = uuid4()
    bindings = (
        EvidenceBinding(kind="artifact", ref=json_ref, expected_sha256=hashlib.sha256(json_data).hexdigest()),
        EvidenceBinding(kind="artifact", ref=csv_ref, expected_sha256=hashlib.sha256(csv_data).hexdigest()),
    )
    return bindings, {json_ref: json_data, csv_ref: csv_data}


def numeric_criterion(bindings, **kwargs):
    return NumericValueCriterion(
        criterion_id="check",
        kind="numeric_value",
        required=True,
        evidence_bindings=bindings,
        **kwargs,
    )


CSV_INPUT = (
    b"value,region\n"
    b"1.0,west\n"
    b"1.5,west\n"
    b"2.0,west\n"
    b"2.5,west\n"
    b"7.0,east\n"
)


def test_valid_chart_wrong_mean_fails():
    json_data = b'{"mean": 3.5, "chart": "chart.png"}'
    bindings, evidence = numeric_pair(json_data, CSV_INPUT)
    check = numeric_criterion(
        bindings,
        json_path=("mean",),
        csv_operation="mean",
        csv_column="value",
        csv_artifact_ref=bindings[1].ref,
        equality_filters=(("region", "west"),),
        absolute_tolerance=0.25,
    )
    result = evaluate_criterion(check, evidence=evidence)
    assert result.status == "failed"
    assert result.evidence_refs == (bindings[0].ref,)


def test_numeric_value_passes_at_absolute_tolerance_boundary():
    json_data = b'{"mean": 2.625}'
    bindings, evidence = numeric_pair(json_data, CSV_INPUT)
    check = numeric_criterion(
        bindings,
        json_path=("mean",),
        csv_operation="mean",
        csv_column="value",
        csv_artifact_ref=bindings[1].ref,
        equality_filters=(("region", "west"),),
        absolute_tolerance=0.875,
    )
    assert evaluate_criterion(check, evidence=evidence).status == "passed"


def test_numeric_value_reviewed_literal_target_boundary():
    json_data = b'{"result": {"mean": 1.75}}'
    ref, evidence = binding(json_data)
    exact = criterion(
        NumericValueCriterion,
        ref,
        json_path=("result", "mean"),
        target=1.75,
        absolute_tolerance=0.0,
    )
    assert evaluate_criterion(exact, evidence=evidence).status == "passed"
    off = criterion(
        NumericValueCriterion,
        ref,
        json_path=("result", "mean"),
        target=1.875,
        absolute_tolerance=0.124,
    )
    assert evaluate_criterion(off, evidence=evidence).status == "failed"


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_numeric_value_non_finite_reported_literals_fail(literal):
    json_data = f'{{"mean": {literal}}}'.encode()
    bindings, evidence = numeric_pair(json_data, CSV_INPUT)
    check = numeric_criterion(
        bindings,
        json_path=("mean",),
        csv_operation="mean",
        csv_column="value",
        csv_artifact_ref=bindings[1].ref,
        equality_filters=(("region", "west"),),
        absolute_tolerance=0.25,
    )
    assert evaluate_criterion(check, evidence=evidence).status == "failed"


@pytest.mark.parametrize(
    "json_data",
    [
        b'{"mean": 3.5, "mean": 1.75}',
        b'{"mean": {"reported": 3.5}}',
        b'{"mean": "3.5"}',
    ],
    ids=("duplicate-keys", "ambiguous-path", "numeric-string"),
)
def test_numeric_value_duplicate_keys_or_ambiguous_path_needs_input(json_data):
    bindings, evidence = numeric_pair(json_data, CSV_INPUT)
    check = numeric_criterion(
        bindings,
        json_path=("mean",),
        csv_operation="mean",
        csv_column="value",
        csv_artifact_ref=bindings[1].ref,
        equality_filters=(("region", "west"),),
        absolute_tolerance=0.25,
    )
    assert evaluate_criterion(check, evidence=evidence).status == "needs_input"


def test_numeric_csv_over_admitted_row_limit_needs_input(monkeypatch):
    json_data = b'{"mean": 2.625}'
    bindings, evidence = numeric_pair(json_data, CSV_INPUT)
    check = numeric_criterion(
        bindings,
        json_path=("mean",),
        csv_operation="mean",
        csv_column="value",
        csv_artifact_ref=bindings[1].ref,
        absolute_tolerance=0.875,
    )
    monkeypatch.setattr("src.openship.runs.tasks.checks.MAX_CSV_ROWS", 3)
    assert evaluate_criterion(check, evidence=evidence).status == "needs_input"


@pytest.mark.parametrize(
    ("operation", "reported"),
    [("count", 5.0), ("sum", 14.0), ("mean", 2.8), ("min", 1.0), ("max", 7.0)],
)
def test_numeric_csv_operations_match_backend_values(operation, reported):
    json_data = f'{{"mean": {reported}}}'.encode()
    bindings, evidence = numeric_pair(json_data, CSV_INPUT)
    check = numeric_criterion(
        bindings,
        json_path=("mean",),
        csv_operation=operation,
        csv_column="value",
        csv_artifact_ref=bindings[1].ref,
        absolute_tolerance=0.0,
    )
    assert evaluate_criterion(check, evidence=evidence).status == "passed"
