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

## Fix round 2 (requested on 34e2239)

### Finding-by-finding RED evidence

The controller's exact synthetic reproduction was independently repeated:
`feed("stderr", "token= secretvalue")` yielded
`token=[REDACTED] secretvalue`. Added adversarial tests then reproduced:

1. Whitespace after `token=`, repeated whitespace before `=`, double-space
   `Bearer`, escaped quotes inside quoted values, mixed-case `/Users/`, and
   paths containing spaces all leaked or remained unnormalized. Parametrized
   splits exercise every boundary in the whitespace-token frame. A 100,000
   character key separator also showed raw carry growing to 100,005 characters.
2. Inspection found no authorized v6 production consumer to route through:
   `python_execute` remains catalog version `1.0.0`; its definition binds the
   legacy `PythonObservation` result and `python_tool.py` only branches specially
   for schema version 5. This is an architectural gate, not a client-only
   wiring defect. v6 remains disabled; this criterion is **open** rather than
   bypassed.
3. A client transport test with a valid completion followed by an unterminated
   trailing frame raised uncertainty but left `client.command_uncertain` false.
4. A synthetic non-HTTP exception while streaming the output listing escaped
   without a report; malformed listing types and supervisor stop after a
   received completion also exercised completion disposition.
5. The envelope clipped evidence references and lacked an explicit omission
   flag. The RED assertion required complete validated references to survive
   and a flag when whole invalid/oversized references are omitted.
6. Supervisor stop after a valid completion initially marked the command
   uncertain; caller cancellation during output fetch discarded access to the
   already observed completion report. Tests require cancellation to propagate
   while retaining an attached infrastructure report and not retaining a
   command-uncertainty reservation.
7. A synthetic 200-character exception type caused report validation to throw,
   erasing the known exit code.
8. A multibyte `é` precisely at the head byte boundary was reordered behind a
   later `b` and caused a false truncation flag. A very large synthetic
   `source_name` was also tested against repeated normalized source locations.
9. One synthetic network chunk containing two individually sub-2-MiB frames
   plus completion was rejected because the client capped aggregate bytes
   before splitting frames.
10. A listing with 100 unexpected files generated 100 findings and failed
    report validation at the eight-finding contract bound.

These were synthetic values only. No real credentials or provider payloads
were used.

### Round 2 changes

- Credential prefix handling now consumes arbitrary key-separator whitespace
  without retaining it, handles leading value whitespace, doubled Bearer
  whitespace and escaped quotes. Host path matching is case-insensitive and
  path state tracks source-name/line facts without retaining host-path text;
  spaces stay within the path until a structural delimiter.
- Diagnostic output is flushed into bounded head/tail storage in 4-KiB
  increments. UTF-8 byte counting avoids an input-sized encoded copy.
  Head/tail transition stays ordered at multibyte boundaries; final source-name
  expansion is capped and final per-stream output is bounded, with truncation
  flags updated for discarded content.
- The command reader now scans each network chunk for newlines and applies the
  existing 2-MiB limit per frame, not to the aggregate network chunk. It does
  not create a list of split frames.
- A malformed/trailing frame leaves the command reservation uncertain. A
  valid terminal frame settles process certainty before output retrieval.
  Cancellation remains cancellation; after completion it carries an attached
  infrastructure report and does not mark the process uncertain.
- Output collection maps malformed listings to findings and unavailable
  evidence (including non-HTTP stream failures/control stop) to bounded
  infrastructure disposition without losing completion.
- Exception type/message are capped with diagnostic truncation flags.
  Unexpected output findings are capped at eight with an explicit
  `additional output findings omitted` marker.
- Evidence references are validated identifiers and are never shortened. The
  envelope preserves complete references; if a future schema expansion makes
  the byte budget impossible, it omits whole references and sets
  `evidence_refs_omitted`. The envelope remains fail-closed above 16 KiB.
- No schema/migration changes. The authorized v6 production consumer remains
  blocked by the current catalog/handler registration; no default caller was
  switched to typed mode and no gate was enabled.

### Round 2 GREEN evidence

Focused command:

`uv run pytest -q tests/test_python_execution_reports.py tests/test_sandbox_diagnostics.py tests/sandboxes/test_client.py tests/sandboxes/test_tool.py tests/sandboxes/test_python_tool.py`

Result: **189 passed**, one existing SQLAlchemy deprecation warning.

Focused Ruff:

`uv run ruff check src/openship/sandboxes/diagnostics.py src/openship/sandboxes/reports.py src/openship/sandboxes/client.py tests/test_sandbox_diagnostics.py tests/test_python_execution_reports.py`

Result: **All checks passed**. `git diff --check` passed.

### Round 2 status and limitations

Findings 1 and 3–10 have focused regression coverage and passed the focused
lane above. Finding 2 remains **open**: a typed report is attached at the
client boundary but production v1–v5 callers still ignore it, and there is no
authorized v6 catalog/handler consumer to integrate without changing the
feature gate or bypassing authorization. No whole-suite, integration, live or
paid-call claims are made. This verified fix round is committed locally; no
push or merge was performed.

## Fix round 3 (requested on fbf0026)

### RED reproductions and diagnosis

Before production edits, ran:

`uv run pytest -q tests/test_sandbox_diagnostics.py::test_json_quoted_credential_pairs_and_escaped_whitespace_are_redacted tests/test_sandbox_diagnostics.py::test_quoted_secret_escape_parity_has_bounded_state_and_accurate_discard_flag tests/test_python_execution_reports.py::test_zero_traceback_line_does_not_erase_observed_completion`

Result: **9 failed**. JSON-quoted `token`/`password` keys leaked synthetic values;
escaped whitespace ended the unquoted secret too early; repeated backslashes
grew `_secret_quote` to 800,001 characters; and traceback line zero raised
validation after completion.

### Round 3 changes

- Sanitizer recognizes quoted credential keys in JSON-style key/value pairs
  as well as unquoted forms. Escaped whitespace inside unquoted values is
  consumed as part of the secret, not treated as a value delimiter.
- Replaced the growing `"escaped:"` quote marker with a constant-size escape
  parity bit. Even slash counts close on the following quote and preserve
  subsequent safe text; odd counts keep quoted-secret mode and mark discarded
  unterminated diagnostic content as truncated.
- The JSON-quoted credential tests feed one character per call, exercising
  every possible chunk split. Escape tests cover odd/even counts and 100,000
  consecutive backslashes, asserting the parser state remains bounded.
- Traceback source lines are emitted only for `1..2_147_483_647`; zero and
  out-of-range values become `None` without changing observed completion.
- v6 remains gated off and has no production typed-report consumer. No schema
  changes or authorization bypasses were made.

### Round 3 GREEN evidence

Focused regression command:

`uv run pytest -q tests/test_sandbox_diagnostics.py::test_json_quoted_credential_pairs_and_escaped_whitespace_are_redacted tests/test_sandbox_diagnostics.py::test_quoted_secret_escape_parity_has_bounded_state_and_accurate_discard_flag tests/test_python_execution_reports.py::test_zero_traceback_line_does_not_erase_observed_completion`

Result: **9 passed**, one existing SQLAlchemy deprecation warning.

Focused sandbox/report lane:

`uv run pytest -q tests/test_python_execution_reports.py tests/test_sandbox_diagnostics.py tests/sandboxes/test_client.py tests/sandboxes/test_tool.py tests/sandboxes/test_python_tool.py`

Result: **198 passed**, one existing SQLAlchemy deprecation warning.

Ruff:

`uv run ruff check src/openship/sandboxes/diagnostics.py src/openship/sandboxes/reports.py tests/test_sandbox_diagnostics.py tests/test_python_execution_reports.py`

Result: **All checks passed**. `git diff --check` passed.

### Round 3 limitations

The quoted-key, escape-state and zero-line regressions are covered and green.
The known architectural limitation from round 2 remains: no authorized v6
production consumer exists in the current catalog/handler wiring, so typed
reports remain unused by production v1–v5 callers. No end-to-end v6 claim,
whole-suite claim, schema change, migration, paid call or live provider call is
made. Round 3 is committed locally only; it was not pushed or merged.

## User-approved Rayloc redesign

The three custom-sanitizer rounds above are historical; their parser,
credential/path/control detection, and claims of sanitizer completeness have
been removed/superseded. This implementation follows the explicit redesign:
Rayloc redaction is best effort and is not a guarantee that every credential is
detected. No claim of complete redaction is made.

### Implementation

- Added bounded `DiagnosticCapture` input (256 KiB combined UTF-8) and a 64 KiB
  per-line limit. Stdout/stderr are processed in separate `rayloc redact`
  invocations, preserving stream identity. Input and Rayloc output are bounded;
  oversize input/line/output discards both streams.
- Rayloc exit 0 means no finding; 1 means findings/redactions; any other status,
  missing executable, I/O error or two-second timeout returns
  `diagnostics_available=false` with empty diagnostic strings. Rayloc stderr
  and error details are discarded; unredacted bytes are never logged.
- Redaction uses asynchronous pipe I/O. It kills/reaps Rayloc on timeout,
  cancellation or oversized output. Capture buffers are cleared on completion,
  failure and cancellation. A final unterminated line is submitted for
  redaction. Completion/exit code are recorded before awaiting redaction, so
  redaction failure does not erase known process completion.
- Added `diagnostics_available` to execution results, process observations,
  reports and model envelopes. Legacy caller selection and oversized-log
  behavior remain unchanged. No authorization/credential-injection boundary,
  feature gate, migration, or v1-v5 tool mapping was changed.
- Added pinned Rayloc installation to the common `apps/api/Dockerfile` runtime
  stage. Production and development targets inherit it. The build fetches
  version `2026.11.7`, verifies the architecture-specific tarball SHA-256,
  installs `/usr/local/bin/rayloc` mode `0755`, owned by root, and checks the
  executable version. No unpinned `curl | sh` is used.
- Updated Task 9's brief, implementation plan, design spec, and development
  guide to describe fail-closed unavailability and best-effort limitations.
  Added ClamAV output scanning as an explicitly unapproved **Proposal** in
  `docs/ideas.md`; no ClamAV dependency or scanner was added.

### RED and verification evidence

- Initial replacement sanitizer-contract tests were run before implementation:
  `uv run pytest -q tests/test_sandbox_diagnostics.py` — **8 failed** with the
  expected missing `rayloc_executable` constructor argument.
- Final focused regression command, from `apps/api`:
  `uv run pytest -q tests/test_sandbox_diagnostics.py tests/test_python_execution_reports.py tests/sandboxes/test_client.py tests/sandboxes/test_tool.py tests/sandboxes/test_python_tool.py`
  — **168 passed**, one pre-existing SQLAlchemy deprecation warning.
- Final full sandbox directory lane, from `apps/api`:
  `uv run pytest -q tests/test_sandbox_diagnostics.py tests/test_python_execution_reports.py tests/sandboxes`
  — **223 passed**, one pre-existing SQLAlchemy deprecation warning.
- Ruff:
  `uv run ruff check src/openship/sandboxes/diagnostics.py src/openship/sandboxes/client.py src/openship/sandboxes/contracts.py src/openship/sandboxes/reports.py tests/test_sandbox_diagnostics.py tests/test_python_execution_reports.py tests/sandboxes/test_client.py`
  — **All checks passed**. `git diff --check` passed.
- Pinned binary verification used the `x86_64-unknown-linux-musl` release asset
  for Rayloc `2026.11.7`. The published SHA-256 and downloaded tarball SHA-256
  both match
  `31f83e7ad5809f24c5876973101dbb4899284c51844353b5f8283bcb9aaa7a76`.
  The pinned binary detected a synthetic Stripe-format token and redacted it;
  the unterminated-final-line test also passed:
  `PATH="<directory-containing-Rayloc-2026.11.7>:$PATH" uv run pytest -q tests/test_sandbox_diagnostics.py::test_installed_rayloc_detects_synthetic_credential_when_available tests/test_sandbox_diagnostics.py::test_installed_rayloc_redacts_unterminated_final_line_when_available`
  — **2 passed**.
- Published Linux musl asset pins:
  - `amd64` / `x86_64`: SHA-256
    `31f83e7ad5809f24c5876973101dbb4899284c51844353b5f8283bcb9aaa7a76`.
  - `arm64` / `aarch64`: SHA-256
    `72859ce6dad85e2dc882e244e08ac3a3375284f3a8696896637ac20dbdccae8c`.
- Isolated image builds (no containers started/replaced, no Dev Stack change):
  `docker build --platform linux/amd64 --target production -t openship-task9-api:production .`,
  `docker build --platform linux/amd64 --target development -t openship-task9-api:development .`,
  and
  `docker build --platform linux/arm64 --target production -t openship-task9-api:production-arm64 .`
  all completed successfully. Non-root UID 1000 ran Rayloc in production/amd64,
  development/amd64 and production/arm64. The production/amd64 and
  production/arm64 images both detected/redacted the synthetic credential;
  all three reported Rayloc `2026.11.7`, root owner, mode `0755`.

### Remaining risks and open work

- Rayloc's detection remains best effort; credentials it does not recognize
  can remain in successful redactor output. This implementation makes no
  universal secret-detection claim.
- Lines above 64 KiB and combined input above 256 KiB discard all diagnostics,
  not just the oversized portion. Known completion/exit remains available.
- Host-path normalization and custom control/ANSI hardening are not retained;
  this follows the user-approved redesign and remains future work. HTML/text
  handling in consumers remains a separate boundary.
- The locally installed `rayloc 2026.10.29` was not treated as equivalent to
  the pinned release. The pinned binary and both image architecture assets
  were separately verified.
- Task 8 remains open. There is still no authorized v6 production typed-report
  consumer; v6 remains gated off. Task 11 owns durable failed-report
publication. No schema migration, live container mutation, Dev Stack
recreation, live/paid provider call, or production deployment was performed.

## Scoped hardening after review of 4ebbf35

### RED evidence

Before production edits, ran the six targeted tests:

`uv run pytest -q tests/test_sandbox_diagnostics.py::test_partial_output_with_success_status_is_unavailable tests/test_sandbox_diagnostics.py::test_early_stdin_close_without_sentinel_fails_closed tests/test_sandbox_diagnostics.py::test_child_wait_is_inside_redaction_deadline_and_child_is_reaped tests/test_sandbox_diagnostics.py::test_redacted_head_tail_keeps_traceback_and_marks_omission tests/sandboxes/test_client.py::test_cancellation_during_command_clears_diagnostic_capture tests/sandboxes/test_client.py::test_legacy_combined_diagnostics_over_limit_fail_without_result`

Result: **5 failed, 1 passed**. The synthetic exit-0 partial-output child was
accepted; a child that closed stdout/stderr then slept exceeded the expected
deadline by 60 seconds; head/tail omission flags were absent; client
cancellation left 18 bytes of raw capture reachable. The combined-limit case
passed with per-line inputs under 64 KiB and combined input at 256 KiB + 1.

### Changes

- Each Rayloc invocation now appends a cryptographically unpredictable
  per-invocation end marker generated only after sandbox input capture. The
  marker is placed on its own final line and must appear exactly once as the
  exact output suffix. Broken pipe/write-close errors, missing/malformed marker,
  and incomplete delivery fail closed with empty diagnostics.
- The lifecycle deadline now covers writer, bounded output reader, and process
  wait. Timeout/cancellation kills and reaps the child; tests cover a child
  closing its pipes before sleeping and a child that exits early.
- `DiagnosticCapture.discard()` clears transient raw bytes. Command collection
  cancellation invokes it before propagating.
- Head/tail retention happens only after successful redaction. Each stream
  retains up to 64 KiB head and 64 KiB tail; truncation flags identify omitted
  middle content. The combined retained result remains at most 256 KiB. The
  regression keeps long stdout separate from a stderr traceback so the latter
  remains available at the tail. An oversized line still fails closed at the
  pre-existing 64 KiB line bound.
- No Rayloc pin, feature gate, legacy mapping, schema, migration, authorization,
  or credential-injection policy changed.

### GREEN evidence

- `uv run pytest -q tests/test_sandbox_diagnostics.py tests/test_python_execution_reports.py tests/sandboxes`
  — **229 passed**, one existing SQLAlchemy deprecation warning.
- The same 229-test command with the pinned `2026.11.7` binary first on `PATH`
  — **229 passed**, one existing SQLAlchemy deprecation warning.
- `uv run ruff check src/openship/sandboxes/diagnostics.py src/openship/sandboxes/client.py tests/test_sandbox_diagnostics.py tests/sandboxes/test_client.py`
  — **All checks passed**. `git diff --check` passed.
- No image recipe changed in this follow-up. The previous report’s isolated
  production/development image-build evidence remains applicable to the same
  pinned Rayloc installation. No container was started or replaced here.

### Integrity limits

The unpredictable suffix verifies that input was delivered through its final
marker and that Rayloc returned a complete-looking terminated output; it
detects truncation before the marker and partial output that omits it. It does
not cryptographically prove that every byte before the marker was transformed
or preserved faithfully. Rayloc exposes no transform-integrity protocol, so
the implementation does not claim stronger integrity or universal secret
detection. A malformed/missing marker is unavailable, never partial output.
Task 8 and the v6 production typed-report consumer remain open; the feature
gate remains off.

## Scoped follow-up to 80d5dbd: framing and UTF-8 boundary corrections

### RED evidence

Added real-subprocess regressions and ran them with pinned Rayloc 2026.11.7:

`PATH="/tmp/rayloc-2026.11.7/rayloc-2026.11.7-x86_64-unknown-linux-musl:$PATH" uv run pytest -q tests/test_sandbox_diagnostics.py::test_installed_rayloc_accepts_maximum_unterminated_input_when_available tests/test_sandbox_diagnostics.py::test_installed_rayloc_head_tail_preserves_utf8_boundaries`

Initial result: **3 failed**. The 256 KiB unterminated input was marked
unavailable; both stdout and stderr head retention split a multibyte UTF-8 code
point and decoded it as U+FFFD. Expanded boundary coverage checks head and tail
cuts independently in both streams.

### Changes

- Output allowance now includes the optional separator newline as well as the
  generated marker and its terminating newline. Marker removal and optional
  separator removal restore an originally unterminated final input line.
- Head/tail byte limits are adjusted inward to UTF-8 code-point boundaries.
  The concatenated retained text is strictly decoded; invalid UTF-8 fails
  closed instead of expanding through replacement characters. Truncation
  remains flagged whenever input bytes were omitted, including boundary
  adjustment. Stream order is preserved and the final encoded combined size is
  bounded by 256 KiB.
- Marker verification, process timeout, cancellation cleanup, schema, Rayloc
  pin, and feature gate remain unchanged.

### GREEN evidence

- Pinned-Rayloc focused regressions:
  `PATH="/tmp/rayloc-2026.11.7/rayloc-2026.11.7-x86_64-unknown-linux-musl:$PATH" uv run pytest -q tests/test_sandbox_diagnostics.py::test_installed_rayloc_accepts_maximum_unterminated_input_when_available tests/test_sandbox_diagnostics.py::test_installed_rayloc_head_tail_preserves_utf8_boundaries`
  — **5 passed**, one existing SQLAlchemy deprecation warning.
- Pinned-Rayloc sandbox/report lane:
  `PATH="/tmp/rayloc-2026.11.7/rayloc-2026.11.7-x86_64-unknown-linux-musl:$PATH" uv run pytest -q tests/test_sandbox_diagnostics.py tests/test_python_execution_reports.py tests/sandboxes`
  — **234 passed**, one existing SQLAlchemy deprecation warning.
- `uv run ruff check src/openship/sandboxes/diagnostics.py tests/test_sandbox_diagnostics.py`
  — **All checks passed**. `git diff --check` passed.
- No provider calls, schema/gate changes, deployment, push, or merge.
