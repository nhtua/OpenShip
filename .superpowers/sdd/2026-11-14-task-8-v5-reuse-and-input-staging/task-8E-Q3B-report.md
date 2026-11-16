# Task 8E Q3B — maintained takeover during artifact read

## Status and scope

Terra did not accept the prior Q3B submission. This fix round addresses the
post-worker successor-state comparison, populates the pre-existing run-binding
and step-attempt rows before snapshotting, and adds current-round commit-hook
evidence below. This remains a tests-only qualification attempt and does not
claim Q3B, Q3, overall 8E, or 8F acceptance. No production source was changed.
Q3B acceptance remains pending independent re-review.

## Case and lifecycle

`test_maintained_takeover_during_artifact_read_fences_stale_binder` runs three
times. Each parameter execution uses the existing `authority_pg` fixture, which
creates a new UUID-named schema, migrates it, and drops only that owned schema.
The authorized disposable PostgreSQL URL was passed only through the process
environment; credentials are omitted here. No database was created or dropped.

The test creates a committed artifact and a durable task-input binding as
pre-existing evidence. It also creates a committed `TaskRunBinding` through
`bind_task_run` for a distinct completed run. For `TaskStepAttempt`, it invokes
the real `ToolGateway.execute_tool` workspace publication path, then records
the resulting successful operation using the same FK-backed ORM path used by
existing workspace-flow tests in this module. These rows are committed before
the race and are asserted nonempty. It then starts a real binder thread with
its own PostgreSQL session. It wraps the returned stream from
`LocalArtifactStore.open_verified` only to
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

The test verifies in a fresh session after the stale worker's explicit
completion event and join:

- no new `TaskInputBinding` for the stale target;
- every persisted column of the pre-existing binding, `TaskRecord`,
  `TaskPlanRecord`, `TaskRunBinding`, and `TaskStepAttempt` rows is unchanged;
- the `TaskRunBinding` and `TaskStepAttempt` snapshot row sets each contain one
  committed row before takeover and remain byte-for-byte identical afterward;
- every persisted column of the pre-existing artifact row is unchanged;
- the successor has the run fence, job fence/owner/lease, and durable session
  `owner_run_id`/`owner_fence`; the job lease matches the returned claim after
  UTC normalization. The full persisted columns of run, job, and session are
  snapshotted immediately before releasing the read gate; after worker exit,
  all columns are reloaded in a fresh session and compared to that snapshot.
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
  | 1 | 6055 | 23.272 ms | 1 → 2 |
  | 2 | 6060 | 21.953 ms | 1 → 2 |
  | 3 | 6065 | 22.941 ms | 1 → 2 |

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
  — **2,571 passed, 2 skipped**, all eight shards exited 0 (206.0 seconds).

An initial test attempt correctly exposed fixture configuration that left the
transport inactive, so `claim_run` deferred with `transport_inactive`. The
fixture was corrected to enable execution before the race; no production source
or assertion taxonomy was changed. A separate setup attempt to use
`record_attempt_result` without the required admitted v6 task context was
discarded; the committed attempt instead uses the actual successfully published
operation and existing FK-backed row path in this module.

### Fix-round commit hook evidence

Fix-round implementation commit `61fb297`:

`PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' git commit --file '/tmp/openship-task-8e-q3b-fixround1-commit-message.txt'`

The fresh Rayloc scan of that exact message file immediately before the commit
reported **0 findings**. Hook output: Ruff Lint skipped (no matching files);
Run Tests skipped (no matching files); API Ruff Lint passed; API Unit Tests
passed; Vue Typecheck skipped (no matching files); Frontend Unit Tests skipped
(no matching files); staged Rayloc secret scan passed. The forbidden
fixed-database module was explicitly ignored via `PYTEST_ADDOPTS`.

Commit-hook evidence in the earlier Q3B submission is historical and is not
used as evidence for this fix round.

## Remaining limits

This qualifies only the tested maintained takeover during one real artifact
read. It does not prove universal deadlock freedom, arbitrary post-commit lease
validity, Q3C lock waits, broader contention, deployed SQLite behavior, or the
gateway chain. Independent review/adjudication and other carried 8E/8F gates
remain open. V6 remains disabled. The forbidden fixed-database integration
module was never run, collected, or cleaned.
