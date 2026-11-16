# Task 8E Q3 qualification report

## Status

**Q3 remains incomplete; no Q3 acceptance is claimed.** This pass made no test
or production-source changes and did not commit. The existing authority module
passes, but inspection shows its current takeover and lock-wait cases do not
establish the additional Q3 acceptance criteria. No production behavior failure
was observed in the tests that ran, so no production defect or root cause is
asserted.

## Verification performed

From `apps/api`, with the authorized disposable PostgreSQL URL supplied only in
the process environment:

```text
TEST_POSTGRES_URL=<authorized disposable endpoint> uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/integration/test_task_input_authority_postgres.py
```

Result: **16 passed**, one existing SQLAlchemy declarative-base deprecation
warning, in 28.76 seconds. The module's existing tests each use fresh
UUID-owned schemas and the run did not create or drop a database. The forbidden
module was explicitly ignored and was not collected.

This was one module invocation, not three Q3 repetitions of the required
competing-owner, takeover-during-read, or exact-contender lease-wait cases.

## Unqualified evidence found during inspection

- `test_claim_ownership_change_during_artifact_io_is_not_reported_as_expiry`
  writes `run_jobs.owner_id` directly during the read callback. It does not
  drive expiry/reconciliation, command requeue/claim, or persisted session-owner
  replacement through the maintained lifecycle, and therefore is not evidence
  of takeover fencing.
- `test_lease_expiry_while_waiting_for_task_lock_refuses_without_binding`
  observes any database activity whose query text matches `task_records`, not
  the actual independent owned-writer PID; it does not identify that PID's
  blocker, does not provide database-clock evidence that its lease expires
  while blocked, and only covers the task-row boundary. The one-second lease
  and sleep are not a database-time observation. There is no same-boundary
  successful long-lease control.
- The module does not provide the required repeated, separately schema-isolated
  Q3 owner race, maintained takeover-during-real-read, and task/plan contender
  lock-wait evidence.

## Remaining work / boundary

Q3 needs focused tests using actual current queue claims and session-owner
acquisition/replacement, a genuine in-flight input read fenced by that
replacement, and owned-writer-PID/blocker plus database-clock lease evidence at
both task and plan boundaries, with bounded synchronization, cleanup/join, and
three fresh-schema repetitions. The existing module's passing result cannot
substitute for these acceptance tests.

No actual production behavior failure was demonstrated. In accordance with the
tests-only scope, no production source was changed. Coordinator adjudication is
needed before any production edit if a future qualifying test exposes a
production defect. Q3, overall 8E, and 8F/gateway acceptance remain open.
