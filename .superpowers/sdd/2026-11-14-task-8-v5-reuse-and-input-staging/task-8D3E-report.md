# Task 8D3-E report

## Status

Implemented the entry-point consolidation. This report does not claim 8D3, 8E, 8F, or parent Task 8 acceptance.

## Authority contract before and after

**Before (verified starting state from the brief):** `runs/task_graph.py:338/342` calls only `bind_workspace_reads_for_step` (`runs/tasks/inputs.py:856`). That path joins succeeded `TaskStepAttempt` evidence and selects a unique origin per artifact. The separate public `bind_workspace_read_input` (`inputs.py:703`) could bind a succeeded in-scope read without a succeeded task attempt and did not reject duplicate origins.

**After:** `bind_workspace_reads_for_step` remains the documented production entry. Both public entries now use `_select_workspace_read_origins` (`inputs.py:964`) for the same committed, succeeded, task-attempt-linked origin selection and the same required/ambiguous refusal codes. The single-operation entry validates the requested operation against the unique selected origin before invoking the existing binder. The shared private binder still handles operation/result/argument validation and expected-reference revalidation; the step path retains prepare-only snapshot and all-or-nothing owned persistence.

Preserved: committed-only visibility, scope and identity checks, result digest/coherence validation, `expected_reference` mismatch as `task_input_workspace_read_changed`, DB-clock lease recheck before owned commit, per-step atomic persistence, and prepare-only snapshot phase. `bind_workspace_read_input` retains its public signature and documents that it is the single-operation view of the step contract; production steps use `bind_workspace_reads_for_step`.

## Regressions and evidence

- **Missing attempt RED:** `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_workspace_task_input_flow.py::test_single_operation_binding_requires_succeeded_step_attempt -x` failed on base behavior with “DID NOT RAISE”; the operation had been bound without an attempt.
- **Missing attempt GREEN:** same command after consolidation: 1 passed. It asserts `task_input_workspace_read_required`, zero bindings, operation remains succeeded, and no attempt is created.
- **Duplicate artifact evidence:** the workspace publication regression creates two succeeded operations reading the same artifact, with only one succeeded task attempt. Passing the unlinked operation to the single-operation entry returns the step-level `task_input_workspace_read_required` code and writes no binding. Existing step-path coverage continues to verify `task_input_workspace_read_ambiguous` when multiple attempt-linked origins exist.
- **Positive control / cross-entry evidence:** unique publication evidence binds through the single-operation entry; the operation entry's exact ArtifactRef is asserted equal to the artifact binding produced through the maintained production step route. The regression also confirms the task-graph route does not call the single-operation entry.

## Fixture migrations

- `test_committed_workspace_read_binds_exact_artifact_and_reloads` now publishes a succeeded `TaskStepAttempt` for its succeeded workspace-read operation. Reason: it was accepted coverage that relied on the former permissive single-operation authority; its positive assertion remains intact under maintained attempt evidence.
- No other accepted fixture required migration. Existing refusal fixtures continue to exercise their specific refusal codes. The large workspace-publication test already uses maintained publication and attempt evidence.

No production caller other than `runs/task_graph.py` uses `bind_workspace_read_input`; it remains a public API exercised by tests only.

## Verification

From `apps/api`, all pytest commands explicitly ignored `tests/integration/test_tool_admission_postgres.py`.

- Focused accepted set from the brief: **227 passed, 8 skipped** (includes all 13 `test_task8_gateway_input_chain.py` cases; no regression).
- Authorized PostgreSQL authority module: **39 passed** using UUID-owned fixture schemas on the authorized disposable endpoint. The endpoint credential is intentionally not reproduced here.
- Ruff check and Ruff format check on `src/openship/runs/tasks/inputs.py` and `tests/test_workspace_task_input_flow.py`: passed.
- Required final-tree full lane, `PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' uv run python scripts/run_selected_tests.py --full-lane`: **2,583 passed, 2 skipped, 0 failed** across 8 shards.
- `git diff --check` on all task-owned changed files: passed.

## Residual gates

- Task-graph 409 swallowing at `:1148-1151` remains open.
- Deployed SQLite classification remains open.
- Public-binding saturation remains open.
- Connector-credential lookup remains unproven.
- The composed 8F journey remains open.
