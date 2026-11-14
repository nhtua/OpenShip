# Task 12 report — safe allowance foundation

## Delivered

- Added migration `planning043` after `planning042`. It introduces task-scoped allowance and unique-key work-reservation ledgers without changing either prior revision.
- Added `runs/tasks/allowances.py` with the pinned baseline allowances (32 steps, 64 tool calls, 128 model turns, 256 generation attempts, 48,000 output tokens, 24 hours active time), hard output-request ceiling of 4,000, distinct episode/task/hard admission results, fenced task-wide reservation, and replay detection.
- Added `runs/tasks/v6_clock.py` for task-scoped active interval open/close accounting. A closed interval's active elapsed time is retained; an idle wait does not advance it.
- Added pure allowance/clock tests and a disposable PostgreSQL migration, cross-run, idempotent replay, and concurrent-reservation test.

## Evidence

- RED: `uv run pytest -q tests/test_task_allowances_v6.py tests/test_task_active_time_v6.py` initially failed collection because the requested allowance API did not exist.
- Focused verification with the disposable PostgreSQL URL:
  `TEST_POSTGRES_URL=… uv run pytest -q tests/test_task_allowances_v6.py tests/test_task_active_time_v6.py tests/integration/test_task_allowances_postgres.py`
  — **7 passed**, including migration from the current head, concurrent initialization of the task allowance row, competing reservations against the shared balance, replay, and successor-run checks.
- Ruff on all changed Python implementation and test files — **passed**.
- The normal API pre-commit lane passed after updating the existing migration-head assertion: **2,349 passed, 1 skipped**, across eight shards. This is the configured non-postgres/provider-live/full-stack/JetStream unit lane, not a full-stack test.
- A separate `uv run pytest -q tests/` attempt with the disposable PostgreSQL URL did not finish within the 20-minute command timeout. It showed failures/errors before reaching 99% and produced no complete summary. The complete all-lanes suite is therefore **not verified**.
- No provider, live, paid, or external service call was made.

## Limits and remaining gates

This is a foundation only, **not end-to-end admission enforcement**. The function is not wired into provider dispatch, `runs/budget.py`, tool execution/admission, or typed report/source handling. Tasks 8–10 remain open; production operation/report/source integration is absent. V6 remains disabled.

Logical plan-step uniqueness across revisions, cumulative model-turn/physical-generation settlement, per-episode ceilings, actual-usage settlement/projection, and grant-driven allowance revisions are not integrated. Reservation keys are unique per task and must be supplied by a future caller; this change cannot ensure they encode a stable stage/operation identity. Active interval helpers are not wired to run start/wait/recovery hooks, and crash-recovery charging was not exercised. Full parameterized limit-1/limit/limit+1 coverage, SQLite persistence/migration coverage, and the complete API suite remain open.

## Commits

- `8930c5e339060f932c7b44e1928059cfb43f23bc` — `feat: enforce cumulative v6 task allowances`
- `dac1127abc85b9ec305f3fb41fc84ad515f1d022` — `fix: serialize initial v6 allowance creation`
- Report: recorded in the following documentation commit.
