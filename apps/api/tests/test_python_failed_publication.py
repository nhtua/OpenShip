import json
from uuid import uuid4

import pytest

from src.openship.execution.python_publication import (
    decode_python_report,
    encode_python_report,
)
from src.openship.sandboxes.reports import (
    DiagnosticSummaryV1,
    PythonExecutionReportV1,
)


def _failed_report(*, available=True):
    return PythonExecutionReportV1(
        operation_id=uuid4(),
        run_id=uuid4(),
        source_artifact_id=uuid4(),
        source_digest="a" * 64,
        outcome="python_exception",
        completion_observed=True,
        exit_code=1,
        diagnostics=DiagnosticSummaryV1(
            stderr="KeyError: temperature" if available else "",
            exception_type="KeyError" if available else None,
            exception_message="temperature" if available else None,
            diagnostics_available=available,
        ),
    )


def test_failed_report_codec_replays_versioned_evidence():
    report = _failed_report()
    encoded = encode_python_report(report)
    restored = decode_python_report(encoded)

    assert restored == report
    assert restored.outcome == "python_exception"
    assert restored.diagnostics.exception_type == "KeyError"
    assert restored.source_digest == report.source_digest


def test_incomplete_diagnostics_cannot_be_encoded_or_decoded():
    report = _failed_report(available=False).model_copy(update={
        "diagnostics": DiagnosticSummaryV1(
            stderr="raw incomplete output",
            diagnostics_available=False,
        )
    })

    with pytest.raises(ValueError, match="unavailable diagnostics"):
        encode_python_report(report)

    encoded = json.dumps(report.model_dump(mode="json"))
    with pytest.raises(ValueError, match="unavailable diagnostics"):
        decode_python_report(encoded)


@pytest.mark.parametrize("payload", ["{}", "[]", "not-json"])
def test_decoder_rejects_malformed_or_unknown_report(payload):
    with pytest.raises(ValueError):
        decode_python_report(payload)
