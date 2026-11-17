# Task 8D3-E report — fix round 3

## Status and history

Round 1 (`3a5083f`) consolidated the two entries around shared
`_select_workspace_read_origins` selection but Terra rejected it. Round 2
(`b8603ef`) added incomplete-operation refusal, selection-reference pinning,
race coverage, and corrected the positive fixture to use a gateway-published
operation with a linked succeeded attempt. Terra closed the fixture migration
(Item C) but rejected a remaining path where selection returned `None`, allowing
the independent binder read to accept a newly published or corrected
operation.

Round 3 closes that path. Item C remains unchanged. Shared selector semantics,
step-path selection predicates, round-2 expected-reference pinning, and
no-write refusals remain. One PostgreSQL authority test is incompatible with
the new required selection boundary (details under verification); no unrelated
integration test file was changed. This work does not claim 8D3, 8E, 8F, or
parent Task 8 acceptance.

## No-None-pin contract and refusal taxonomy

`bind_workspace_read_input` (`runs/tasks/inputs.py:703-755`) documents and
enforces selection before opening its owned binding session. It obtains a
non-optional `ArtifactRef` from `_require_selected_workspace_read_origin`
(`inputs.py:1086-1122`) and passes that reference as `expected_reference`
(`inputs.py:733-755`). It has no path to `_bind_workspace_read_input` with a
`None` pin.

Both entry points reuse `_select_workspace_read_origins`
(`inputs.py:1004-1083`); its step-path filters and selection behavior are
unchanged. The single-operation view selects by the requested operation ID,
requiring a committed, succeeded `workspace_read_file` and a succeeded
`TaskStepAttempt` for the task. It then checks uniqueness among all eligible
origins for that artifact. Missing operation, wrong capability, wrong scope,
or no attempt-linked origin refuses `task_input_workspace_read_required`;
multiple origins refuse `task_input_workspace_read_ambiguous`. A genuinely
non-succeeded requested operation runs the shared selection and then refuses
`task_input_workspace_read_incomplete` when no eligible origin exists.
Post-selection reference drift refuses `task_input_workspace_read_changed`
(`inputs.py:842-852`). Malformed selected evidence retains the existing
`task_input_workspace_read_invalid`; caller-pending publication retains
`task_input_workspace_read_uncommitted`. No new refusal code was added.

## Round-3 race regressions

Each test uses event barriers with bounded waits and a writer thread that opens
and closes its own committed session. Threads are joined in `finally`; tests
assert the exact refusal, zero binding persistence, and zero binder calls for
pre-selection failures.

The four new race cases were first run against base production behavior
(`b8603ef`) using:

`uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_workspace_task_input_flow.py::test_single_operation_absent_read_published_after_selection_refuses[sqlite] tests/test_workspace_task_input_flow.py::test_single_operation_corrected_after_invalid_selection_refuses[sqlite-capability] tests/test_workspace_task_input_flow.py::test_single_operation_corrected_after_invalid_selection_refuses[sqlite-scope] tests/test_workspace_task_input_flow.py::test_single_operation_no_result_attached_after_selection_refuses[sqlite]`

**RED:** all four failed as expected with **DID NOT RAISE**: after the writer
committed the valid state, the old public path proceeded into its independent
binder read.

- (a) Absent-at-selection, then a separate session publishes a succeeded valid
  operation with no attempt:
  `test_single_operation_absent_read_published_after_selection_refuses`
  **GREEN:** `task_input_workspace_read_required`; operation remains committed,
  there is no attempt or binding, and the binder was not called.
- (b) The requested operation is first wrong-capability or out-of-scope, then
  corrected by a separate session:
  `test_single_operation_corrected_after_invalid_selection_refuses` covers
  both variants. **GREEN:** both return
  `task_input_workspace_read_required`; corrected operation state is preserved,
  with no attempt/binding and no binder call.
- (c) No result at selection, then a separate session attaches a valid result
  with no attempt:
  `test_single_operation_no_result_attached_after_selection_refuses`
  **GREEN:** `task_input_workspace_read_required`; committed result is preserved,
  with no attempt/binding and no binder call.
- Round-2 status-promotion race remains GREEN with
  `task_input_workspace_read_incomplete`; the reference-substitution race
  remains GREEN with `task_input_workspace_read_changed`. Substitution also
  asserts zero new bindings, unchanged attempt count, and committed
  `result_json`, digest, and arguments equal to the writer's committed values.
- Positive control `test_committed_workspace_read_binds_exact_artifact_and_reloads`
  remains GREEN for the unique attempt-linked origin, with exact artifact
  identity and reload assertions.

The original missing-attempt RED/GREEN evidence is retained: base behavior
failed with “DID NOT RAISE”; the corrected public entry refuses
`task_input_workspace_read_required` without a binding.

## Fixture evidence

Round-2 Item C remains closed and unchanged:
`test_committed_workspace_read_binds_exact_artifact_and_reloads` uses
`_publish_read_with_attempt` to call `ToolGateway.execute_tool`, then links the
returned succeeded operation to a succeeded `TaskStepAttempt`; exact artifact
ID, SHA-256, size, media type, and reload assertions remain.

Validation-only refusal fixtures now provide succeeded attempt evidence when
they are intended to reach malformed-result validation; these attempts are
removed immediately after each assertion so they cannot pollute subsequent
step-selection cases. The absent-operation and foreign-scope expectations now
assert the shared selector's `task_input_workspace_read_required` outcome.

## Verification

Every pytest command explicitly ignored
`tests/integration/test_tool_admission_postgres.py`. The authorized disposable
PostgreSQL endpoint was reachable; all PostgreSQL fixture tests use fresh
UUID-owned schemas. Endpoint credentials are not recorded.

- SQLite workspace flow module: **25 passed, 8 endpoint-gated skips** when run
  without the endpoint; this is not PostgreSQL coverage.
- Accepted focused set with the endpoint enabled: **248 passed, 0 skipped**.
  The PostgreSQL publication, status/reference races, and new absent/corrected/
  no-result races all ran on UUID-owned schemas. There are no remaining focused
  skips to explain.
- `tests/integration/test_task_input_authority_postgres.py`: **25 passed, 1
  failed** in the first run; the final endpoint-backed rerun after formatting
  reported **38 passed, 1 failed**. The failure is
  `test_owned_workspace_binding_rechecks_expired_lease_before_commit`:
  it supplies a random absent operation ID and monkeypatches the private binder
  to sleep, expecting the binder to run and return `lease_lost`. Round 3 now
  correctly refuses the absent operation at selection with
  `task_input_workspace_read_required` and never calls the binder. Satisfying
  that assertion would violate this round's explicit no-binder-on-selection-
  failure contract; the integration fixture requires coordinator adjudication
  to migrate it to attempt-linked operation evidence. No production workaround
  or out-of-scope test edit was made.
- Ruff check and Ruff format check for both touched Python files: passed.
- `git diff --check`: passed.
- Required final-tree credential-free full lane (8 shards): **2,590 passed,
  2 skipped, 0 failed** in 186 seconds. Both skips are tests marked outside the
  credential-free lane; the lane summary reports two skips and no failures.

## Residual gates

- Task-graph 409 swallowing at `:1148-1151` remains open.
- Deployed SQLite classification remains open.
- Public-binding saturation remains open.
- Connector-credential lookup remains unproven.
- The composed 8F journey remains open.

## Commit file list

The commit is restricted to:

- `.superpowers/sdd/2026-11-14-task-8-v5-reuse-and-input-staging/task-8D3E-report.md`
- `apps/api/src/openship/runs/tasks/inputs.py`
- `apps/api/tests/test_workspace_task_input_flow.py`
