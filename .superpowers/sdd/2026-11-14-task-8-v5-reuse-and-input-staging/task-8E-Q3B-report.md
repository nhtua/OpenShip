# Task 8E Q3B — maintained takeover during artifact read

## Status and scope

This report records a tests-only qualification attempt for one maintained
ownership takeover while a stale task-input binder is inside an actual artifact
read. It does not claim Q3B, Q3, overall 8E, or 8F acceptance. No production
source was changed. The existing Q3A case and authority regressions remain in
the tested module.

## Case and lifecycle

`test_maintained_takeover_during_artifact_read_fences_stale_binder` runs three
times. Each parameter execution uses the existing `authority_pg` fixture, which
creates a new UUID-named schema, migrates it, and drops only that owned schema.
The authorized disposable PostgreSQL URL was passed only through the process
environment; credentials are omitted here. No database was created or dropped.

The test creates a committed artifact and a durable task-input binding as
pre-existing evidence, then starts a real binder thread with its own PostgreSQL
session. It wraps `LocalArtifactStore.open_verified`'s returned stream only to
gate the first `read`: the wrapper first calls the real stream's `read`, then
signals the test and waits. Thus the binder has read actual artifact bytes and
is still inside `_verify_artifact_bytes` while takeover occurs. The bounded
read gate, event waits, statement timeout, thread join, explicit worker-finished
event, active-backend tracking, and fixture cleanup quarantine provide bounded
synchronization and failure cleanup.

The fixture sets transport `active` and `execution_open` as ordinary test
configuration so a successor is eligible. The only fixture-side ownership setup
is aging the current run-job lease with PostgreSQL `clock_timestamp() - interval
'1 second'`; this makes normal expired-lease reconciliation reachable. The
actual transition is maintained production code:

1. `reconcile_expired` reclaims the expired undispatched run and advances its
   dispatch generation.
2. `claim_run` claims that current generation as `q3b-successor`.
3. `claim_run` invokes `acquire_session_owner`, persisting the successor
   session owner and fence.

No session closure, raw owner/fence write, or standalone fence increment is used
for takeover.

## Refusal boundary and persisted-state assertions

The stale binder is resumed only after the successor claim has committed. It
must refuse with exactly `task_input_authority_changed`.

This is an ownership/fence change, not merely an expired lease. The accepted
`test_claim_ownership_change_during_artifact_io_is_not_reported_as_expiry`
behavior distinguishes those cases. `lock_session_claim` delegates to
`_claim_rows`: the old claim no longer matches the run's current fence / job
owner, so the stale claim is an authority change. A lease that is only expired
while ownership remains current maps to `lease_lost`; that is not the state
produced by this takeover.

The test verifies in a fresh session:

- no new `TaskInputBinding` for the stale target;
- every persisted column of the pre-existing binding, `TaskRecord`,
  `TaskPlanRecord`, `TaskRunBinding`, and `TaskStepAttempt` rows is unchanged;
- every persisted column of the pre-existing artifact row is unchanged;
- the successor has the run fence, job fence/owner/lease, and durable session
  `owner_run_id`/`owner_fence`; the job lease matches the returned claim after
  UTC normalization;
- the binder's captured backend PID/application name is no longer active after
  the worker exits.

## Repeats and verification

Commands ran from `apps/api`. Every pytest invocation explicitly ignored
`tests/integration/test_tool_admission_postgres.py`. The endpoint credential is
redacted in this report.

- New case:
  `TEST_POSTGRES_URL=postgresql://<redacted>@127.0.0.1:55432/openship_test uv run pytest -q -s --ignore=tests/integration/test_tool_admission_postgres.py tests/integration/test_task_input_authority_postgres.py::test_maintained_takeover_during_artifact_read_fences_stale_binder`
  — **3 passed**, one existing SQLAlchemy `declarative_base()` deprecation
  warning. All three were separate UUID-owned schemas. Captured backend PIDs,
  read-gate-to-successor timings, and fence changes:

  | Repeat | Binder backend PID | Read gate to successor claim | Fence |
  | --- | ---: | ---: | --- |
  | 1 | 5897 | 25.767 ms | 1 → 2 |
  | 2 | 5902 | 24.032 ms | 1 → 2 |
  | 3 | 5907 | 26.268 ms | 1 → 2 |

- Full authority module, including the accepted Q3A competing-claim and
  teardown regressions:
  `TEST_POSTGRES_URL=postgresql://<redacted>@127.0.0.1:55432/openship_test uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/integration/test_task_input_authority_postgres.py`
  — **28 passed**.
- Focused binding/workspace regressions:
  `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_task_input_bindings.py tests/test_workspace_task_input_flow.py`
  — **85 passed, 1 skipped**.
- `uv run ruff check tests/integration/test_task_input_authority_postgres.py`,
  `uv run ruff format --check tests/integration/test_task_input_authority_postgres.py`,
  and `git diff --check` — passed.
- Safe full lane:
  `PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' uv run python scripts/run_selected_tests.py --full-lane`
  — **2,571 passed, 2 skipped**, all eight shards exited 0.

An initial test attempt correctly exposed fixture configuration that left the
transport inactive, so `claim_run` deferred with `transport_inactive`. The
fixture was corrected to enable execution before the race; no production source
or assertion taxonomy was changed. The final three repeats passed.

## Remaining limits

This qualifies only the tested maintained takeover during one real artifact
read. It does not prove universal deadlock freedom, arbitrary post-commit lease
validity, Q3C lock waits, broader contention, deployed SQLite behavior, or the
gateway chain. Independent review/adjudication and other carried 8E/8F gates
remain open. V6 remains disabled. The forbidden fixed-database integration
module was never run, collected, or cleaned.
