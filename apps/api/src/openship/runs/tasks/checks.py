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
import struct
import warnings
import zlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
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


def _strict_png_dimensions(data: bytes) -> tuple[int, int] | None:
    """Validate a bounded non-interlaced 8-bit PNG stream.

    Pillow's decoder is still used for pixel decoding, but it can tolerate some
    truncated zlib trailers. This small, byte-bounded gate verifies chunk CRCs
    and requires a complete zlib stream with exactly the scanline byte count.
    Other formats and PNG variants outside this deliberately narrow subset are
    unsupported and must not pass this structural criterion.
    """
    if not data.startswith(PNG_SIGNATURE):
        return None

    offset = len(PNG_SIGNATURE)
    dimensions = None
    channels = None
    idat_started = False
    idat_chunks: list[bytes] = []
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
        if chunk_end > len(data) or not kind.isalpha():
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


def evaluate_criterion(
    check: CompletionCriterion, *, evidence: Mapping[UUID, bytes]
) -> CriterionResult:
    """Evaluate deterministic evidence checks; ambiguity and unsupported checks fail closed."""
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

        # Semantic and future criterion variants are intentionally not delegated
        # to a model or interpreted as executable expressions.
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
