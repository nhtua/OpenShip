# Task 8E Q4 qualification report

## Status

**Q4 projection implementation is complete. PostgreSQL-endpoint verification is
blocked because `TEST_POSTGRES_URL` is not set in this environment. No 8E
overall, 8F, or parent Task 8 acceptance is claimed.**

## Projection contract

Round 2 follows the coordinator's authorized provider-taxonomy extension. The
step-0 docstring landed in `b92503b` and documents the caller-held,
uncommitted-operation refusal as `task_input_workspace_read_uncommitted`
(`apps/api/src/openship/runs/tasks/inputs.py:712-724`).

The task-step gateway refusal set, as enumerated by the brief from
`execution/gateway.py`'s refusal sites, is:

`task_input_workspace_read_required`, `task_input_workspace_read_ambiguous`,
`task_input_workspace_read_changed`, `task_input_workspace_read_incomplete`,
`task_input_workspace_read_uncommitted`, `task_input_authority_changed`,
`task_input_session_changed`, `lease_lost`, `tool_input_unavailable`,
`unsupported_capability`, `task_input_committed_read_unavailable`.

`ProviderError.SAFE_MESSAGES` (`apps/api/src/openship/providers/errors.py:48-74`)
adds exactly the nine task-input codes previously absent from the provider
vocabulary. Existing `lease_lost` and `unsupported_capability` entries and all
pre-existing copy remain unchanged. No new code was added to
`RETRYABLE_ERROR_CODES`.

`task_graph.py:_project_gateway_refusal` (around `:355-380`, used at the
pre-dispatch binding catch and dispatch catch around `:1170`) extracts only a
string refusal code from the structured HTTP detail. For a code present in
`SAFE_MESSAGES`, it preserves that code and uses the maintained
`execution.gateway._PRE_DISPATCH_MESSAGES` copy if available. Codes without a
maintained-map entry use the existing safe generic projection for that boundary;
they do not become `unsupported_capability`. An unknown code outside
`SAFE_MESSAGES` falls back to `execution_interrupted` and generic safe copy.
`cause=refused` is preserved; HTTP detail messages, database/provider details,
and credentials are never forwarded.

| Tool refusal code | Provider code | `SAFE_MESSAGES` copy | Projection copy | Retryability |
|---|---|---|---|---|
| `task_input_workspace_read_required` | same | Select a committed workspace-read result from an earlier step before continuing. | Task binding: `Task input binding refused: task_input_workspace_read_required`; dispatch fallback: `the tool authority check rejected this step.` | No — missing selection needs user action. |
| `task_input_workspace_read_ambiguous` | same | Select one committed workspace-read result for this step. | Generic safe fallback when not in `_PRE_DISPATCH_MESSAGES`. | No — user must resolve selection ambiguity. |
| `task_input_workspace_read_changed` | same | The selected workspace-read result changed. Select a current result before continuing. | Task binding: `Task input binding refused: task_input_workspace_read_changed`; dispatch fallback: generic safe copy. | No — changed evidence requires a fresh selection. |
| `task_input_workspace_read_incomplete` | same | Complete the selected workspace-read step before using its result. | Generic safe fallback when not in `_PRE_DISPATCH_MESSAGES`. | No — the prerequisite step must be completed. |
| `task_input_workspace_read_uncommitted` | same | Wait for the workspace-read result to be committed, then select it again. | Generic safe fallback when not in `_PRE_DISPATCH_MESSAGES`. | No — transaction state requires a later user selection. |
| `task_input_authority_changed` | same | Task input authority changed. Refresh the task and select an authorized input. | Maintained `_PRE_DISPATCH_MESSAGES` copy. | No — authority must be refreshed, not retried in place. |
| `task_input_session_changed` | same | The task session changed. Refresh the task before continuing. | Maintained `_PRE_DISPATCH_MESSAGES` copy. | No — session authority must be refreshed. |
| `tool_input_unavailable` | same | The selected tool input is unavailable. Select an available source file and try again. | Generic safe fallback; this code is not in `_PRE_DISPATCH_MESSAGES`. | No — unavailable input needs a new selection. |
| `task_input_committed_read_unavailable` | same | The committed workspace-read result is unavailable. Select a current result or run the read again. | Generic safe fallback when not in `_PRE_DISPATCH_MESSAGES`. | No — independent-read unavailability is not classified transient for retry-in-place. |
| `lease_lost` | same | Existing copy: This worker no longer owns the run, so its result was not published. Another worker will finish it. | Generic safe fallback; `lease_lost` is not in `_PRE_DISPATCH_MESSAGES`. | No — existing classification remains nonretryable here; ownership moved to another worker. |
| `unsupported_capability` | same | Existing capability-refusal copy is unchanged. | Generic safe fallback; kept only for genuine capability refusals. | No — capability mismatch needs a different capability/profile. |

The `_PRE_DISPATCH_MESSAGES` task-hop subset contains only
`task_input_authority_changed` and `task_input_session_changed` from this set.
The other listed codes are explicitly unmapped there and use the safe fallback
described above; no refusal code is silently remapped to another code.
`task_input_unavailable` is a distinct existing map entry and is not substituted
for `tool_input_unavailable`.

## Commits and changed paths

The docstring commit `b92503b` changed:

```text
.superpowers/sdd/2026-11-14-task-8-v5-reuse-and-input-staging/task-8E-Q4-report.md
apps/api/src/openship/runs/tasks/inputs.py
```

The provider-taxonomy commit `df89b4f` changed:

```text
.superpowers/sdd/2026-11-14-task-8-v5-reuse-and-input-staging/task-8E-Q4-report.md
apps/api/src/openship/providers/errors.py
```

The task-graph/regression commit changed:

```text
.superpowers/sdd/2026-11-14-task-8-v5-reuse-and-input-staging/task-8E-Q4-report.md
apps/api/src/openship/runs/task_graph.py
apps/api/tests/test_provider_worker.py
apps/api/tests/test_task8_gateway_input_chain.py
apps/api/tests/test_task_graph.py
```

Rayloc commit-message scans: `b92503b` — 0 findings (both clean scans before
the successful retry); `df89b4f` — 0 findings. The final commit scan is recorded
with the final commit.

## Regression evidence

- `test_task_input_refusal_codes_are_safe_nonretryable_provider_errors`:
  **RED** at the `b92503b` provider contract: all 9 new codes raised
  `ValueError: unknown provider error code`. **GREEN** after the taxonomy
  extension: 9 passed; their public shape is unchanged and each remains
  nonretryable.
- `test_gateway_refusal_keeps_code_at_task_route`: **RED** with the unchanged
  `3027c8b` task-graph handler (executed after the separate taxonomy commit):
  `task_input_workspace_read_changed`, `task_input_workspace_read_required`,
  `tool_input_unavailable`, and `lease_lost` each arrived as
  `unsupported_capability`. **GREEN** after projection: 4/4 exact codes. Each
  refused step had no operation persisted and no `TaskInputBinding`; private
  detail was absent and the `HTTPException` remained the cause.
- `test_workspace_binding_refusal_keeps_code_before_dispatch`: 2 passed for
  changed/required at the earlier step-binding boundary; existing safe copy
  (`Task input binding refused: <code>`) is retained there.
- Genuine capability control: the real gateway chain's producer-only
  capability refusal remains `unsupported_capability` after projection. The
  chain's real `tool_input_unavailable` refusal is also passed through
  `_project_gateway_refusal` and retains its code, safe generic copy, and cause.
- No accepted 8D3-G assertion was weakened or migrated. Its prior raw
  `tool_input_unavailable` assertion stays intact; a ProviderError-vocabulary
  coherence assertion was added.

## Verification

Every pytest invocation explicitly ignored
`tests/integration/test_tool_admission_postgres.py`; that fixed-database module
was never run or collected.

- `tests/test_task_graph.py`: **24 passed**.
- `tests/test_provider_worker.py` plus `tests/test_task_graph.py`: **63 passed**
  on the recorded combined run; provider vocabulary focused run: **9 passed,
  30 deselected**.
- `tests/test_task8_gateway_input_chain.py`: **11 passed, 2 skipped**. Both
  skips at line 115 require `TEST_POSTGRES_URL` for PostgreSQL authority
  evidence. Thus all 11 runnable cases passed; the accepted 13-case
  with-endpoint result could not be reproduced here.
- Accepted focused set, including the two lock-dependency cases, without the
  endpoint: **235 passed, 15 skipped**. All 15 skips require
  `TEST_POSTGRES_URL`: 8 PostgreSQL workspace-flow variants, 5 PostgreSQL
  migration variants, and 2 PostgreSQL gateway-chain variants. The accepted
  endpoint baseline is **250 passed / 0 skipped**, but was not run because
  `TEST_POSTGRES_URL` is unset.
- `tests/integration/test_task_input_authority_postgres.py` without the
  endpoint: **7 passed, 33 skipped**. Every skip requires
  `TEST_POSTGRES_URL`; the required endpoint baseline of **40 cases** remains
  unverified. No database was created or dropped.
- Ruff lint passed for all touched Python files. Ruff formatter checks passed
  for the complete production files and the changed ranges in tests;
  `git diff --check` passed.
- Required credential-free final full lane, 8 shards:
  **2,605 passed, 2 skipped, 0 failed** in 190.7 seconds. This is 15 more
  passes than the accepted 2,590 baseline. The two skips were the lane's
  endpoint-gated PostgreSQL variants; without `TEST_POSTGRES_URL`, they are not
  PostgreSQL evidence.

## Remaining blockers

- `TEST_POSTGRES_URL` is absent: the focused **250 passed / 0 skipped** endpoint
  run, all **40** PostgreSQL authority cases, and both endpoint-gated chain
  cases remain unverified.
- Deployed SQLite classification.
- Public-binding saturation.
- Connector-credential lookup.
- The composed 8F journey.

These do not constitute 8E overall, 8F, or parent Task 8 acceptance.
