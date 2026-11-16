# Task 8E Q3C qualification report

## Current status and history

This is Q3C scoped fix round 1 based on `cae6c11`. Terra did not accept the
earlier Q3C submission; this round addresses its claim/lease-provenance,
control-clock-evidence, and explicit tracker-empty cleanup findings. It remains
pending independent review and does **not** claim Q3C, Q3, 8E, or 8F acceptance.
Tests/report only; no production source was changed.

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

### Claim and lease provenance

The test no longer uses `Lane.claim` for the binder and does not write
`run_jobs.lease_until`. It leaves Lane's original tool-run scaffold unused for
Q3C, creates a separate queued v6 chat run attached to an active but unowned
conversation session, persists its `RunJob`, command generation, and transport
epoch, and calls `enqueue_run`. It then obtains the binder's claim only from
maintained `claim_run`, using `lease_seconds=5` for expiry and
`lease_seconds=60` for controls. The exact returned `decision.claim` is
installed as the Lane claim used by both the seeded evidence binder and race
binder. Before proceeding, the test checks persisted run/job fence and owner,
lease, and session owner run/fence against that returned claim. Therefore claim
token, fence, worker owner, lease, and session ownership originate in the
maintained queue/claim lifecycle.

The five-second production lease leaves time to seed the pre-existing binding
before starting the contention worker; the blocker is then released only after
database clock proves expiry for expiry cases. No fixture-side lease adjustment
is needed. The test first seeds a committed binding to a distinct artifact,
then snapshots every persisted column of that binding, its artifact, the task
row, and the plan row. A separate holder connection locks the selected target
row.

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
bounded waits/joins, and a tracker keyed by the owned PID. In teardown, cleanup
authorization now explicitly checks both the worker-exit acknowledgment and
`not active_backends` under the tracker lock. Only their conjunction authorizes
schema cleanup; otherwise the fixture cleanup flag quarantines the schema.
The authority module's `test_unterminated_worker_keeps_schema_cleanup_quarantined`
continues to cover the unacknowledged/live-worker quarantine path.

## Per-execution results

The new-case command was:

```sh
TEST_POSTGRES_URL='postgresql://<redacted>@127.0.0.1:55432/openship_test' \
  uv run pytest -q -s --ignore=tests/integration/test_tool_admission_postgres.py \
  tests/integration/test_task_input_authority_postgres.py::test_lease_expiry_for_owned_writer_at_task_and_plan_lock_boundaries
```

Result: **12 passed** (one existing SQLAlchemy deprecation warning), with 12
fresh UUID-owned migrated schemas. Each named writer PID was observed in a
PostgreSQL lock wait (`transactionid`) and its `pg_blocking_pids` contained the
listed holder PID for the named target table.

| Boundary | Case | Writer PID | Blocker PID | DB clock sampled while waiting (UTC) | Persisted `lease_until` (UTC) |
| --- | --- | ---: | ---: | --- | --- |
| task_records | expiry 1 | 7262 | 7259 | 2026-11-16 22:05:23.025604 | 2026-11-16 22:05:23.020506 |
| task_records | expiry 2 | 7268 | 7265 | 2026-11-16 22:05:29.370912 | 2026-11-16 22:05:29.366562 |
| task_records | expiry 3 | 7275 | 7272 | 2026-11-16 22:05:35.792300 | 2026-11-16 22:05:35.780542 |
| task_plans | expiry 1 | 7281 | 7278 | 2026-11-16 22:05:42.216606 | 2026-11-16 22:05:42.202490 |
| task_plans | expiry 2 | 7287 | 7284 | 2026-11-16 22:05:48.655695 | 2026-11-16 22:05:48.649256 |
| task_plans | expiry 3 | 7294 | 7291 | 2026-11-16 22:05:55.069219 | 2026-11-16 22:05:55.060025 |
| task_records | long lease 1 | 7300 | 7297 | 2026-11-16 22:05:56.573576 | 2026-11-16 22:06:56.470618 |
| task_records | long lease 2 | 7306 | 7303 | 2026-11-16 22:05:58.085682 | 2026-11-16 22:06:57.989398 |
| task_records | long lease 3 | 7312 | 7309 | 2026-11-16 22:05:59.601872 | 2026-11-16 22:06:59.503965 |
| task_plans | long lease 1 | 7318 | 7315 | 2026-11-16 22:06:01.105633 | 2026-11-16 22:07:01.001402 |
| task_plans | long lease 2 | 7324 | 7321 | 2026-11-16 22:06:02.585947 | 2026-11-16 22:07:02.486691 |
| task_plans | long lease 3 | 7330 | 7327 | 2026-11-16 22:06:04.101383 | 2026-11-16 22:07:04.003026 |

## Regression and quality verification

All commands ran from `apps/api`; every pytest command explicitly ignores the
fixed-database module.

- New Q3C expiry/control cases: **12 passed**.
- Full authority module:
  `TEST_POSTGRES_URL=postgresql://<redacted>@127.0.0.1:55432/openship_test uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/integration/test_task_input_authority_postgres.py`
  — **39 passed** (one existing SQLAlchemy deprecation warning). This includes
  existing authority, Q3A/Q3B and teardown regressions.
- Specifically, the maintained Q3A competing-claim and Q3B takeover cases
  remained green as part of the 39-pass authority module.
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

The file-based command for this fix-round commit is:

```sh
PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' \
  git commit --file '/tmp/openship-task-8e-q3c-fixround1-commit-message.txt'
```

Immediately before that command, `rayloc scan
'/tmp/openship-task-8e-q3c-fixround1-commit-message.txt'` reported **0 findings**.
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
