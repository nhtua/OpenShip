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
- The focused tests and Ruff above ran. No whole suite, integration, live, or
  paid lanes are claimed.
