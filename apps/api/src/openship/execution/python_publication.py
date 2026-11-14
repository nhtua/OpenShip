"""Fail-closed codec for versioned Python execution evidence.

This module deliberately does not publish artifacts or mutate operation state.
Those actions require the maintained-client and authority/replay integrations.
"""

import json

from pydantic import ValidationError

from src.openship.sandboxes.reports import PythonExecutionReportV1


def _validate_diagnostic_availability(report: PythonExecutionReportV1) -> None:
    diagnostics = report.diagnostics
    if not diagnostics.diagnostics_available and any((
        diagnostics.stdout,
        diagnostics.stderr,
        diagnostics.exception_type,
        diagnostics.exception_message,
        diagnostics.source_line is not None,
    )):
        raise ValueError("unavailable diagnostics must not contain diagnostic evidence")


def encode_python_report(report: PythonExecutionReportV1) -> str:
    """Serialize a validated report without ever preserving incomplete diagnostics."""
    _validate_diagnostic_availability(report)
    return json.dumps(
        report.model_dump(mode="json"),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def decode_python_report(encoded: str) -> PythonExecutionReportV1:
    """Decode only schema-1 reports and reject malformed or unsafe evidence."""
    try:
        report = PythonExecutionReportV1.model_validate_json(encoded)
    except (ValidationError, TypeError, ValueError) as exc:
        raise ValueError("invalid Python execution report") from exc
    _validate_diagnostic_availability(report)
    return report
