"""Fail-closed codec for versioned Python execution evidence.

This module deliberately does not publish artifacts or mutate operation state.
Those actions require the maintained-client and authority/replay integrations.
"""

import json
from typing import Any

from pydantic import ValidationError
from pydantic_core import PydanticSerializationError

from src.openship.sandboxes.reports import PythonExecutionReportV1

MAX_ENCODED_REPORT_BYTES = 512 * 1024
_SAFE_FINDINGS = frozenset({
    "invalid output listing",
    "output listing exceeded limit",
    "unexpected output file",
})
_INVALID_REPORT_ERRORS = (
    ValidationError,
    PydanticSerializationError,
    TypeError,
    ValueError,
    UnicodeError,
    RecursionError,
    OverflowError,
)


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _validate_diagnostic_availability(report: PythonExecutionReportV1) -> None:
    diagnostics = report.diagnostics
    if not diagnostics.diagnostics_available:
        if any((
            diagnostics.stdout,
            diagnostics.stderr,
            diagnostics.exception_type,
            diagnostics.exception_message,
            diagnostics.source_line is not None,
        )):
            raise ValueError("unavailable diagnostics must not contain diagnostic evidence")
        if report.findings:
            raise ValueError("unavailable diagnostics must not contain findings")
    if any(value not in _SAFE_FINDINGS for value in report.findings):
        raise ValueError("report findings must use known safe codes")


def encode_python_report(report: PythonExecutionReportV1) -> str:
    """Serialize a valid report; caller remains responsible for redaction provenance."""
    try:
        encoded = json.dumps(
            report.model_dump(mode="json", warnings="error"),
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        if len(encoded.encode("utf-8", errors="strict")) > MAX_ENCODED_REPORT_BYTES:
            raise ValueError("encoded Python report exceeds size limit")
        # model_copy(update=...) bypasses Pydantic validation; use the decoder
        # as the single validation boundary for serialized data.
        decode_python_report(encoded)
    except _INVALID_REPORT_ERRORS:
        invalid = True
    else:
        invalid = False
    if invalid:
        raise ValueError("invalid Python execution report") from None
    return encoded


def decode_python_report(encoded: str) -> PythonExecutionReportV1:
    """Decode bounded schema-1 JSON without leaking invalid input in exceptions."""
    try:
        encoded_bytes = encoded.encode("utf-8", errors="strict")
        if len(encoded_bytes) > MAX_ENCODED_REPORT_BYTES:
            raise ValueError("encoded Python report exceeds size limit")
        data = json.loads(encoded, object_pairs_hook=_reject_duplicate_keys)
        if not isinstance(data, dict) or type(data.get("schema_version")) is not int:
            raise ValueError("schema version must be an integer")
        if data["schema_version"] != 1:
            raise ValueError("unsupported schema version")
        report = PythonExecutionReportV1.model_validate_json(encoded)
        _validate_diagnostic_availability(report)
    except _INVALID_REPORT_ERRORS:
        invalid = True
        report = None
    else:
        invalid = False
    if invalid:
        raise ValueError("invalid Python execution report") from None
    return report
