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

## Exact RED/GREEN and checks

- RED: from `apps/api`,
  `uv run pytest -q tests/test_python_failed_publication.py` — collection
  failed as expected because `src.openship.execution.python_publication` did
  not yet exist (`ModuleNotFoundError`).
- GREEN focused and relevant regression lane: from `apps/api`,
  `uv run pytest -q tests/test_python_failed_publication.py tests/test_python_execution_reports.py tests/test_sandbox_diagnostics.py tests/sandboxes/test_client.py tests/sandboxes/test_tool.py tests/sandboxes/test_python_tool.py`
  — **186 passed**, one pre-existing SQLAlchemy deprecation warning.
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
- Tasks 7, 9, and 10 remain partial/open. No full-suite qualification is
  claimed; the previously recorded full suite had 2399 passed, 143 skipped,
  3 failed, and 60 errors with causes unqualified.
