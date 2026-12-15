"""Pure bounded evaluators for v6 criteria.

This module evaluates supplied bytes only. It does not establish that those
bytes came from an authorized run or that the caller may use the verdict to
advance a task.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
import struct
import warnings
import zlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID

from PIL import Image, UnidentifiedImageError

from ...config import settings
from .v6_contracts import (
    CompletionCriterion,
    DateCoverageCriterion,
    ImageStructureCriterion,
    JsonShapeCriterion,
    NumericValueCriterion,
    RequiredKeysCriterion,
    RowCountCriterion,
    SemanticCriterion,
)

MAX_CSV_ROWS = 1_000_000
MAX_IMAGE_PIXELS = 16 * 1024 * 1024
MAX_PNG_CHUNKS = 4096
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_CHANNELS = {0: 1, 2: 3, 4: 2, 6: 4}


@dataclass(frozen=True)
class CriterionResult:
    criterion_id: str
    status: str
    explanation: str
    evidence_refs: tuple[UUID, ...] = ()


def _result(check, status: str, explanation: str, ref: UUID | None = None):
    return CriterionResult(
        criterion_id=check.criterion_id,
        status=status,
        explanation=explanation,
        evidence_refs=(ref,) if ref is not None else (),
    )


def _bound_bytes(
    check,
    evidence: Mapping[UUID, bytes],
    csv_ref: UUID | None = None,
):
    if csv_ref is None:
        if len(check.evidence_bindings) != 1:
            return (
                None,
                None,
                "criterion requires exactly one unambiguous evidence binding",
                None,
            )
        bindings = check.evidence_bindings
    else:
        json_bindings = [b for b in check.evidence_bindings if b.ref != csv_ref]
        csv_bindings = [b for b in check.evidence_bindings if b.ref == csv_ref]
        if len(check.evidence_bindings) != 2 or len(json_bindings) != 1 or len(csv_bindings) != 1:
            return (
                None,
                None,
                "numeric CSV comparison requires exactly two unambiguous artifact bindings",
                None,
            )
        bindings = (json_bindings[0], csv_bindings[0])
    bounded: list[bytes] = []
    for binding in bindings:
        data = evidence.get(binding.ref)
        if not isinstance(data, bytes):
            return None, binding.ref, "bound evidence is missing", None
        if len(data) > settings.artifact_upload_max_bytes:
            return None, binding.ref, "evidence exceeds the admitted artifact byte limit", None
        if binding.expected_sha256 is None:
            return None, binding.ref, "evidence binding has no expected digest", None
        if hashlib.sha256(data).hexdigest() != binding.expected_sha256:
            return None, binding.ref, "evidence digest does not match its binding", None
        bounded.append(data)
    return bounded[0], bindings[0].ref, "", (bounded[1] if csv_ref is not None else None)


def _json(data: bytes, *, allow_non_finite: bool = False):
    def reject_constant(value: str):
        if allow_non_finite:
            return float(value)
        raise ValueError(f"non-finite JSON number: {value}")

    def reject_overflow_float(value: str):
        number = float(value)
        if not allow_non_finite and not math.isfinite(number):
            raise ValueError("non-finite JSON number")
        return number

    def reject_duplicates(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON object key")
            result[key] = value
        return result

    return json.loads(
        data,
        parse_constant=reject_constant,
        parse_float=reject_overflow_float,
        object_pairs_hook=reject_duplicates,
    )


def _reported_number(value: object, path: tuple[str, ...]) -> tuple[float | None, str]:
    """Walk the reviewed JSON path; ambiguity is honest needs_input, not a guess."""
    for key in path:
        if not isinstance(value, dict) or key not in value:
            return None, "the JSON evidence does not contain the reviewed path"
        value = value[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None, "the reviewed JSON path does not resolve to an unambiguous number"
    if not math.isfinite(value):
        return None, "non-finite"
    return float(value), ""


def _csv_expected(check, data: bytes) -> tuple[float | None, str]:
    """Recompute a reviewed CSV count|sum|mean|min|max; never interprets model text."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None, "input CSV evidence is not utf-8 text"
    rows: list[list[str]] = []
    for row in csv.reader(io.StringIO(text, newline=""), strict=True):
        rows.append(row)
        if len(rows) > MAX_CSV_ROWS:
            return None, "input CSV exceeds the admitted row limit"
    if not rows:
        return None, "input CSV has no header row"
    header, data_rows = rows[0], rows[1:]
    if any(not row or len(row) != len(header) for row in data_rows):
        return None, "input CSV contains an ambiguous or malformed row"
    columns: dict[str, int] = {}
    for index, name in enumerate(header):
        if name in columns:
            return None, "input CSV header repeats a column name"
        columns[name] = index
    for column, _ in check.equality_filters:
        if column not in columns:
            return None, f"filter column {column} is not in the CSV header"
    if check.csv_column not in columns:
        return None, f"csv column {check.csv_column} is not in the CSV header"
    selected = data_rows
    for column, expected_value in check.equality_filters:
        selected = [row for row in selected if row[columns[column]] == expected_value]
    values: list[float] = []
    for row in selected:
        cell = row[columns[check.csv_column]]
        try:
            number = float(cell)
        except (ValueError, OverflowError):
            return None, "csv column contains a non-numeric value"
        if not math.isfinite(number):
            return None, "csv column contains a non-finite value"
        values.append(number)
    if check.csv_operation == "count":
        return float(len(selected)), ""
    if not values:
        return None, "csv column has no selected rows to aggregate"
    if check.csv_operation == "sum":
        return sum(values), ""
    if check.csv_operation == "mean":
        return sum(values) / len(values), ""
    if check.csv_operation == "min":
        return min(values), ""
    return max(values), ""


_PNG_PRE_IDAT_ANCILLARY = frozenset({
    b"sRGB",
    b"gAMA",
    b"cHRM",
    b"iCCP",
    b"pHYs",
    b"bKGD",
    b"sBIT",
    b"tRNS",
})
_PNG_ANYWHERE_ANCILLARY = frozenset({b"tEXt", b"zTXt", b"iTXt", b"tIME"})
_PNG_SINGLE_CHUNKS = _PNG_PRE_IDAT_ANCILLARY | {b"tIME"}
_PNG_FIXED_LENGTHS = {b"sRGB": 1, b"gAMA": 4, b"cHRM": 32, b"pHYs": 9, b"tIME": 7}


def _strict_png_dimensions(data: bytes) -> tuple[int, int] | None:
    """Validate a bounded non-interlaced 8-bit PNG stream.

    Pillow's decoder is still used for pixel decoding, but it can tolerate some
    truncated zlib trailers. This small, byte-bounded gate verifies chunk CRCs
    and requires a complete zlib stream with exactly the scanline byte count.
    Standard ancillary metadata/color chunks are allowed in spec order; APNG
    and unsupported PNG variants remain rejected.
    """
    if not data.startswith(PNG_SIGNATURE):
        return None

    offset = len(PNG_SIGNATURE)
    dimensions = None
    channels = None
    color = None
    idat_started = False
    idat_chunks: list[bytes] = []
    seen_chunks: set[bytes] = set()
    ended = False
    chunk_count = 0

    while offset < len(data):
        chunk_count += 1
        if chunk_count > MAX_PNG_CHUNKS:
            raise ValueError("PNG exceeds chunk limit")
        if offset + 12 > len(data):
            raise ValueError("truncated PNG chunk")
        length = int.from_bytes(data[offset : offset + 4], "big")
        kind = data[offset + 4 : offset + 8]
        payload_start = offset + 8
        payload_end = payload_start + length
        chunk_end = payload_end + 4
        if (
            chunk_end > len(data)
            or not (kind.isascii() and kind.isalpha())
            or (kind[2] & 0x20)
        ):
            raise ValueError("invalid PNG chunk boundary or type")
        payload = data[payload_start:payload_end]
        expected_crc = int.from_bytes(data[payload_end:chunk_end], "big")
        actual_crc = zlib.crc32(kind)
        actual_crc = zlib.crc32(payload, actual_crc) & 0xFFFFFFFF
        if actual_crc != expected_crc:
            raise ValueError("PNG chunk checksum mismatch")

        if dimensions is None:
            if kind != b"IHDR" or length != 13:
                raise ValueError("PNG must begin with one valid IHDR")
            width, height, depth, color, compression, filtering, interlace = (
                int.from_bytes(payload[0:4], "big"),
                int.from_bytes(payload[4:8], "big"),
                payload[8],
                payload[9],
                payload[10],
                payload[11],
                payload[12],
            )
            if (
                not width
                or not height
                or depth != 8
                or color not in PNG_CHANNELS
                or compression != 0
                or filtering != 0
                or interlace != 0
            ):
                raise ValueError("unsupported PNG image parameters")
            dimensions = width, height
            channels = PNG_CHANNELS[color]
        elif kind == b"IDAT":
            if ended:
                raise ValueError("nonconsecutive PNG IDAT chunks")
            idat_started = True
            idat_chunks.append(payload)
        elif kind == b"IEND":
            if length != 0 or not idat_started:
                raise ValueError("invalid PNG IEND")
            ended = True
            offset = chunk_end
            if offset != len(data):
                raise ValueError("trailing bytes after PNG IEND")
            break
        elif (
            not ended
            and (
                (kind in _PNG_PRE_IDAT_ANCILLARY and not idat_started)
                or kind in _PNG_ANYWHERE_ANCILLARY
            )
        ):
            if kind in _PNG_SINGLE_CHUNKS and kind in seen_chunks:
                raise ValueError("duplicate PNG ancillary chunk")
            if kind == b"tRNS" and color in (4, 6):
                raise ValueError("tRNS chunk is invalid for alpha PNG")
            expected_len = _PNG_FIXED_LENGTHS.get(kind)
            if expected_len is not None and length != expected_len:
                raise ValueError("invalid PNG ancillary chunk length")
            seen_chunks.add(kind)
        else:
            raise ValueError("unsupported or ancillary PNG chunk")

        offset = chunk_end

    if dimensions is None or not ended:
        raise ValueError("incomplete PNG")
    width, height = dimensions
    pixel_count = width * height
    if pixel_count > MAX_IMAGE_PIXELS:
        raise ValueError("PNG exceeds pixel limit")
    stride = width * channels + 1
    expected_size = stride * height
    inflater = zlib.decompressobj()
    scanlines = inflater.decompress(b"".join(idat_chunks), expected_size + 1)
    if (
        len(scanlines) != expected_size
        or not inflater.eof
        or inflater.unused_data
        or inflater.unconsumed_tail
    ):
        raise ValueError("PNG compressed stream is incomplete or oversized")
    if any(scanlines[row * stride] > 4 for row in range(height)):
        raise ValueError("invalid PNG scanline filter")
    return dimensions


_SEMANTIC_PREDICATES = (
    "equal_normalized",
    "contains",
    "set_inclusion",
    "field_match",
    "numeric_agree",
)
_SEMANTIC_ARITY = {
    "contains": (1, 1),
    "set_inclusion": (1, 1),
    "equal_normalized": (1, 2),
    "field_match": (2, 2),
    "numeric_agree": (1, 2),
}


def _normalized_text(value: object) -> str | None:
    if isinstance(value, (bool, bytes, bytearray)):
        return None
    if isinstance(value, str):
        return " ".join(value.casefold().split())
    if isinstance(value, (int, float)):
        return str(value)
    return None


def _json_field(data: bytes, path: tuple[str, ...]) -> tuple[object, str]:
    """Resolve a reviewed JSON path to a scalar or a flat, finite row set."""
    value = _json(data)
    for key in path:
        if not isinstance(value, dict) or key not in value:
            return None, "the JSON evidence does not contain the reviewed path"
        value = value[key]
    if isinstance(value, (dict, bool)):
        return None, "the reviewed JSON path does not resolve to a scalar or row set"
    if isinstance(value, list):
        for item in value:
            if isinstance(item, bool) or not isinstance(item, (int, float, str)):
                return None, "the reviewed JSON path resolves to a nested value"
    elif not isinstance(value, (int, float, str)):
        return None, "the reviewed JSON path does not resolve to a comparable value"
    return value, ""


def _csv_column(data: bytes, column: str) -> tuple[list[str], str]:
    """One cited CSV column; header ambiguity is honest, never a guess."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return [], "the cited CSV evidence is not utf-8 text"
    rows: list[list[str]] = []
    for row in csv.reader(io.StringIO(text, newline=""), strict=True):
        rows.append(row)
        if len(rows) > MAX_CSV_ROWS:
            return [], "the cited CSV exceeds the admitted row limit"
    if not rows:
        return [], "the cited CSV has no header row"
    header, data_rows = rows[0], rows[1:]
    if any(not row or len(row) != len(header) for row in data_rows):
        return [], "the cited CSV contains an ambiguous or malformed row"
    columns: dict[str, int] = {}
    for index, name in enumerate(header):
        if name in columns:
            return [], "the cited CSV header repeats a column name"
        columns[name] = index
    if column not in columns:
        return [], f"the cited CSV does not contain the column {column}"
    return [row[columns[column]] for row in data_rows], ""


def _semantic_rows(values: object) -> tuple[str, ...] | None:
    items = values if isinstance(values, list) else [values]
    texts: list[str] = []
    for item in items:
        text = _normalized_text(item)
        if text is None:
            return None
        texts.append(text)
    return tuple(texts)


def _semantic_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _judge_semantic(check: SemanticCriterion, evidence: Mapping[UUID, bytes]) -> CriterionResult:
    """The reviewed semantic judge: closed predicates over cited evidence only.

    Deterministic and credential-free - no model, no inference, no transport.
    The judge decides ONLY what its closed predicate set can compute from the
    bytes bound to the criterion (digest-verified, inside the admitted size
    limit); any gap - no method, a predicate outside the reviewed set, an
    unsupported binding shape, a binding that resolves to nothing, oversized
    bytes, an unresolvable path - abstains to ``needs_input`` naming the cited
    evidence rather than guessing, so an unjudged criterion can never pass.
    """
    def _abstain(problem: str) -> CriterionResult:
        return CriterionResult(
            criterion_id=check.criterion_id,
            status="needs_input",
            explanation=problem,
            evidence_refs=tuple(
                dict.fromkeys(
                    binding.ref
                    for binding in check.evidence_bindings
                    if isinstance(evidence.get(binding.ref), bytes)
                )
            ),
        )

    try:
        if check.predicate not in _SEMANTIC_PREDICATES:
            return _abstain(
                "no reviewed predicate method is attached to the criterion"
                if check.predicate is None
                else "the predicate is outside the reviewed closed set"
            )
        low, high = _SEMANTIC_ARITY[check.predicate]
        if not low <= len(check.evidence_bindings) <= high:
            shape = {
                (1, 1): "exactly one cited artifact",
                (2, 2): "exactly two cited artifacts",
                (1, 2): "one or two cited artifacts",
            }[(low, high)]
            return _abstain(f"{check.predicate} compares {shape}")
        bounded: list[bytes] = []
        for binding in check.evidence_bindings:
            data = evidence.get(binding.ref)
            if not isinstance(data, bytes):
                return _abstain("bound evidence for this criterion is missing")
            if len(data) > settings.artifact_upload_max_bytes:
                return _abstain("evidence exceeds the admitted artifact byte limit")
            if binding.expected_sha256 is None:
                return _abstain("evidence binding has no expected digest")
            if hashlib.sha256(data).hexdigest() != binding.expected_sha256:
                return _abstain("evidence digest does not match its binding")
            bounded.append(data)

        def _resolve(index: int, path: tuple[str, ...], column: str | None):
            if column is not None:
                return _csv_column(bounded[index], column)
            return _json_field(bounded[index], path)

        def _decide(status: str, explanation: str) -> CriterionResult:
            return CriterionResult(
                criterion_id=check.criterion_id,
                status=status,
                explanation=explanation,
                evidence_refs=tuple(dict.fromkeys(b.ref for b in check.evidence_bindings)),
            )

        def _needs(
            problem: str, binding_index: int | None = None
        ) -> CriterionResult:
            ref = (
                check.evidence_bindings[binding_index].ref
                if binding_index is not None
                else None
            )
            return _result(check, "needs_input", problem, ref)

        if check.predicate == "contains":
            value, problem = _resolve(0, check.left_path, None)
            if problem:
                return _needs(problem, 0)
            cited = _semantic_rows(value)
            if cited is None:
                return _needs("the cited rows do not have comparable shapes")
            expected = {_normalized_text(value) for value in check.expected_values}
            missing = sorted(expected - set(cited))
            if not missing:
                return _decide(
                    "passed",
                    "the cited text/row set contains every listed value",
                )
            return _decide(
                "failed",
                f"the cited set does not contain: {', '.join(missing)}",
            )

        if check.predicate == "set_inclusion":
            values, problem = _resolve(0, (), check.column)
            if problem:
                return _needs(problem, 0)
            observed = {_normalized_text(value) for value in values}
            expected = {_normalized_text(value) for value in check.expected_values}
            if observed == expected:
                return _decide(
                    "passed",
                    "the cited column values agree exactly with the listed names",
                )
            missing = sorted(expected - observed)
            if missing:
                return _decide(
                    "failed",
                    f"not every listed name is present in the cited column: {', '.join(missing)}",
                )
            return _decide(
                "failed",
                "the cited column names values outside the listed set",
            )

        right_index = 1 if len(check.evidence_bindings) == 2 else 0
        left, problem = _resolve(0, check.left_path, None)
        if problem:
            return _needs(problem, 0)
        right, problem = _resolve(right_index, check.right_path, check.right_column)
        if problem:
            return _needs(problem, right_index)

        if check.predicate == "field_match":
            left_rows, right_rows = _semantic_rows(left), _semantic_rows(right)
            if left_rows is None or right_rows is None:
                return _needs("the cited fields do not have comparable shapes")
            if left_rows == right_rows:
                return _decide("passed", "the cited fields agree row by row")
            return _decide("failed", "the cited fields disagree on at least one row")

        if check.predicate == "equal_normalized":
            left_rows, right_rows = _semantic_rows(left), _semantic_rows(right)
            if left_rows is None or right_rows is None:
                return _needs("the cited fields do not have comparable shapes")
            if left_rows == right_rows:
                return _decide("passed", "the cited fields match once normalized")
            return _decide("failed", "the cited fields disagree once normalized")

        left_number = _semantic_number(left)
        right_number = _semantic_number(right)
        if left_number is None or right_number is None:
            return _needs("the cited fields do not resolve to finite numbers")
        if abs(left_number - right_number) <= check.absolute_tolerance:
            return _decide("passed", "the cited numeric paths agree within the reviewed tolerance")
        return _decide(
            "failed", "the cited numeric paths disagree beyond the reviewed tolerance"
        )
    except (
        UnicodeDecodeError,
        json.JSONDecodeError,
        ValueError,
        OverflowError,
        csv.Error,
        OSError,
        RecursionError,
    ) as exc:
        return _result(
            check,
            "needs_input",
            f"evidence could not be safely parsed ({type(exc).__name__})",
        )


def evaluate_criterion(
    check: CompletionCriterion, *, evidence: Mapping[UUID, bytes]
) -> CriterionResult:
    """Evaluate deterministic evidence checks; ambiguity and unsupported checks fail closed."""
    if isinstance(check, SemanticCriterion):
        return _judge_semantic(check, evidence)
    csv_ref = check.csv_artifact_ref if isinstance(check, NumericValueCriterion) else None
    data, ref, error, csv_data = _bound_bytes(check, evidence, csv_ref)
    if error:
        return _result(
            check,
            "needs_input" if "missing" in error or "unambiguous" in error else "failed",
            error,
        )

    try:
        if isinstance(check, (JsonShapeCriterion, RequiredKeysCriterion)):
            value = _json(data)
            if not isinstance(value, dict):
                return _result(check, "failed", "JSON evidence is not an object", ref)
            keys = (
                check.required_keys
                if isinstance(check, JsonShapeCriterion)
                else check.keys
            )
            missing = tuple(key for key in keys if key not in value)
            status = "failed" if missing else "passed"
            return _result(
                check,
                status,
                f"missing required keys: {', '.join(missing)}"
                if missing
                else "required keys are present",
                ref,
            )

        if isinstance(check, NumericValueCriterion):
            if check.json_path is None:
                return _result(
                    check,
                    "needs_input",
                    "numeric path and independently reviewed target are not specified",
                    ref,
                )
            value = _json(data, allow_non_finite=True)
            reported, problem = _reported_number(value, check.json_path)
            if reported is None:
                if problem == "non-finite":
                    return _result(
                        check,
                        "failed",
                        "the reviewed JSON path reports a non-finite number",
                        ref,
                    )
                return _result(check, "needs_input", problem, ref)
            if check.csv_operation is not None:
                expected, problem = _csv_expected(check, csv_data)
                if expected is None:
                    return _result(check, "needs_input", problem, ref)
            elif check.target is None:
                return _result(
                    check,
                    "needs_input",
                    "no reviewed literal target or backend CSV computation is specified",
                    ref,
                )
            else:
                expected = check.target
            if abs(reported - expected) <= check.absolute_tolerance:
                return _result(
                    check,
                    "passed",
                    "reported value is within tolerance of the independently reviewed target",
                    ref,
                )
            return _result(
                check,
                "failed",
                "the reported value is outside the reviewed numeric tolerance",
                ref,
            )

        if isinstance(check, RowCountCriterion):
            text = data.decode("utf-8-sig")
            reader = csv.reader(io.StringIO(text, newline=""), strict=True)
            count = 0
            width = None
            for row in reader:
                if width is None:
                    width = len(row)
                if not row or len(row) != width:
                    return _result(
                        check,
                        "needs_input",
                        "CSV contains an ambiguous or malformed row",
                        ref,
                    )
                count += 1
                if count > MAX_CSV_ROWS:
                    return _result(
                        check, "needs_input", "CSV exceeds the row limit", ref
                    )
            if width is None:
                return _result(check, "needs_input", "CSV has no rows to count", ref)
            return _result(
                check,
                "needs_input",
                f"CSV has {count} records, but the contract does not specify whether a header counts as a row",
                ref,
            )

        if isinstance(check, DateCoverageCriterion):
            # The contract does not identify which field contains dates.
            date.fromisoformat(check.start)
            date.fromisoformat(check.end)
            return _result(
                check,
                "needs_input",
                "date column is not specified by the criterion",
                ref,
            )

        if isinstance(check, ImageStructureCriterion):
            png_dimensions = _strict_png_dimensions(data)
            if png_dimensions is None:
                return _result(
                    check,
                    "needs_input",
                    "only strictly validated non-interlaced 8-bit PNG is supported",
                    ref,
                )
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(io.BytesIO(data)) as image:
                    if image.format != "PNG":
                        return _result(
                            check, "needs_input", "unsupported image format", ref
                        )
                    image.verify()
                with Image.open(io.BytesIO(data)) as image:
                    if image.n_frames != 1:
                        return _result(
                            check,
                            "needs_input",
                            "multi-frame images are not supported",
                            ref,
                        )
                    width, height = image.size
                    if (width, height) != png_dimensions:
                        return _result(
                            check, "needs_input", "PNG dimensions disagree", ref
                        )
                    if width * height > MAX_IMAGE_PIXELS:
                        return _result(
                            check,
                            "needs_input",
                            "image exceeds the pixel limit",
                            ref,
                        )
                    image.load()
            passed = width >= check.minimum_width and height >= check.minimum_height
            return _result(
                check,
                "passed" if passed else "failed",
                "image dimensions meet bounds"
                if passed
                else "image dimensions are below bounds",
                ref,
            )

        # Criterion kinds outside the six reviewed arms - and future variants -
        # are intentionally not delegated to a model or interpreted as
        # executable expressions; only the reviewed semantic judge above decides
        # the semantic arm.
        return _result(
            check,
            "needs_input",
            "criterion requires an unsupported or authorized semantic evaluator",
            ref,
        )
    except (
        UnicodeDecodeError,
        json.JSONDecodeError,
        ValueError,
        OverflowError,
        csv.Error,
        OSError,
        UnidentifiedImageError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
        RecursionError,
        zlib.error,
        SyntaxError,
        struct.error,
        EOFError,
    ) as exc:
        return _result(
            check,
            "needs_input",
            f"evidence could not be safely parsed ({type(exc).__name__})",
            ref,
        )


_MAX_OBSERVATION_SCHEMA_DEPTH = 16


def _json_equal(left: object, right: object) -> bool:
    """Compare decoded JSON values without treating bool as int."""
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    if isinstance(left, dict) and isinstance(right, dict):
        if left.keys() != right.keys():
            return False
        return all(_json_equal(left[key], right[key]) for key in left)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _json_equal(a, b) for a, b in zip(left, right)
        )
    return left == right


def _matches_json_type(value: object, expected_type: str) -> bool:
    if expected_type == "null":
        return value is None
    if expected_type == "boolean":
        return isinstance(value, bool)
    if expected_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected_type == "number":
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
        )
    if expected_type == "string":
        return isinstance(value, str)
    if expected_type == "array":
        return isinstance(value, list)
    if expected_type == "object":
        return isinstance(value, dict)
    return False


def _resolve_schema_ref(
    ref: str, root_schema: Mapping[str, Any]
) -> Mapping[str, Any] | None:
    if ref == "#":
        return root_schema
    if not ref.startswith("#/"):
        return None
    target: object = root_schema
    for raw_part in ref[2:].split("/"):
        part = raw_part.replace("~1", "/").replace("~0", "~")
        if not isinstance(target, Mapping) or part not in target:
            return None
        target = target[part]
    return target if isinstance(target, Mapping) else None


def _validate_numeric_bounds(
    value: float, schema: Mapping[str, Any], path: str
) -> str | None:
    if not math.isfinite(value):
        return f"{path} must be a finite number"
    minimum = schema.get("minimum")
    if isinstance(minimum, (int, float)) and not isinstance(minimum, bool) and value < minimum:
        return f"{path} is below minimum {minimum}"
    maximum = schema.get("maximum")
    if isinstance(maximum, (int, float)) and not isinstance(maximum, bool) and value > maximum:
        return f"{path} exceeds maximum {maximum}"
    excl_min = schema.get("exclusiveMinimum")
    if isinstance(excl_min, (int, float)) and not isinstance(excl_min, bool) and value <= excl_min:
        return f"{path} must be greater than {excl_min}"
    excl_max = schema.get("exclusiveMaximum")
    if isinstance(excl_max, (int, float)) and not isinstance(excl_max, bool) and value >= excl_max:
        return f"{path} must be less than {excl_max}"
    return None


def _validate_string_bounds(
    value: str, schema: Mapping[str, Any], path: str
) -> str | None:
    min_len = schema.get("minLength")
    if isinstance(min_len, int) and not isinstance(min_len, bool) and len(value) < min_len:
        return f"{path} length is below minLength {min_len}"
    max_len = schema.get("maxLength")
    if isinstance(max_len, int) and not isinstance(max_len, bool) and len(value) > max_len:
        return f"{path} length exceeds maxLength {max_len}"
    pattern = schema.get("pattern")
    if isinstance(pattern, str):
        try:
            if re.search(pattern, value) is None:
                return f"{path} does not match pattern {pattern!r}"
        except re.error:
            return f"{path} has an invalid schema pattern"
    return None


def _validate_schema_node(
    value: object,
    schema: Mapping[str, Any],
    *,
    root_schema: Mapping[str, Any],
    path: str,
    depth: int,
    active_refs: frozenset[str],
) -> str | None:
    if depth > _MAX_OBSERVATION_SCHEMA_DEPTH:
        return f"{path} exceeds maximum schema validation depth"

    ref = schema.get("$ref")
    if isinstance(ref, str):
        if ref in active_refs:
            return f"{path} contains a cyclic schema reference {ref}"
        resolved = _resolve_schema_ref(ref, root_schema)
        if resolved is None:
            return f"{path} references unknown schema {ref}"
        err = _validate_schema_node(
            value,
            resolved,
            root_schema=root_schema,
            path=path,
            depth=depth + 1,
            active_refs=active_refs | {ref},
        )
        if err is not None:
            return err

    if "const" in schema and not _json_equal(value, schema["const"]):
        return f"{path} does not match const {schema['const']!r}"

    enum_values = schema.get("enum")
    if isinstance(enum_values, (list, tuple)) and not any(
        _json_equal(value, item) for item in enum_values
    ):
        return f"{path} is not one of the allowed enum values"

    expected_type = schema.get("type")
    if isinstance(expected_type, str):
        if not _matches_json_type(value, expected_type):
            return f"{path} expected type {expected_type}"
    elif isinstance(expected_type, (list, tuple)) and not any(
        isinstance(item, str) and _matches_json_type(value, item)
        for item in expected_type
    ):
        return f"{path} expected one of types {list(expected_type)}"

    for key in ("allOf", "anyOf", "oneOf"):
        branches = schema.get(key)
        if not isinstance(branches, (list, tuple)):
            continue
        if key == "allOf":
            for branch in branches:
                if isinstance(branch, Mapping):
                    err = _validate_schema_node(
                        value,
                        branch,
                        root_schema=root_schema,
                        path=path,
                        depth=depth + 1,
                        active_refs=active_refs,
                    )
                    if err is not None:
                        return err
        elif key == "anyOf":
            if not any(
                isinstance(branch, Mapping)
                and _validate_schema_node(
                    value,
                    branch,
                    root_schema=root_schema,
                    path=path,
                    depth=depth + 1,
                    active_refs=active_refs,
                )
                is None
                for branch in branches
            ):
                return f"{path} does not satisfy anyOf"
        else:
            matches = sum(
                1
                for branch in branches
                if isinstance(branch, Mapping)
                and _validate_schema_node(
                    value,
                    branch,
                    root_schema=root_schema,
                    path=path,
                    depth=depth + 1,
                    active_refs=active_refs,
                )
                is None
            )
            if matches != 1:
                return f"{path} must satisfy exactly one oneOf branch"

    not_schema = schema.get("not")
    if isinstance(not_schema, Mapping) and (
        _validate_schema_node(
            value,
            not_schema,
            root_schema=root_schema,
            path=path,
            depth=depth + 1,
            active_refs=active_refs,
        )
        is None
    ):
        return f"{path} must not match disallowed schema"

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        err = _validate_numeric_bounds(value, schema, path)
        if err is not None:
            return err

    if isinstance(value, str):
        err = _validate_string_bounds(value, schema, path)
        if err is not None:
            return err

    if isinstance(value, list):
        min_items = schema.get("minItems")
        if isinstance(min_items, int) and not isinstance(min_items, bool) and len(value) < min_items:
            return f"{path} has fewer than minItems {min_items}"
        max_items = schema.get("maxItems")
        if isinstance(max_items, int) and not isinstance(max_items, bool) and len(value) > max_items:
            return f"{path} has more than maxItems {max_items}"
        prefix_items = schema.get("prefixItems")
        start_idx = 0
        if isinstance(prefix_items, (list, tuple)):
            for idx, item_schema in enumerate(prefix_items):
                if idx >= len(value):
                    break
                if isinstance(item_schema, Mapping):
                    err = _validate_schema_node(
                        value[idx],
                        item_schema,
                        root_schema=root_schema,
                        path=f"{path}[{idx}]",
                        depth=depth + 1,
                        active_refs=active_refs,
                    )
                    if err is not None:
                        return err
                start_idx = idx + 1
        items_schema = schema.get("items")
        if isinstance(items_schema, Mapping):
            for idx in range(start_idx, len(value)):
                err = _validate_schema_node(
                    value[idx],
                    items_schema,
                    root_schema=root_schema,
                    path=f"{path}[{idx}]",
                    depth=depth + 1,
                    active_refs=active_refs,
                )
                if err is not None:
                    return err

    if isinstance(value, dict):
        required = schema.get("required")
        if isinstance(required, (list, tuple)):
            missing = [
                key
                for key in required
                if isinstance(key, str) and key not in value
            ]
            if missing:
                return f"{path} missing required keys: {', '.join(missing)}"
        properties = schema.get("properties")
        prop_map = properties if isinstance(properties, Mapping) else {}
        for key, item in value.items():
            subschema = prop_map.get(key)
            if isinstance(subschema, Mapping):
                err = _validate_schema_node(
                    item,
                    subschema,
                    root_schema=root_schema,
                    path=f"{path}.{key}",
                    depth=depth + 1,
                    active_refs=active_refs,
                )
                if err is not None:
                    return err
        additional = schema.get("additionalProperties")
        if additional is False:
            extras = [key for key in value if key not in prop_map]
            if extras:
                return f"{path} has unexpected properties: {', '.join(extras)}"
        elif isinstance(additional, Mapping):
            for key, item in value.items():
                if key in prop_map:
                    continue
                err = _validate_schema_node(
                    item,
                    additional,
                    root_schema=root_schema,
                    path=f"{path}.{key}",
                    depth=depth + 1,
                    active_refs=active_refs,
                )
                if err is not None:
                    return err

    return None


def validate_observation_schema(
    value: object, schema: Mapping[str, Any] | None
) -> tuple[bool, str]:
    """Validate a decoded JSON observation against a bounded JSON schema subset."""
    if not schema:
        return True, "no output schema constraints declared"
    if not isinstance(schema, Mapping):
        return False, "observation output_schema must be a JSON object"
    err = _validate_schema_node(
        value,
        schema,
        root_schema=schema,
        path="$",
        depth=0,
        active_refs=frozenset(),
    )
    if err is not None:
        return False, err
    return True, "observation matches output_schema"


def validate_observation_bytes(
    data: bytes, schema: Mapping[str, Any] | None
) -> tuple[bool, str]:
    """Decode strict JSON observation bytes and validate against ``schema``."""
    try:
        value = _json(data)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, OverflowError, RecursionError) as exc:
        return False, f"observation is not valid strict JSON ({type(exc).__name__})"
    return validate_observation_schema(value, schema)
