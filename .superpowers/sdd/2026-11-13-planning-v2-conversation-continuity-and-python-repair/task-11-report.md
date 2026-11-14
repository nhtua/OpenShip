# Task 11 — failed Python evidence publication foundation

**Status: isolated fail-closed codec foundation only; Task 11 and Checkpoint C
remain open.** This does not implement the requested client → gateway → ledger
→ transcript/API publication or claim end-to-end/production integration.

## Dependency ruling

The prerequisite evidence does not permit safe wiring:

- Task 7's stage reconciliation helper has no production publication/replay
  integration; its report explicitly leaves worker-level publication recovery
  open.
- Task 9's typed report is not consumed by the maintained production
  `python_execute` handler/catalog. The handler remains on its legacy result
  model. Best-effort Rayloc output is only trustworthy when the client marks
  diagnostics available; unavailable/incomplete diagnostics must never be
  surfaced.
- Task 10 leaves source capture/attempt pointers, storage-stage retry and
  post-publication reconciliation open. A source reference cannot safely be
  treated as authorized lineage for a durable failed report here.

Accordingly, no gateway, capability, handler, projection, migration, event,
attempt, reservation, or output-artifact behavior was changed. No v6 clock
path was wired, v6 was not enabled, and unresolved allowance gates are not
claimed.

## Implemented foundation

Added `apps/api/src/openship/execution/python_publication.py`, a narrow schema-1
codec. It provides deterministic report encoding and strict decoding through
the existing `PythonExecutionReportV1` contract. It rejects malformed/unknown
reports and rejects any diagnostic text, exception details, or source line
when `diagnostics_available` is false. It intentionally has no database,
storage, client, or publication side effects.

Added `apps/api/tests/test_python_failed_publication.py` for report roundtrip
of a Python exception (including source digest and actionable `KeyError`),
fail-closed incomplete diagnostics, and malformed payload rejection.

## Fix round 1 — codec validation and parser hardening

Independently verified the five findings. The prior encoder serialized a
`model_copy(update=...)` report without validating it, Pydantic coerced
`true`, `1.0`, and `"1"` to the literal schema version, `model_validate_json`
accepted duplicate keys, arbitrary `findings` strings were serialized even
when diagnostics were unavailable, and validation exceptions retained the
input in their chained context.

Added serialized-model revalidation on encode; explicit exact-integer schema
preflight; duplicate-key rejection at every JSON object depth; a 512 KiB
UTF-8 encoded-input bound before parsing; and generic sanitized `ValueError`
failures with suppressed exception chaining. `diagnostics_available=False`
now rejects every finding as well as diagnostic strings. Findings at either
availability state are restricted to the static safe codes
`invalid output listing`, `output listing exceeded limit`, and
`unexpected output file`.

This codec **does not establish Rayloc provenance** and cannot prove that
`diagnostics_available=True` reflects a completed redaction. The accepted
diagnostic strings remain subject to the user-approved best-effort Rayloc
limitations; callers must preserve that trust boundary. The code does not
claim universal secret detection. Process completion and exit facts remain
validated and retained independently of diagnostic availability.

### Exact RED/GREEN and checks

- RED: from `apps/api`,
  `uv run pytest -q tests/test_python_failed_publication.py` — **12 failed,
  6 passed**. Reproduced mutated invalid exit code acceptance, arbitrary
  finding serialization, bool/float/string/missing schema version acceptance,
  duplicate top-level/nested keys, absent size bound, and leaked exception
  context.
- GREEN focused regressions: from `apps/api`,
  `uv run pytest -q tests/test_python_failed_publication.py tests/test_python_execution_reports.py tests/test_sandbox_diagnostics.py tests/sandboxes/test_client.py tests/sandboxes/test_tool.py tests/sandboxes/test_python_tool.py`
  — **199 passed**, one pre-existing SQLAlchemy deprecation warning.
- Boundary/security coverage includes exactly-512-KiB UTF-8 input accepted
  and 512 KiB + 1 rejected; nested duplicate keys; malformed/deep JSON;
  invalid Unicode/surrogates; arbitrary synthetic `RAW_SECRET` findings;
  exception chaining and formatted traceback checks.
- `uv run ruff check src/openship/execution/python_publication.py tests/test_python_failed_publication.py`
  — **All checks passed**.
- `git diff --check` — **clean**.

## Remaining acceptance gates

- No actual maintained-client typed-report consumer or synthetic HTTP client →
  gateway integration.
- No durable evidence artifact, atomic operation/report publication, replay
  after reload, event/outbox intent, transcript/API projection, or source
  lineage authorization.
- No failed-output deliverable enforcement or user-facing actionable tool
  message.
- No storage/quota, publication-gap, stale-lease, reservation-release, or
  attempt-outcome qualification.
- No legacy success reload regression was added in this task.
- Static allow-listed finding strings may require a future versioned machine
  code migration before real typed reports can use the codec; this round does
  not wire or transform production findings.
- Tasks 7, 9, and 10 remain partial/open. No full-suite qualification is
  claimed; the previously recorded full suite had 2399 passed, 143 skipped,
  3 failed, and 60 errors with causes unqualified.

## Fix round 2 — exception isolation and identity trust boundary

Independent RED reproduced both exception-channel findings. An invalid
`model_copy(update=...)` exit code emitted Pydantic's
`PydanticSerializationUnexpectedValue` warning with the synthetic
`RAW_SECRET=synthetic-secret`; decode errors raised `ValueError` with
`ValidationError` still reachable through `__context__`, including the raw
sentinel in Pydantic's rendered error text.

Encoding now asks Pydantic to treat serializer mismatches as errors rather
than emitting warnings. Encode and decode catch only expected validation,
serialization, parse, Unicode, recursion, and numeric failures, leave the
exception handler, then raise the sanitized public error with no cause or
context. Regression tests inspect warning capture and recursively inspect
exception args, string representations, `__cause__`, `__context__`, and
formatted traceback for the sentinel. The no-warning behavior is local to
Pydantic's serialization call; no process-wide warning filter is changed.

The identity/reference review found a limit the isolated codec cannot close
safely: UUID authority fields and the source digest have syntax/shape
validation, but `step_id` is only bounded text and `evidence_refs` are
syntactically constrained identifiers, not provenance-authorized references.
Identifiers can still be arbitrary sensitive-looking text while matching the
contract. The codec must not claim general raw-text/secret detection or
authorization. Production publication must validate these fields against
trusted task/source lineage and authorized evidence before persistence or
projection, and fail closed until that integration exists. This round retains
valid identifier behavior (including `artifact:chart-7`) and does not invent a
new identifier grammar.

### Exact RED/GREEN and verification

- RED, from `apps/api`:
  `uv run pytest -q tests/test_python_failed_publication.py::test_encode_invalid_copied_report_never_warns_or_retains_secret tests/test_python_failed_publication.py::test_invalid_input_errors_do_not_expose_payload_or_chain`
  — **2 failed, 2 passed**. The invalid encode emitted a warning; decode's
  `__context__` included the sentinel. The other malformed inputs had no
  sentinel-bearing exception state.
- GREEN same command — **4 passed**, one pre-existing SQLAlchemy deprecation
  warning.
- Existing valid-reference roundtrip:
  `uv run pytest -q tests/test_python_failed_publication.py::test_failed_report_codec_replays_versioned_evidence`
  — **1 passed**, one pre-existing SQLAlchemy deprecation warning.
- Full focused lane, from `apps/api`:
  `uv run pytest -q tests/test_python_failed_publication.py tests/test_python_execution_reports.py tests/test_sandbox_diagnostics.py tests/sandboxes/test_client.py tests/sandboxes/test_tool.py tests/sandboxes/test_python_tool.py`
  — **200 passed**, one pre-existing SQLAlchemy deprecation warning.
- `uv run ruff check src/openship/execution/python_publication.py tests/test_python_failed_publication.py`
  — **All checks passed**; `git diff --check` — **clean**.
- Normal hooks on implementation commit `b3802f7` — API Ruff, API unit tests,
  and staged Rayloc secret scan **Passed**; Vue checks skipped because no
  frontend files changed.

Open risk: syntactically valid but externally supplied task/evidence identity
strings remain untrusted by the codec alone. No durable publisher is wired,
so this is an explicit production publication gate, not an assertion that the
codec sanitized or authorized those values.

## Fix round 3 — ambient exception context

RED independently reproduced both codec functions called from inside a
caller-owned `except` containing `RAW_SECRET=ambient-synthetic-value`. Python
attached the ambient exception as the sanitized error's `__context__`; because
the error was raised without suppression, its formatted traceback included
that caller exception. The previous round's statement that the API error had
no context was therefore too broad.

The public sanitized `ValueError` is now raised with `from None` after the
inner validation/serialization handler has exited. This hides ambient
exception context from the formatted traceback and keeps codec-internal
validation exceptions out of the exception chain. It does **not** erase
Python's ambient `__context__` reference: callers can still inspect it
programmatically. No caller exception state or global warning behavior is
changed. Callers/loggers must not traverse ambient exception chains that may
contain sensitive values; future production integration needs safe logging at
its own exception boundary. A separate non-raising API was not necessary for
this isolated codec.

Tests distinguish these cases: without an ambient exception, invalid encode
and decode exceptions have no sensitive internal cause/context; under an
ambient `except`, `__context__` is the original caller exception, suppression
is enabled, and the formatted codec traceback excludes its sentinel. The
invalid copied-model encode emits no Pydantic warning; warning capture stays
local to the test/serialization call.

### Exact RED/GREEN and verification

- RED, from `apps/api`:
  `uv run pytest -q tests/test_python_failed_publication.py::test_codec_error_suppresses_but_does_not_erase_ambient_context`
  — **2 failed**: both functions retained caller context without suppressing
  formatted traceback output.
- GREEN regression command, from `apps/api`:
  `uv run pytest -q tests/test_python_failed_publication.py::test_codec_error_suppresses_but_does_not_erase_ambient_context tests/test_python_failed_publication.py::test_encode_invalid_copied_report_never_warns_or_retains_secret tests/test_python_failed_publication.py::test_invalid_input_errors_do_not_expose_payload_or_chain`
  — **6 passed**, one pre-existing SQLAlchemy deprecation warning.
- Final focused lane, from `apps/api`:
  `uv run pytest -q tests/test_python_failed_publication.py tests/test_python_execution_reports.py tests/test_sandbox_diagnostics.py tests/sandboxes/test_client.py tests/sandboxes/test_tool.py tests/sandboxes/test_python_tool.py`
  — **202 passed**, one pre-existing SQLAlchemy deprecation warning.
- `uv run ruff check src/openship/execution/python_publication.py tests/test_python_failed_publication.py`
  — **All checks passed**; `git diff --check` — **clean**.
- Normal hooks on implementation commit `39b25f6` — API Ruff, API unit tests,
  and staged Rayloc secret scan **Passed**; Vue checks skipped because no
  frontend files changed.

The full suite remains unqualified: previously recorded 2399 passed, 143
skipped, 3 failed, and 60 errors. Identity/reference provenance remains an
open production publication gate as documented above.
