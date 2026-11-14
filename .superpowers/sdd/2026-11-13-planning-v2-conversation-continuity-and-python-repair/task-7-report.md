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
