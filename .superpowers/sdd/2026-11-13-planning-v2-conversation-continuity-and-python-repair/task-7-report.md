# Task 7 report — conversation stage replay

## Files

- Added `apps/api/src/openship/runs/sessions/stages.py` and `reconcile.py`.
- Updated v6 graph generation, provider-attempt metadata, transcript publication,
  and worker finalization in `conversation_graph.py`, `attempts.py`,
  `transcript.py`, and `worker.py`.
- Added `apps/api/tests/test_session_stage_replay.py`.

## RED evidence

The first run failed collection because `sessions.stages` did not exist. Once
the interface was introduced, the behavioral RED run reported 2 failures:
generation was invoked twice after replay (`2` rather than `1`), and committed
operation reconciliation returned no operation. Both cases pass after the
implementation.

## Implementation summary

- Stage identities hash the full typed key (session/epoch/run, purpose, plan,
  step/attempt, input/evidence digests, and model binding); committed result
  data is stored in the existing `session_stage_records` row.
- The graph loads a committed generation before calling the model and records
  its provider-attempt reference when available. A successful but unreferenced
  attempt is marked `response_not_committed`; its response is not represented
  as recoverable.
- The worker's publication hook now commits a stable response `Message` and
  session-entry identity before returning the reference for checkpointing.
  Finalization recognizes that same message rather than inserting a duplicate.
- Reconciliation projects committed operation IDs and marks unsettled
  dispatches uncertain without automatic execution.
- No migrations/schema changes were made.

## GREEN evidence

- `uv run pytest -q tests/test_session_stage_replay.py tests/test_conversation_graph.py tests/test_session_context.py tests/test_run_transcript.py tests/test_provider_worker.py tests/test_tool_worker.py`
  — **76 passed**, 2 existing deprecation warnings.
- `uv run ruff check src/openship/runs/sessions/stages.py src/openship/runs/sessions/reconcile.py src/openship/runs/conversation_graph.py src/openship/runs/worker.py src/openship/runs/transcript.py src/openship/providers/attempts.py tests/test_session_stage_replay.py`
  — **passed**.
- `git diff --check` — passed.

## Risks / deferred / unverified

- The operation uncertainty and injected crash-point tests exercise the
  reconciliation/stage helpers with in-process fixtures; they are not
  multi-process PostgreSQL crash tests.
- The lost-response disposition uses the existing `ProviderAttempt.error_code`
  field because this task forbids schema changes. It records that the paid
  response was not committed but does not restore the response body.
- Full suite and live provider/sandbox execution were intentionally not run.

## Commit

`feat: reconcile committed conversation stage effects`

Commit SHA: `f745cc5`

## Fix round 1

### Findings → changes → evidence

- **R7 — publication reconciliation was not wired at worker finalization.**
  Worker v6 now reconciles checkpoint and deterministic existing-message
  identities before finalization. Publication tests cover both orders, message
  and session-entry identity uniqueness, and a failed outbox enqueue followed
  by materialization of one event/outbox intent.
- **R8 — lost responses were mislabeled and committed attempts could be swept.**
  The disposition sweep now scopes references to the session, parses
  `references.attempt_id`, skips all stage-referenced attempts, and changes only
  unreferenced succeeded attempts with no error to `failed` /
  `response_not_committed`. Usage and reservation fields remain unchanged.
  A test preserves two referenced attempts and disposes a third.
- **R9 — overflow was emitted as assistant text.** The graph now propagates
  `context_limit_exceeded`; the refusal test verifies no generation, message,
  session entry, or stage is produced.
- **R10 — stage capture could silently skip persistence.** A missing factory
  now fails with `configuration_error`; empty committed stage payloads fail
  closed. The production graph test verifies a real `DatabaseAttemptRecorder`
  attempt ID is stored in stage references.
- **Input/replay — digest omitted current-run assistant messages only for one
  provenance.** Key construction now excludes current-run assistant entries
  regardless of `message` or `transcript` provenance. A focused test verifies
  identity stability across those replay representations. Ordinary answer
  purpose/step/attempt are documented as fixed.
- **Dispatch reconciliation — mixed return types could invent committed IDs.**
  It now returns a frozen typed result, preserves original dispatch records,
  and reports only committed IDs present in the dispatch set. Production
  operation dispatch wiring remains deferred to Task 11.

### Verification

- RED run after test changes: 7 expected failures exposed missing typed
  dispatch/publication interfaces, unsafe disposition behavior, overflow
  behavior, missing factory handling, and malformed-stage handling. The first
  run also exposed a saver test-double type mismatch; the test was corrected
  before implementation verification.
- `tests/test_session_stage_replay.py`: **14 passed**.
- `tests/test_conversation_graph.py tests/test_session_context.py`: **13 passed**.
- `tests/test_provider_worker.py tests/test_tool_worker.py tests/test_run_transcript.py`:
  **53 passed**.
- `tests/test_session_admission.py tests/test_guarded_checkpointer.py`:
  **29 passed**.
- Focused Ruff check: **passed**.

### Remaining gaps

- Decision failure coverage injects failure at the graph's committed-decision
  validation boundary and verifies no generation or stage is created. This
  graph does not own the upstream decision transaction, so a crash inside that
  transaction itself is not exercised here.
- The event/outbox recovery test uses the production graph publication hook
  and event service, but not a multi-process worker restart.
- Operation dispatch reconciliation remains intentionally unwired until
  Task 11. Multi-process PostgreSQL crash recovery is not claimed.

### Fix commits

- `1236cc6` — `fix: harden v6 stage replay reconciliation`

The repository commit hook also reported its API Unit Tests lane as passed;
the hook did not print a test count.
