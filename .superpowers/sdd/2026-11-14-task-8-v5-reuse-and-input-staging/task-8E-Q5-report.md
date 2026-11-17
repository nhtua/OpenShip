# 8E-Q5 — deployed SQLite committed-evidence classification

**Status: partially verified; acceptance blocked.** This unit does not claim
8E overall, 8F, or parent Task 8 acceptance.

## Scope and evidence

Added `apps/api/tests/test_task_input_deployed_engine.py` (new dedicated test
module). Its `deployed_sqlite_engine` helper mirrors
`apps/api/src/openship/database/session.py:6-13`: `create_engine(url)`, the
SQLite `connect` listener setting `PRAGMA foreign_keys=ON`, and
`sessionmaker(autocommit=False, autoflush=False, bind=engine)`.

The deployed default is not claimed to be SQLite. `Settings.database_url`
defaults to PostgreSQL (`apps/api/src/openship/config.py:131`); the test
classifies the engine shape only when explicitly constructed with SQLite URLs.
No live deployed SQLite instance was observed. Engine shape and guard verdict
are verified locally; production deployment configuration and live behavior
remain environment-dependent.

The tests verify that:

- Default file SQLite uses `QueuePool`; `_independent_session` passes and reads
  committed data on an independent evidence session.
- Shared-cache memory SQLite with `PRAGMA read_uncommitted=1` is refused with
  code `task_input_committed_read_unavailable`. Its uncommitted row cannot be
  read through an independent connection; rollback leaves no row.
- A shared-cache `NullPool` variant is refused and persists no state; an
  exhausted deployed-shape `QueuePool` is refused on acquisition timeout and
  persists no pending row.
- Refusal details are checked against strings extracted from the source guard.
  The maintained public copy is produced through `ProviderError` and compared
  to `SAFE_MESSAGES`; the refusal code is not retryable.

There is an incompatibility between the brief's unqualified requirement that a
`NullPool` variant be refused and the accepted suite's existing behavior:
`tests/test_task_input_committed_read_pool.py::test_file_sqlite_real_connections_provide_committed_only_view[NullPool]`
requires a safe file-backed `NullPool` to pass. Since that setup and the
deployed-shape file `NullPool` have equivalent relevant properties, changing
the guard to reject all `NullPool` would break that accepted regression. The
guard in `apps/api/src/openship/runs/tasks/inputs.py:85-103` is therefore
unchanged; the new NullPool refusal uses the unsafe shared-cache setup, which
the existing guard precisely rejects at `:143-152`. No retryable codes were
added.

## RED/GREEN and verification

RED: the first dedicated-module run collected four tests and produced **3
failures, 1 pass**. It showed that shared-cache memory was refused before
reaching the `read_uncommitted` check, bare `NullPool` was accepted, and the
exhausted pool had the timeout refusal. An attempted blanket NullPool rejection
made two existing accepted regression cases fail in the full lane; that
production change was reverted. This is why safe file `NullPool` remains
accepted.

Final targeted run:

```text
uv run pytest --ignore=tests/integration/test_tool_admission_postgres.py tests/test_task_input_deployed_engine.py tests/test_task_input_committed_read_pool.py
12 collected; 10 passed, 2 skipped
```

Required baseline and focused checks (all pytest commands explicitly ignore
`tests/integration/test_tool_admission_postgres.py`; that module was not
collected, run, or cleaned):

- Gateway chain with the authorized endpoint:
  **16 passed, 0 skipped**.
- `tests/integration/test_task_input_authority_postgres.py` with the authorized
  endpoint and UUID-owned schemas: **40 passed, 0 failed**.
- The 13-module focused run with endpoint: **344 passed, 0 skipped**. Modules:
  `test_workspace_task_input_flow.py`, `test_task_state.py`,
  `test_task_input_bindings.py`, `test_task_current_lifecycle.py`,
  `test_task8_gateway_input_chain.py`, `test_task_input_dispatch_staging.py`,
  `sandboxes/test_tool.py`, `sandboxes/test_python_tool.py`,
  `execution/test_gateway.py`, `test_task_v6_contracts.py`,
  `test_task_graph.py`, `test_task_run_bindings.py`, and
  `integration/test_task_input_authority_postgres.py`.
- Ruff check, Ruff format check, and `git diff --check` passed on the touched
  implementation/test files.

Exactly one credential-free full-lane invocation was made. Its verbatim summary
was:

```text
lane total: 2 failed, 2 skipped, 2625 passed, in 195.4s across 8 shards
```

The two failures were the accepted safe-file NullPool committed-view test and
the in-memory NullPool refusal test's expected-message assertion. Both occurred
while the temporary blanket NullPool rejection was in place; that production
change has since been reverted, and the targeted pool regressions pass. The
full lane was not rerun because the brief allows exactly one such invocation.
Accordingly, a clean full-lane result is **not verified** and is a remaining
acceptance blocker.

## Remaining blockers

1. The brief's unqualified NullPool refusal conflicts with the accepted
   regression that requires safe file-backed NullPool to pass. Resolution
   requires an explicit compatibility decision; this change preserves the
   accepted behavior and refuses the unsafe shared-cache NullPool variant.
2. The sole required full-lane run failed under the temporary blanket
   NullPool rejection and cannot be repeated under the exactly-one-run rule.
   Therefore its required clean result is unavailable.

No live deployed SQLite instance was observed; no deployment claim is made.
`apps/api/src/openship/runs/tasks/v6_clock.py` and the accepted plan/report
files were not changed or staged.

Expected `git diff --name-only HEAD^..HEAD` after the scoped commit:

```text
.superpowers/sdd/2026-11-14-task-8-v5-reuse-and-input-staging/task-8E-Q5-report.md
apps/api/tests/test_task_input_deployed_engine.py
```
