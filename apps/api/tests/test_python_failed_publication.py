import json
import sys
import traceback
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
    report = _failed_report().model_copy(update={
        "evidence_refs": ("artifact:chart-7",),
    })
    encoded = encode_python_report(report)
    restored = decode_python_report(encoded)

    assert restored == report
    assert restored.outcome == "python_exception"
    assert restored.diagnostics.exception_type == "KeyError"
    assert restored.source_digest == report.source_digest
    assert restored.evidence_refs == ("artifact:chart-7",)


def test_incomplete_diagnostics_cannot_be_encoded_or_decoded():
    report = _failed_report(available=False).model_copy(update={
        "diagnostics": DiagnosticSummaryV1(
            stderr="raw incomplete output",
            diagnostics_available=False,
        )
    })

    with pytest.raises(ValueError, match="invalid Python execution report"):
        encode_python_report(report)

    encoded = json.dumps(report.model_dump(mode="json"))
    with pytest.raises(ValueError, match="invalid Python execution report"):
        decode_python_report(encoded)


def test_encode_revalidates_mutated_report_invariants():
    invalid = _failed_report().model_copy(update={"exit_code": 0})

    with pytest.raises(ValueError, match="invalid Python execution report"):
        encode_python_report(invalid)


def test_encode_invalid_copied_report_never_warns_or_retains_secret(recwarn):
    secret = "RAW_SECRET=synthetic-secret"
    invalid = _failed_report().model_copy(update={"exit_code": secret})

    with pytest.raises(ValueError, match="invalid Python execution report") as failure:
        encode_python_report(invalid)

    assert not recwarn
    _assert_secret_absent_from_exception_graph(failure.value, secret)


@pytest.mark.parametrize("codec", ["encode", "decode"])
def test_codec_error_suppresses_but_does_not_erase_ambient_context(codec, recwarn):
    secret = "RAW_SECRET=ambient-synthetic-value"
    ambient = RuntimeError(secret)
    invalid_report = _failed_report().model_copy(update={"exit_code": secret})
    invalid_payload = '{"schema_version":1,"sentinel":"' + secret + '"}'
    if codec == "encode":
        def operation():
            return encode_python_report(invalid_report)
    else:
        def operation():
            return decode_python_report(invalid_payload)

    try:
        raise ambient
    except RuntimeError:
        caller_exception = sys.exception()
        with pytest.raises(ValueError, match="invalid Python execution report") as failure:
            operation()
        assert failure.value.__context__ is caller_exception
        assert failure.value.__suppress_context__
        assert secret not in repr(failure.value.args)
        assert secret not in "".join(traceback.format_exception(failure.value))
        assert sys.exception() is caller_exception

    assert not recwarn


def _assert_secret_absent_from_exception_graph(error, secret):
    pending = [error]
    visited = set()
    while pending:
        current = pending.pop()
        if id(current) in visited:
            continue
        visited.add(id(current))
        assert secret not in repr(current.args)
        assert secret not in str(current)
        pending.extend(
            linked for linked in (current.__cause__, current.__context__)
            if linked is not None
        )


@pytest.mark.parametrize("available", [True, False])
def test_arbitrary_findings_are_rejected_without_trusting_redaction_provenance(available):
    report = _failed_report(available=available).model_copy(update={
        "findings": ("RAW_SECRET=synthetic-secret",),
    })

    with pytest.raises(ValueError, match="invalid Python execution report"):
        encode_python_report(report)


@pytest.mark.parametrize("version", [None, True, 1.0, "1"])
def test_decoder_requires_exact_integer_schema_version(version):
    data = _failed_report().model_dump(mode="json")
    if version is None:
        del data["schema_version"]
    else:
        data["schema_version"] = version

    with pytest.raises(ValueError, match="invalid Python execution report"):
        decode_python_report(json.dumps(data))


@pytest.mark.parametrize(
    "payload",
    [
        lambda data: data.replace('"schema_version":1', '"schema_version":1,"schema_version":1'),
        lambda data: data.replace('"diagnostics":{', '"diagnostics":{"stderr":"duplicate",'),
    ],
)
def test_decoder_rejects_duplicate_json_keys(payload):
    data = encode_python_report(_failed_report())
    with pytest.raises(ValueError, match="invalid Python execution report"):
        decode_python_report(payload(data))


def test_decoder_bounds_utf8_input_before_json_parsing():
    from src.openship.execution.python_publication import MAX_ENCODED_REPORT_BYTES

    data = encode_python_report(_failed_report())
    at_limit = data + (" " * (MAX_ENCODED_REPORT_BYTES - len(data.encode("utf-8"))))
    assert decode_python_report(at_limit).outcome == "python_exception"

    oversized = at_limit + " "
    with pytest.raises(ValueError, match="invalid Python execution report") as failure:
        decode_python_report(oversized)
    assert " " * 32 not in str(failure.value)


@pytest.mark.parametrize(
    "payload",
    [
        '{"schema_version":1,"sentinel":"RAW_SECRET=synthetic-secret"}',
        '{"schema_version":1,"deep":' + "[" * 2000 + "0" + "]" * 2000 + "}",
        '{"schema_version":1,"bad":"\\ud800"}',
    ],
)
def test_invalid_input_errors_do_not_expose_payload_or_chain(payload):
    with pytest.raises(ValueError, match="invalid Python execution report") as failure:
        decode_python_report(payload)
    _assert_secret_absent_from_exception_graph(failure.value, "RAW_SECRET")
    assert "RAW_SECRET" not in "".join(traceback.format_exception(failure.value))


@pytest.mark.parametrize("payload", ["{}", "[]", "not-json"])
def test_decoder_rejects_malformed_or_unknown_report(payload):
    with pytest.raises(ValueError):
        decode_python_report(payload)
