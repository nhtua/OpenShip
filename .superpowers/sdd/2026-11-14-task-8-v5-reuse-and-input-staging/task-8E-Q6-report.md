# Task 8E-Q6 public-binding saturation report

## Result

8E-Q6 qualifies the maintained public workspace-read binding paths under real
`QueuePool` capacity exhaustion. No production change was needed. The existing
precise acquisition conversion remains at
`apps/api/src/openship/runs/tasks/inputs.py:98-105`, inside
`_independent_session`: `SQLAlchemyTimeoutError` becomes
`task_input_committed_read_unavailable` with its maintained detail. The
step-level public path reaches that helper at `inputs.py:921-929`; the public
single-operation path reaches it at `inputs.py:726-728`.

## Evidence

The new `tests/test_task_input_public_binding_saturation.py` exercises
`bind_workspace_reads_for_step` against SQLAlchemy's actual `QueuePool`. With
`pool_size=1`, `max_overflow=0`, and the caller's connection held, independent
acquisition times out. The public refusal is compared as an exact detail
dictionary to the detail produced directly by `_independent_session`, avoiding
a duplicated/hand-maintained copy assertion.

The contrast uses the same fixture at `pool_size=2`, `max_overflow=0`: the
caller holds one of two connections, pool checkouts increase during the public
call, and selection reaches the ordinary
`task_input_workspace_read_required` classification rather than the unavailable
refusal. This proves the selector genuinely acquires from the pool.

For both cases, assertions verify no binding or step attempt is persisted; the
existing producer operation and artifact fields remain unchanged, including
after reload through a fresh session. The existing public single-operation
saturation test in `test_task_input_committed_read_pool.py` now also compares
the public refusal detail to the source-produced helper detail and verifies
there is no attempt.

The pool arithmetic is deliberate: SQLAlchemy selected `QueuePool`; at size 1,
the caller consumes the only pooled connection, overflow is disabled, and the
0.1-second `pool_timeout` causes the acquisition timeout. At size 2, one
connection remains available. This is an authority boundary, not an in-place
retry opportunity: the caller cannot establish committed evidence while the
independent read is unavailable. A later operation may proceed after capacity
returns, but this call must not infer authority.

No `RETRYABLE_ERROR_CODES` entry, provider code, or accepted
`_independent_session` classification changed.

## Verification

Every pytest invocation included
`--ignore=tests/integration/test_tool_admission_postgres.py`; that fixed-database
module was never run, collected, or cleaned. PostgreSQL verification used only
the authorized process-environment endpoint and fresh UUID-owned schemas; no
database was created or dropped. No credentials are recorded here.

- New module alone: **2 passed, 0 skipped**.
- New module plus committed-read-pool module: **8 passed, 2 skipped**.
- Required binding and workspace-flow modules: included in a focused
  **381 passed, 0 skipped** run with the endpoint.
- Gateway input chain with endpoint: **16 passed, 0 skipped**.
- PostgreSQL input authority module with endpoint: **40 passed, 0 failed**.
- Ruff check: passed on both touched Python files.
- Ruff format: both touched Python files formatted; `ruff format --check`
  passed.
- `git diff --check`: passed.
- Credential-free full lane, run once after formatting on the final Python
  tree:

  ```text
  lane total: 2 skipped, 2633 passed, in 194.0s across 8 shards
  ```

  Full output: shards 1–8 reported respectively 330, 330, 330, 329, 328, 329,
  328, and 329 passed; shards 5 and 7 each had one skip. All eight shard
  processes exited 0.

The accepted 13-module focused set was the conversation graph, task graph,
current lifecycle, task state, task contracts, task-run bindings, provider
worker, gateway input chain, PostgreSQL task-input authority, execution gateway,
task-input bindings, sandbox tool, and workspace task-input flow modules.

## Commit paths

`git diff --name-only HEAD^..HEAD`:

```text
.superpowers/sdd/2026-11-14-task-8-v5-reuse-and-input-staging/task-8E-Q6-report.md
apps/api/tests/test_task_input_committed_read_pool.py
apps/api/tests/test_task_input_public_binding_saturation.py
```

## Remaining scope

This report closes only the 8E-Q6 saturated-public-binding qualification. It
does not claim 8E overall, 8F, or parent Task 8 acceptance. No production code
was changed.
