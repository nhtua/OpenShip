# Task 8E Q3C qualification report

## Status and scope

Tests/report only; no production source was changed. This report records the
writer-PID-specific PostgreSQL task/plan lock-wait lease cases and paired
long-lease controls. It does **not** claim Q3C, Q3, 8E, or 8F acceptance.

The authorized disposable PostgreSQL endpoint was supplied only through
`TEST_POSTGRES_URL` in the process environment; its credential is redacted
below. Tests created a fresh UUID-owned migrated schema for each execution.
No database was created or dropped, and the forbidden fixed-database module was
not run, collected, or cleaned.

## Race design and assertions

The former generic `pg_stat_activity` query-match test is replaced with
`test_lease_expiry_for_owned_writer_at_task_and_plan_lock_boundaries`. It
parameterizes separate `task_records` and `task_plans` blockers, expiry and
long-lease control, and three repeats: 12 executions across 12 fresh schemas.

The test first seeds a committed binding to a distinct artifact, then snapshots
every persisted column of that binding, its artifact, the task row, and the plan
row. A separate holder connection locks the selected target row. The lease is
set before the binding writer starts: one second for expiry cases, 60 seconds
for controls.

The test wraps the internal binding function only to identify its actual owned
SQLAlchemy session, set bounded 15-second statement/lock timeouts and an
application name, and capture `pg_backend_pid()` from that session. It does not
use the caller/evidence PID as the contender. A bounded poll by this PID requires
`wait_event_type = 'Lock'`; `pg_blocking_pids(writer_pid)` must contain the
holder's separately captured PID. The holder's explicit `FOR UPDATE` targets
the named table; PostgreSQL reported `transactionid` as the wait event in these
runs. In expiry cases, PostgreSQL `clock_timestamp()` and the persisted lease
were sampled until database time was later than the lease while the writer PID
still named the lock wait and blocker. Only then was the holder released.

Each expiry execution required exactly `lease_lost`, no new binding, no commit
event on the marked owned-writer connection, and full-column equality of the
seeded binding/artifact/task/plan snapshots from a fresh session. Each control
passed the same lock boundary, created one new binding, and recorded exactly
one owned-writer commit. All workers use pre-registered completion events,
bounded waits/joins, and a tracker keyed by the owned PID. Schema cleanup is
authorized only after worker completion and an empty tracker; otherwise the
fixture cleanup flag quarantines the schema.

## Per-execution results

The new-case command was:

```sh
TEST_POSTGRES_URL='postgresql://<redacted>@127.0.0.1:55432/openship_test' \
  uv run pytest -q -s --ignore=tests/integration/test_tool_admission_postgres.py \
  tests/integration/test_task_input_authority_postgres.py::test_lease_expiry_for_owned_writer_at_task_and_plan_lock_boundaries
```

Result: **12 passed** (one existing SQLAlchemy deprecation warning). The lock
wait for all 12 named writer PIDs was `transactionid`, and each listed blocker
PID was the target-row holder PID.

| Boundary | Case | Writer PID | Blocker PID | DB clock at expiry (UTC) | Lease expiry (UTC) |
| --- | --- | ---: | ---: | --- | --- |
| task_records | expiry 1 | 6967 | 6966 | 2026-11-16 21:51:16.978672 | 2026-11-16 21:51:16.931414 |
| task_records | expiry 2 | 6973 | 6972 | 2026-11-16 21:51:19.008340 | 2026-11-16 21:51:18.968386 |
| task_records | expiry 3 | 6979 | 6978 | 2026-11-16 21:51:22.068431 | 2026-11-16 21:51:22.025076 |
| task_plans | expiry 1 | 6985 | 6984 | 2026-11-16 21:51:24.549450 | 2026-11-16 21:51:24.510607 |
| task_plans | expiry 2 | 6991 | 6990 | 2026-11-16 21:51:27.045506 | 2026-11-16 21:51:27.001655 |
| task_plans | expiry 3 | 6998 | 6997 | 2026-11-16 21:51:29.495348 | 2026-11-16 21:51:29.459043 |
| task_records | long lease 1 | 7004 | 7003 | Not expired | 60-second lease |
| task_records | long lease 2 | 7010 | 7009 | Not expired | 60-second lease |
| task_records | long lease 3 | 7016 | 7015 | Not expired | 60-second lease |
| task_plans | long lease 1 | 7022 | 7021 | Not expired | 60-second lease |
| task_plans | long lease 2 | 7028 | 7027 | Not expired | 60-second lease |
| task_plans | long lease 3 | 7034 | 7033 | Not expired | 60-second lease |

## Regression and quality verification

All commands ran from `apps/api`; every pytest command explicitly ignores the
fixed-database module.

- New Q3C expiry/control cases: **12 passed**.
- Full authority module:
  `TEST_POSTGRES_URL=postgresql://<redacted>@127.0.0.1:55432/openship_test uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/integration/test_task_input_authority_postgres.py`
  — **39 passed** (one existing SQLAlchemy deprecation warning). This includes
  existing authority, Q3A/Q3B and teardown regressions.
- Focused binding/workspace regressions:
  `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_task_input_bindings.py tests/test_workspace_task_input_flow.py`
  — **85 passed, 1 skipped**.
- `uv run ruff check tests/integration/test_task_input_authority_postgres.py`,
  `uv run ruff format --check tests/integration/test_task_input_authority_postgres.py`,
  and `git diff --check` — passed.
- Safe credential-free full lane, run once on the final tree:
  `PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' uv run python scripts/run_selected_tests.py --full-lane`
  — **2,571 passed, 2 skipped**; all 8 shards exited 0.

### Commit-hook evidence

The file-based command for the new commit is:

```sh
PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' \
  git commit --file '/tmp/openship-task-8e-q3c-commit-message.txt'
```

Immediately before that command, `rayloc scan
'/tmp/openship-task-8e-q3c-commit-message.txt'` reported **0 findings**.
The generated Git pre-commit hook ran the configured hooks on the staged paths.
Results: Ruff Lint and Run Tests skipped (no matching files); API Ruff Lint
passed; API Unit Tests passed; Vue Typecheck and Frontend Unit Tests skipped
(no matching files); Rayloc staged secret scan passed. The forbidden database
module is excluded from pytest and all hook invocations by `PYTEST_ADDOPTS`.

## Limits and remaining gates

This evidence qualifies only the tested task-record and plan-record lock-wait
windows on the local disposable PostgreSQL endpoint. It does not establish
universal deadlock freedom, contention on other resources, arbitrary
post-commit lease validity, deployed SQLite behavior, the PostgreSQL public
binding saturation boundary, or the 8D3/8F gateway chain. V6 remains disabled.
No Task 12 clock/allowance/grant work was done.
