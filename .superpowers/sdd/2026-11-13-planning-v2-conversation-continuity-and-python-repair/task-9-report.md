# Task 9 implementation report

## Debugging and RED evidence

Reproduced the four reported regressions by exact names:

- `tests/sandboxes/test_client.py::test_execute_rejects_missing_or_nonzero_completion_without_retry[...exit_code...1...]`
- `tests/sandboxes/test_client.py::test_combined_diagnostics_over_limit_fail_without_result`
- `tests/sandboxes/test_client.py::test_diagnostics_limit_counts_decoded_bytes_not_json_escape_bytes`
- `tests/sandboxes/test_tool.py::test_nonzero_or_missing_completion_never_publishes_success[nonzero]`

The client had collapsed a known nonzero terminal event into `SandboxUnavailable`,
then the gateway/tool path treated the failed `ExecutionResult` as invalid outputs.
The old Python and analysis tool versions still have only the legacy
`provider_unavailable` failure contract; Task 9 keeps that behavior there, while
the client now retains completion/diagnostics for a typed-report consumer. Thus
the tool-level legacy assertion is preserved, not weakened. The previous
capture also rejected rather than clipped logs and stripped unsafe NULs.

Focused RED was also observed for the original report/sanitizer tests
(2 failed, 3 passed: test helper signature and source-path normalization).
Added regression coverage for output-fetch failure following completion,
malformed/duplicate/no completion, cross-capture credential carry, and backend
identity binding.

## Changes

- Added strict versioned Python execution report and bounded failure-envelope
  serialization.
- Added streaming bounded diagnostic capture with secret-pattern masking,
  control/ANSI stripping, host-path normalization, cross-frame carry, and
  bounded head/tail retention.
- Preserved observed nonzero command completion as an `ExecutionResult` rather
  than mapping it to provider unavailability.
- Preserved completion and diagnostics when output transfer returns an HTTP
  infrastructure error; records generic unavailable-evidence status, not
  fabricated program failure. Missing/extra aliases are explicit findings.
- Added backend report binding from admitted request identity and client-owned
  process observations, with no identity/authority fields on the observation.
- Kept v1-v5 tool failure mapping unchanged; v6 remains gated off.
- Added report and sanitizer behavior tests.

No schema/migration changes were made and the v6 feature gate was not enabled.

## GREEN evidence

`uv run pytest -q tests/test_python_execution_reports.py tests/test_sandbox_diagnostics.py tests/sandboxes/test_client.py tests/sandboxes/test_tool.py::test_nonzero_or_missing_completion_never_publishes_success tests/sandboxes/test_python_tool.py`

Result: **88 passed**, one existing SQLAlchemy deprecation warning.

`uv run ruff check src/openship/sandboxes/reports.py src/openship/sandboxes/diagnostics.py src/openship/sandboxes/client.py src/openship/sandboxes/contracts.py src/openship/sandboxes/tool.py src/openship/sandboxes/python_tool.py tests/test_python_execution_reports.py tests/test_sandbox_diagnostics.py tests/sandboxes/test_client.py`

Result: **All checks passed**.

## Limitations

- Durable publication of the typed report/artifact is owned by later tasks;
  this task adds client observations and backend identity binding but does not
  add schema or migration changes.
- No integration, live, or paid lanes are claimed.

## Fix round 1 (d7b3273)

### RED evidence and root cause

The exact controller reproduction
`feed("stderr", "token=secret" + "x" * 250)` failed: carry began after the
credential label, so finishing sanitized only the suffix and leaked the value.
The exact RED command for the two controller cases reported **2 failed**:
credential text leaked from carry, and source-path normalization lost the
script filename after a split OSC sequence. A separate quoted-secret RED
reported the unquoted continuation (including `private`) in retained output.
An internal-state assertion also demonstrated a split Windows host path was
retained verbatim between feeds.
An end-to-end synthetic chart test reported `succeeded` for invalid PNG bytes.
Added tests for long credentials across feed/head-tail boundaries, quoted values
with spaces, split OSC/path sequences, Windows host paths, and retained memory
containing no raw synthetic credential. Envelope/report REDs also caught
discarded references, missing observation flags/findings, and certainty
inconsistency.

### Round changes

- Replaced raw text carry with a bounded per-character sanitizer state machine
  for credential labels/quoted values, ANSI CSI/OSC sequences, host paths and
  source-line normalization. Path state stores only a source-name matcher and
  bounded numeric line state, not path text. Only sanitized data enters the
  head/tail buffers; unfinished secrets/escapes are discarded.
- Fixed truncation flags to report data actually omitted, not data retained in
  the tail. Combined retained stdout/stderr remains at most 256 KiB.
- Wired `ExecutionResult` through client-owned `PythonProcessObservationV1`
  into backend-bound `PythonExecutionReportV1`. Findings and redaction flags
  survive conversion; reports parse traceback type/message/source line and
  enforce completion, outcome and task identity invariants.
- The four required report behavior tests now run synthetic OpenSandbox
  transport frames through the client, observation conversion and report
  classification.
- Malformed/trailing frames after a terminal event remain uncertain; a provider
  `error` frame is not terminal and a later valid completion is honored.
- Known completion survives malformed output listings, unsupported download
  encodings, oversized outputs and incomplete/failed downloads, classified as
  output findings or infrastructure failure. No rerun occurs.
- Added explicit `diagnostics_mode="legacy"|"typed"`: v1-v5 defaults retain the
  prior over-limit failure behavior; typed capture clips while preserving
  completion. The v6 gate remains off.
- The failure envelope clips UTF-8/JSON-escaped values and retains bounded
  findings/evidence references plus truncation flags within 16 KiB.
- Declared output bytes now go through the existing validators before report
  classification; invalid content is reported by alias and validator code.
  Legacy analysis retains its established `invalid_tool_output` mapping.

### Round GREEN evidence

`uv run pytest -q tests/test_python_execution_reports.py tests/test_sandbox_diagnostics.py tests/sandboxes/test_client.py tests/sandboxes/test_tool.py tests/sandboxes/test_python_tool.py`

Result: **153 passed**, one existing SQLAlchemy deprecation warning.

`uv run ruff check src/openship/sandboxes/diagnostics.py src/openship/sandboxes/reports.py src/openship/sandboxes/contracts.py src/openship/sandboxes/client.py src/openship/sandboxes/outputs.py src/openship/sandboxes/tool.py src/openship/sandboxes/python_tool.py tests/test_sandbox_diagnostics.py tests/test_python_execution_reports.py tests/sandboxes/test_client.py`

Result: **All checks passed**.

Round 1 implementation commit: `6697f8e` (on top of `d7b3273`). Its required
commit hook passed API Ruff, the selected API unit-test lane, and the staged
secret scan. Vue checks were skipped because no frontend files changed. The
hook did not provide a test count in its summary; the exact focused count above
is the reported count. No integration/live/paid calls were run.
