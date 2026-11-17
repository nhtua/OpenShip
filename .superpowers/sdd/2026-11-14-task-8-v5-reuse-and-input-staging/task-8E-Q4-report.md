# Task 8E Q4 qualification report

## Status

**Q4 implementation and requested verification are complete; not 8E overall.**
The three step-binding refusal cases now exercise actual workspace-read
publication and the maintained task-graph step-binding wrapper, which invokes
the real selector/binder and projects the exact provider code and safe copy.
The compiled v6 conversation journey still does not express a
workspace-read-consuming task step; the qualification boundary is described
below rather than represented with fabricated graph behavior. No 8E overall,
8F, or parent Task 8 acceptance is claimed.

## Round 3 continuation

### Contract and implementation state

- `SAFE_MESSAGES` is the task-input vocabulary. `execution/gateway.py` derives
  every `_PRE_DISPATCH_MESSAGES` key beginning with `task_input_` from that
  mapping; connector/AWS/tool strings remain in the original literal map.
- Current gateway copies were retained exactly for the pre-existing
  `_PRE_DISPATCH_MESSAGES` task-input codes. New private-binder classifications
  have fixed safe copy. No new code was added to
  `RETRYABLE_ERROR_CODES`; these refusals require changed authority, a fresh
  selection, restored lease, or refreshed task state rather than in-place retry.
- `task_input_workspace_read_uncommitted` was removed from `SAFE_MESSAGES`.
  Its only raises are in `bind_workspace_read_input` (`inputs.py:740-747,
  763-768`), the public single-operation entry. The task-graph step selector
  calls `bind_workspace_reads_for_step` (`inputs.py:900`) and the private binder
  directly; it does not traverse that public entry.
- Unknown `task_input_*` classifications outside `SAFE_MESSAGES` project to
  `task_input_refusal_unclassified`; non-task-input unknowns still project to
  `execution_interrupted`. A regression covers the aggregate fallback.
- Injection-based task-graph regressions and direct projector assertions in
  the gateway-chain test were removed. The current task-graph dispatch tests use
  `ToolGateway`, including an actual gateway-published download artifact before
  the refusal. They cover precise `tool_input_unavailable` and `lease_lost`
  codes/copy, no new task-input binding or successful analyze attempt, and the
  refused analyze operation is not admitted.
- `test_gateway_dispatch_rehydrates_persisted_task_pin_and_stages_exact_bytes`
  now also publishes committed workspace-read results through the real
  `ToolGateway`, then drives the maintained
  `task_graph._bind_workspace_inputs_for_step` path for:
  `task_input_workspace_read_required` (no succeeded attempt link),
  `task_input_workspace_read_ambiguous` (two succeeded attempt-linked reads
  for the same artifact), and `task_input_workspace_read_changed` (committed
  result reference mutation after selection, followed by the actual binder).
  Each asserts the structured HTTP refusal as the projected ProviderError's
  cause, the exact projected code and `SAFE_MESSAGES` copy, and no change in
  operation, attempt, or binding counts / no consumer binding. The changed-case
  hook mutates committed evidence but calls the original private binder; it
  does not replace the binder or manufacture an HTTP refusal.

### Reachability table

The following codes are raised on the step-input/admission/staging hop. Repeated
sites are grouped by file; line numbers refer to this round-3 tree.

| Code | Reachable raise sites |
|---|---|
| `task_input_workspace_read_required` | `runs/tasks/inputs.py:836, 1034, 1057, 1075` |
| `task_input_workspace_read_ambiguous` | `runs/tasks/inputs.py:1064, 1080` |
| `task_input_workspace_read_incomplete` | `runs/tasks/inputs.py:841, 1113, 1119` |
| `task_input_workspace_read_changed` | `runs/tasks/inputs.py:884` |
| `task_input_workspace_read_invalid` | `runs/tasks/inputs.py:855, 873, 995` |
| `task_input_workspace_read_not_found` | `runs/tasks/inputs.py:827` |
| `task_input_workspace_read_uncommitted` | `runs/tasks/inputs.py:744, 766`; raised only by the public single-operation binder, not reachable through the step selector |
| `task_input_committed_read_unavailable` | `runs/tasks/inputs.py:90-183` (independent committed-read checks) |
| `task_input_bytes_unavailable` | `runs/tasks/inputs.py:214, 219`; `sandboxes/tool.py:418` |
| `task_input_digest_changed` | `runs/tasks/inputs.py:210, 224, 438`; `sandboxes/tool.py:372, 403, 416, 425` |
| `task_input_scope_mismatch` | `runs/tasks/inputs.py:386, 409, 423, 454`; `execution/admission.py:209` |
| `task_input_unavailable` | `runs/tasks/inputs.py:434`; `sandboxes/tool.py:401` |
| `task_input_step_unapproved` | `runs/tasks/inputs.py:245, 258, 279, 294` |
| `task_input_producer_missing` | `runs/tasks/inputs.py:444, 651` |
| `task_input_changed` | `runs/tasks/inputs.py:643` |
| `task_input_reference_changed` | `runs/tasks/inputs.py:672` |
| `task_input_authority_changed` | `runs/tasks/inputs.py:253, 373, 479, 526, 531, 537, 554, 573, 590, 598, 620, 663`; `execution/admission.py:212, 229, 246, 384, 391, 429`; `sandboxes/tool.py:361` |
| `task_input_authority_unavailable` | `execution/admission.py:146, 149`; `sandboxes/tool.py:306, 314` |
| `task_input_plan_changed` | `execution/admission.py:222, 388, 432`; `sandboxes/tool.py:346` |
| `task_input_session_changed` | `sandboxes/tool.py:378` |
| `task_input_binding_revoked` | `sandboxes/tool.py:339, 356` |
| `task_input_binding_missing` | `execution/admission.py:237` |
| `task_input_binding_ambiguous` | `execution/admission.py:239` |
| `task_input_binding_incomplete` | `execution/admission.py:242` |
| `tool_input_unavailable` | `execution/admission.py:160, 191, 360, 505` |
| `lease_lost` | `execution/admission.py:71, 104, 297, 305, 607`; `runs/tasks/inputs.py:523` |
| `task_input_refusal_unclassified` | Projection fallback: `runs/task_graph.py:368-371` |
| `task_input_reference_required` | `runs/tasks/inputs.py:352, 731, 811`; exact artifact references/operation IDs are supplied by the maintained step path, so not reachable on this hop |
| `task_input_binding_invalid` | `runs/tasks/inputs.py:362`; task/step identity comes from validated task-graph state, so not reachable on this hop |
| `task_input_selection_invalid` | `runs/tasks/inputs.py:919`; duplicate IDs are removed by `runs/task_graph.py:319` before the step binder, so not reachable on this hop. Malformed model arguments at `task_graph.py:292-318` become a local `unsupported_capability`, not this provider code. |

Added provider entries are `task_input_workspace_read_invalid`,
`task_input_workspace_read_not_found`, `task_input_authority_unavailable`,
`task_input_scope_mismatch`, `task_input_plan_changed`,
`task_input_digest_changed`, `task_input_bytes_unavailable`,
`task_input_binding_revoked`, `task_input_binding_missing`,
`task_input_binding_ambiguous`, `task_input_binding_incomplete`,
`task_input_unavailable`, `task_input_changed`, `task_input_step_unapproved`,
`task_input_producer_missing`, `task_input_reference_changed`, and
`task_input_refusal_unclassified`; none was added to the retryable set.
`task_input_workspace_read_uncommitted` is the sole removed provider entry and
its unreachable sites are documented above. `task_input_selection_invalid` is
not a reachable provider refusal on this hop: malformed selection is rejected
locally, and duplicate IDs are deduplicated before invoking the binder.

### Honest RED/GREEN evidence

At base `3027c8b`, the new real-route dispatch test was copied into a temporary
detached worktree and run for both cases. Each failed at the intended assertion:

```text
assert 'unsupported_capability' == 'tool_input_unavailable'
assert 'unsupported_capability' == 'lease_lost'
```

The test calls the actual gateway; it first publishes a download artifact and
then reaches the real gateway refusal. On the round-3 tree, both pass with the
refusal's own code and `SAFE_MESSAGES` copy. The temporary worktree was removed.

Binding-family qualification uses real publication through
`ToolGateway.execute_tool` in `tests/test_task8_gateway_input_chain.py`, then
calls the maintained step-preparation wrapper
`runs/task_graph.py:322-352` (which invokes the real
`bind_workspace_reads_for_step` at `:338-349`) and its actual authority selector
at `runs/tasks/inputs.py:900-967, 1006-1083`. The compiled graph route is not
used for these three refusal cases: the test task-graph lane is graph v5, while
`runs/dispatch.py:19-28` maps graph v6 to `build_conversation_graph`, not
`build_task_graph`; the v5 invocation only initializes `task_context` for
`ExecutionConfigV6` at `runs/task_graph.py:520-553`. Constructing a purported
compiled-v6 workspace-read journey here would therefore fake the route. The
maintained pre-dispatch binding wrapper is the honest qualification boundary;
there is no claim that these three cases were run through a compiled v6 graph.
Artifact-byte staging failures remain a separate boundary: actual gateway
publication returns a failed `PublishedToolResult`, rather than raising the
original HTTP refusal through the task-graph projection catch.

### Round 3 verification

Every pytest command below explicitly ignores
`tests/integration/test_tool_admission_postgres.py`; it was never run or
collected. PostgreSQL fixtures used the authorized endpoint and fresh
UUID-owned schemas; no database was created or dropped.

- Task graph plus provider worker modules: **77 passed**.
- Gateway input chain with endpoint: **16 passed, 0 skipped** (includes the
  three real binding-family refusal cases).
- Task-input authority PostgreSQL module with endpoint: **40 passed, 0 failed**.
- Accepted focused set with endpoint, including both lock dependency cases:
  **253 passed, 0 skipped**.
- Ruff lint passed. Ruff formatter checks passed for the changed ranges of the
  touched Python files (whole-file formatting would alter pre-existing
  formatting outside these changes). `git diff --check` passed.
- Credential-free full lane:
  `PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' uv run python scripts/run_selected_tests.py --full-lane`
  — **2,622 passed, 2 skipped, 0 failed** across 8 shards in 190.0 seconds.
  Shards 1–8 respectively reported 328, 327, 328, 328, 328, 327, 328, and
  328 passed; the two skips were in shards 2 and 6. The fixed-database module
  was excluded by `PYTEST_ADDOPTS` and was never run or collected.

### Commit state and remaining blocker

The three requested real binding-family cases are verified at the maintained
step-preparation/binding authority; compiled-v6 journey coverage remains the
qualification limitation above. The coordinator plan file remains untouched
and unstaged. `git diff --name-only HEAD^..HEAD` for the requested commit:

```text
.superpowers/sdd/2026-11-14-task-8-v5-reuse-and-input-staging/task-8E-Q4-report.md
apps/api/src/openship/execution/gateway.py
apps/api/src/openship/providers/errors.py
apps/api/src/openship/runs/task_graph.py
apps/api/tests/test_provider_worker.py
apps/api/tests/test_task8_gateway_input_chain.py
apps/api/tests/test_task_graph.py
```

Qualification limitation: these binding refusals are not executed inside a
compiled v6 conversation graph because that graph does not dispatch the v5
task graph; the real maintained pre-dispatch authority path is tested instead.
Staged-byte unavailability, deployed SQLite classification,
public-binding saturation, connector-credential lookup, and the composed 8F
journey remain outside this Q4 change. This does not claim 8E overall, 8F, or
parent Task 8 acceptance.

## Projection contract (round-2 state; superseded)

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

## Commits and changed paths (round-2 history)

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

## Regression evidence (round-2 history)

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

## Verification (round-2 history; superseded by round 3 above)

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

## Remaining blockers (round-2 history)

- `TEST_POSTGRES_URL` is absent: the focused **250 passed / 0 skipped** endpoint
  run, all **40** PostgreSQL authority cases, and both endpoint-gated chain
  cases remain unverified.
- Deployed SQLite classification.
- Public-binding saturation.
- Connector-credential lookup.
- The composed 8F journey.

These do not constitute 8E overall, 8F, or parent Task 8 acceptance.
