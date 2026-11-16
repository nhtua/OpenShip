# Task 8D3 report

## Status: defects 1–4 verified; remaining Task 8D3 scope partial / not accepted

This follow-up adds the missing plan-mutation-during-I/O regression. Defects
1, 2, and 4 are already addressed by the checked-in implementation and
regressions described below. It does not complete Task 8D3's full acceptance
scope. In particular, it does not claim the requested gateway → maintained
Python handler → preparation chain test or entry-point consolidation. Do not
treat existing component coverage as proof of either.

## Changes

- `bind_workspace_reads_for_step` now refuses when more than one successful
  task-attempt-linked workspace-read operation resolves to the same selected
  artifact ID (`task_input_workspace_read_ambiguous`). Missing origin retains
  `task_input_workspace_read_required`; selected order and exact IDs are
  unchanged.
- The real workspace publication flow regression creates two successful
  gateway-published reads for one artifact, asserts the precise ambiguity
  refusal, and verifies no new binding was written.
- Shared-connection committed-evidence refusal is covered by
  `test_shared_connection_engine_refuses_before_owned_binding_session` and
  `test_shared_connection_pool_refuses_uncommitted_valid_workspace_read`.
- `input_ids` alias-to-artifact selection, invalid-value refusal, and the
  `python_execute`/`sandbox_analysis` argument shapes are covered by the
  selector and gateway flow tests.
- The new `test_plan_change_during_artifact_io_refuses_without_binding`
  changes the persisted validated plan during artifact I/O and asserts the
  precise authority-change refusal with no binding created.

## Exact RED / GREEN commands and results

Commands ran from `apps/api`.

- **RED — plan change during artifact I/O was not detected by a refreshable
  ORM identity snapshot:** temporarily modeled the pre-I/O snapshot as the
  refreshable ORM row, then ran
  `uv run pytest -q tests/test_workspace_task_input_flow.py::test_plan_change_during_artifact_io_refuses_without_binding -x`
  — **failed as expected**, because the expected `HTTPException` was not
  raised.
- **GREEN — immutable scalar plan identity snapshot:** restored
  `(revision, digest)` scalar capture and ran the same command — **1 passed**,
  1 existing SQLAlchemy deprecation warning.
- **GREEN — focused binding, dispatch/staging, gateway, and sandbox suites:**
  `uv run pytest -q tests/test_workspace_task_input_flow.py tests/test_task_input_dispatch_staging.py tests/test_task_input_bindings.py tests/execution/test_gateway.py tests/sandboxes/test_tool.py tests/sandboxes/test_python_tool.py tests/test_sandbox_task_input_compatibility.py -x`
  — **179 passed, 1 skipped**, 1 existing SQLAlchemy deprecation warning.
- **GREEN — combined current verification:**
  `uv run pytest -q tests/test_workspace_task_input_flow.py tests/test_task_input_dispatch_staging.py tests/test_task_input_bindings.py -x`
  — **102 passed, 1 skipped**, 1 existing SQLAlchemy deprecation warning.
- **PostgreSQL attempt:**
  `TEST_POSTGRES_URL='postgresql://<authorized-test-credentials>@127.0.0.1:55432/openship_test' uv run pytest -q 'tests/test_workspace_task_input_flow.py::test_real_workspace_read_publication_binds_for_consuming_step[postgres]' -x`
  — **could not run**: connection refused at `127.0.0.1:55432` before the
  fixture created its UUID-owned schema. No database/schema was created or
  dropped. The credential is redacted from this report. This is an environment
  blocker, not a test pass.
- **Required full credential-free API lane:**
  `uv run python scripts/run_selected_tests.py --full-lane`
  — **2,557 passed, 1 skipped, 0 failed** across 8 shards.
  An initial invocation with a 120-second harness timeout was terminated
  before results; the same command rerun with a 600-second timeout completed
  successfully.
- **Lint / whitespace:**
  `uv run ruff check src/openship/runs/tasks/inputs.py tests/test_workspace_task_input_flow.py`
  and `git diff --check` — passed.

## Refusal matrix and proof status

The existing SQLite flow exercises foreign scope, non-workspace-read operation,
malformed and absent committed result, uncommitted operation, filename-only
selection, absent step/revision, changed session epoch, same-name distinct
artifacts, source-approval refusal, unresolved selection, precise binding
refusal, and per-step rollback after a binding insert was flushed. The
ambiguous-origin regression refuses duplicate matching bindings without
creating state. The plan-mutation-during-I/O regression changes the persisted
plan while artifact bytes are being read and asserts refusal with no binding.
Plan revision/digest is snapshotted as scalar identity before byte I/O and
compared with the locked refreshed row. The PostgreSQL-parameterized flow
exists but could not be executed because the authorized endpoint was
unavailable.

The existing consumer test does exercise gateway admission and dispatch
resolution after binding and checks the admitted input pin and consumer
configuration. It does not use distinct producer/consumer connector,
credential, and profile identifiers in a real consumer dispatch assertion.
Actual connector-credential lookup and sandbox-profile execution denial remain
8D scope and are **not proven here**.

## Residual acceptance gaps

- No full gateway → Python handler → preparation test asserting exact staged
  bytes and exact artifact identity (`id`, `sha256`, size, media type).
- `bind_workspace_read_input` and `bind_workspace_reads_for_step` remain
  separate resolution entry points with different successful-task-attempt
  requirements; production uses the step-level selector. Consolidation and a
  regression proving a single production entry point remain outstanding.
- PostgreSQL database-backed behavior could not be qualified because the
  configured endpoint refused connections. PostgreSQL contention, lock-wait,
  and lease-expiry qualification remains open (8E scope), never passed.
- Actual connector-credential lookup and sandbox-profile execution denial are
  unproven; they are not inferred from binding or configuration assertions.
- No composed gated-v6 worker-path proof is claimed (8F scope).

The production feature-gate default remains `False`; no gate bypass was added.
`runs/tasks/v6_clock.py` was not changed or wired. The prohibited fixed-database
integration test was not run. The coordinator-owned plan and separate
pre-existing unstaged Task 9 report were not edited.
