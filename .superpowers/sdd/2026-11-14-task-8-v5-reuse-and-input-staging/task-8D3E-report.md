# Task 8D3-E report — fix round 2

## Status

Round 1 landed the shared selection helper and missing-attempt rule in
`3a5083f`, but Terra did not accept it. This round addresses the two Important
findings: it closes the selection-to-bind cross-read window and migrates the
positive fixture to gateway-published operation evidence plus its linked
succeeded attempt. The accepted shared `_select_workspace_read_origins` reuse,
step-path selection predicates, no-write refusals, and missing-attempt
RED/GREEN evidence are retained. No 8D3, 8E, 8F, or parent Task 8 acceptance is
claimed.

## Authority contract and round-2 fixes

Production continues to call `bind_workspace_reads_for_step`; its selection
predicates at `runs/tasks/inputs.py:972-985` are unchanged from round 1.
`_select_workspace_read_origins` at `inputs.py:965` remains the sole
attempt-linked unique-origin selector shared by the entries.

The round-1 single-operation path could return early for a non-succeeded
operation (`inputs.py:1021-1029` in round 1), then let the binder's separate
session observe a later success. It also failed to pin selection's
`ArtifactRef`. Now `bind_workspace_read_input` calls the selection authority
before opening its owned binding session and passes the returned reference as
`expected_reference` (`inputs.py:726-738`). For a non-succeeded operation,
`_require_selected_workspace_read_origin` runs the shared selector and refuses
immediately with the existing `task_input_workspace_read_incomplete` code
(`inputs.py:1022-1048`); a later state transition cannot make the binder
reconsider it. For a unique succeeded origin, the helper returns the selected
reference (`inputs.py:1057-1066`), and `_bind_workspace_read_input` compares the
later committed read against that pin, refusing changes as
`task_input_workspace_read_changed` (`inputs.py:842-852`). These are separate
short committed-read sessions; no lock is held across artifact I/O.

## Race regressions and RED/GREEN evidence

The deterministic regressions use `threading.Event` barriers with five-second
timeouts. Concurrent writers use distinct `lane.session_factory` sessions;
each session is context-managed, each writer is joined in `finally`, and the
tests assert zero bindings.

- Status promotion race:
  `test_single_operation_refuses_if_unlinked_read_succeeds_after_selection`
  has no attempt for the operation. A second session commits `running` →
  `succeeded` only after selection has determined there is no linked origin.
  Before the round-2 fix,
  `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_workspace_task_input_flow.py::test_single_operation_refuses_if_unlinked_read_succeeds_after_selection -x`
  failed with **DID NOT RAISE**: the later binder read accepted the newly
  succeeded operation. After the fix, the same test passes with
  `task_input_workspace_read_incomplete` and no binding/attempt.
- Reference substitution race:
  `test_single_operation_pins_reference_across_selection_and_bind` changes the
  committed result and matching arguments to a different valid artifact from a
  separate session after selection and before the binder's read. Before the
  fix,
  `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_workspace_task_input_flow.py::test_single_operation_pins_reference_across_selection_and_bind -x`
  failed with **DID NOT RAISE**. After the fix it passes with
  `task_input_workspace_read_changed` and no binding.
- Positive control:
  `test_committed_workspace_read_binds_exact_artifact_and_reloads` still binds
  a unique attempt-linked published read and checks exact artifact ID, SHA-256,
  size, media type, and reloaded binding. It passes on SQLite and PostgreSQL.

The pre-existing missing-attempt regression remains: base-behavior RED was
“DID NOT RAISE”; GREEN refuses `task_input_workspace_read_required`, creates
zero bindings, and leaves operation state otherwise unchanged.

## Fixture migration correction

The round-1 report incorrectly called a hand-constructed operation plus a
hand-inserted attempt “maintained” evidence. The fixture
`test_committed_workspace_read_binds_exact_artifact_and_reloads` now uses
`_publish_read_with_attempt` (`tests/test_workspace_task_input_flow.py:245`):
it invokes `ToolGateway.execute_tool` with the workspace-read capability and
artifact ID, asserts the gateway-published operation succeeded, then records a
succeeded `TaskStepAttempt` linked to the returned operation ID, matching the
publication/attempt sequence already used by the module's larger maintained
workspace flow. Its exact artifact and reload assertions are preserved.

## Verification

Every pytest invocation explicitly ignored
`tests/integration/test_tool_admission_postgres.py`. PostgreSQL used the
authorized endpoint via process environment and fresh UUID-owned schemas; the
endpoint was reachable for these final-tree runs. No credentials are recorded
here.

- New races, missing-attempt regression, and positive control: **4 passed**.
- Full accepted focused set with PostgreSQL enabled:
  **240 passed, 0 skipped** in 131.59 seconds. The three PostgreSQL variants
  for the migrated positive fixture and race regressions ran on UUID-owned
  schemas. There are no remaining skips to explain. The 8 skips in the
  historical round-1 count were endpoint-gated cases run without
  `TEST_POSTGRES_URL`; they are not counted as current evidence.
- `tests/integration/test_task_input_authority_postgres.py` on the reachable
  authorized endpoint: **39 passed** on the final production/test tree in
  84.13 seconds.
- Ruff check and Ruff format check for all touched Python files: passed.
- Safe credential-free full lane on the final tree
  (`PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' uv run python scripts/run_selected_tests.py --full-lane`):
  **2,584 passed, 2 skipped, 1 failed** across 8 shards in 193.8 seconds.
  The sole failure was unrelated to this change:
  `tests/test_lock_sandbox_dependencies.py::test_lock_resolves_transitive_closure_and_verifies_hashes_offline`
  reported `lock generation requires uv 0.12.23`; the environment has uv
  0.13.8. No retry was run.
- `git diff --check` for every touched file: passed.

## Residual gates

- Task-graph 409 swallowing at `:1148-1151` remains open.
- Deployed SQLite classification remains open.
- Public-binding saturation remains open.
- Connector-credential lookup remains unproven.
- The composed 8F journey remains open.
- The safe full lane remains blocked by the pinned-uv mismatch above; its other
  2 skips are recorded in the lane output and are not PostgreSQL evidence.

## Commit file list

After commit, verify `git diff --name-only HEAD^..HEAD` is exactly:

- `.superpowers/sdd/2026-11-14-task-8-v5-reuse-and-input-staging/task-8D3E-report.md`
- `apps/api/src/openship/runs/tasks/inputs.py`
- `apps/api/tests/test_workspace_task_input_flow.py`
