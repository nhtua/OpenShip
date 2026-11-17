# Task 8E Q4 qualification report

## Status

**8E-Q4 projection qualification is complete at the authorized boundary; not 8E overall.**
The three step-binding refusal cases now exercise actual workspace-read
publication and the maintained task-graph step-binding wrapper, which invokes
the real selector/binder and projects the exact provider code and safe copy.
Compiled chat-v6 binding-refusal coverage is **deferred to unit 8F as a
mandatory carried requirement**, recorded in the sub-plan's 8F RED section.
This report does not claim v6 journey coverage. No 8E overall, 8F, or parent
Task 8 acceptance is claimed.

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

### Current projection mapping

All refusals in this table are non-retryable (`ProviderError.retryable` is
derived from `RETRYABLE_ERROR_CODES`, which contains only `rate_limited` and
`provider_unavailable`). The one-line reason explains why repeating the same
step in place cannot resolve the refusal.

| Gateway/tool refusal code | Provider code | `SAFE_MESSAGES` copy | Retryable |
|---|---|---|---|
| `task_input_workspace_read_required` | same | Select a completed workspace read before using its result. | No — a completed read must be selected. |
| `task_input_workspace_read_ambiguous` | same | Select one saved workspace-read result for this step. | No — the user must resolve which result to use. |
| `task_input_workspace_read_incomplete` | same | Complete the selected workspace-read step before using its result. | No — the prerequisite read must complete. |
| `task_input_workspace_read_changed` | same | The selected workspace-read result changed. Select a current result before continuing. | No — changed evidence requires a fresh selection. |
| `task_input_workspace_read_invalid` | same | The saved workspace read is invalid; run the read again and select its current result. | No — the invalid read must be rerun. |
| `task_input_workspace_read_not_found` | same | The workspace-read operation is unavailable; run it again and select its current result. | No — a new read result is required. |
| `task_input_committed_read_unavailable` | same | The saved workspace-read result is unavailable. Select a current result or run the read again. | No — missing saved evidence is not transient retry-in-place. |
| `task_input_digest_changed` | same | The approved task input bytes changed; select a verified artifact again. | No — changed bytes require a new verified selection. |
| `task_input_bytes_unavailable` | same | The approved task input bytes could not be read safely. | No — unavailable bytes require recovery or a new selection. |
| `task_input_step_unapproved` | same | This task step is not approved to use the selected input; refresh the task. | No — task approval must change. |
| `task_input_scope_mismatch` | same | The task input is outside the consumer task's authorized scope. | No — scope must be corrected. |
| `task_input_unavailable` | same | The approved task input is no longer available. | No — a current input must be selected. |
| `task_input_producer_missing` | same | The task input source result is unavailable; run its source step again. | No — the source step must be rerun. |
| `task_input_changed` | same | The task input changed while it was being bound; select a current input again. | No — selection must be refreshed. |
| `task_input_reference_changed` | same | The bound artifact changed; select a verified artifact again. | No — changed artifact identity requires reselection. |
| `task_input_authority_changed` | same | Task input authority changed; refresh the task before continuing. | No — authority must be refreshed. |
| `task_input_authority_unavailable` | same | Task input authority is unavailable for this execution. | No — authority must be restored before retry. |
| `task_input_plan_changed` | same | The validated task plan changed; refresh the task before continuing. | No — the current plan must be reloaded. |
| `task_input_binding_missing` | same | No current task binding authorizes this input. | No — a valid binding must be established. |
| `task_input_binding_ambiguous` | same | More than one task binding matches this input; resolve the ambiguity. | No — the ambiguity must be resolved. |
| `task_input_binding_incomplete` | same | The task input binding is incomplete and cannot be staged. | No — incomplete authority cannot be retried. |
| `tool_input_unavailable` | same | The selected tool input is unavailable. Select an available source file and try again. | No — a different available input is needed. |
| `lease_lost` | same | This worker no longer owns the run, so its result was not published. Another worker will finish it. | No — ownership has transferred. |
| `unsupported_capability` | same | The selected model profile does not support the requested capability. Choose a profile that declares it, or ask for text only. | No — capability/profile selection must change. |
| Unknown `task_input_*` code | `task_input_refusal_unclassified` | A task input was refused for an unclassified reason; refresh the task and select an authorized input again. | No — unknown authority refusals require refresh, not replay. |
| Non-task-input code without a safe provider classification | `execution_interrupted` | The tool execution was interrupted and will not be repeated automatically. | No — dispatch outcome is unknown and must not be replayed automatically. |

`task_input_workspace_read_uncommitted` is removed from the provider vocabulary;
its public single-operation binder raises are not reachable through the maintained
step selector. `task_input_reference_required`, `task_input_binding_invalid`,
and `task_input_selection_invalid` are likewise excluded from this hop: exact
references/identities are supplied by maintained state and duplicate selections
are removed before binding.

### Reachability inventory

#### (a) Provider-hop raise sites — step path

These structured HTTP refusals reach the maintained task-graph catch/projection
through the step selector (`_select_workspace_read_origins`, lines 1006–1083)
and private binder (`_bind_workspace_read_input`, beginning at line 793):

| Code | Provider-hop sites |
|---|---|
| `task_input_workspace_read_required` | `runs/tasks/inputs.py:835, 1074` |
| `task_input_workspace_read_ambiguous` | `runs/tasks/inputs.py:1079` |
| `task_input_workspace_read_incomplete` | `runs/tasks/inputs.py:840` |
| `task_input_workspace_read_changed` | `runs/tasks/inputs.py:883` |
| `task_input_workspace_read_invalid` | `runs/tasks/inputs.py:854, 872, 994` |
| `task_input_workspace_read_not_found` | `runs/tasks/inputs.py:826` |
| `task_input_committed_read_unavailable` | `runs/tasks/inputs.py:89-183` (shared `_independent_session` helper used by step path) |
| `task_input_digest_changed` | `runs/tasks/inputs.py:209, 223, 437` |
| `task_input_bytes_unavailable` | `runs/tasks/inputs.py:213, 218` |
| `task_input_scope_mismatch` | `runs/tasks/inputs.py:385, 409, 422, 453`; `execution/admission.py:209` |
| `task_input_unavailable` | `runs/tasks/inputs.py:433` |
| `task_input_step_unapproved` | `runs/tasks/inputs.py:245, 257, 278, 293` |
| `task_input_producer_missing` | `runs/tasks/inputs.py:443, 650` |
| `task_input_changed` | `runs/tasks/inputs.py:642` |
| `task_input_reference_changed` | `runs/tasks/inputs.py:671` |
| `task_input_authority_changed` | `runs/tasks/inputs.py:252, 372, 478, 525, 530, 536, 553, 572, 589, 597, 619, 662`; `execution/admission.py:212, 229, 246, 384, 391, 429` |
| `task_input_authority_unavailable` | `execution/admission.py:146, 149` |
| `task_input_plan_changed` | `execution/admission.py:222, 388, 432` |
| `task_input_binding_missing` | `execution/admission.py:237` |
| `task_input_binding_ambiguous` | `execution/admission.py:239` |
| `task_input_binding_incomplete` | `execution/admission.py:242` |
| `tool_input_unavailable` | `execution/admission.py:160, 191, 360, 505` |
| `lease_lost` | `execution/admission.py:71, 104, 297, 305, 607`; `runs/tasks/inputs.py:522` |
| `unsupported_capability` | `execution/admission.py:324` |
| `task_input_refusal_unclassified` | Projection fallback: `runs/task_graph.py:368-371` |
| `execution_interrupted` | Projection fallback for non-task-input refusals: `runs/task_graph.py:363-366, 373-377` |

#### (a2) Single-operation-entry-only provider raise sites

Two single-operation routes are distinct from the step path. The public
`bind_workspace_read_input` entry at `runs/tasks/inputs.py:703` calls
`_require_selected_workspace_read_origin` at `:1086`; that helper is not used by
the step path. Separately, `_select_workspace_read_origins` has
`requested_operation_id` branches at `:1028` and `:1045`, reached by the
single-operation helper passing `requested_operation_id=operation_id` at
`:1097-1104`. The step path calls the selector at `:921-925` without that
argument, so these branches do not qualify as step-path provider-hop coverage:

| Code | Single-operation-entry-only sites |
|---|---|
| `task_input_workspace_read_required` | `runs/tasks/inputs.py:1033, 1056` (`requested_operation_id` branches) |
| `task_input_workspace_read_ambiguous` | `runs/tasks/inputs.py:1063` (`requested_operation_id` branch) |
| `task_input_workspace_read_incomplete` | `runs/tasks/inputs.py:1112, 1118` (`_require_selected_workspace_read_origin`) |
| Removed `task_input_workspace_read_uncommitted` | `runs/tasks/inputs.py:740, 766` (only the public entry emits this removed classification) |

#### (b) Staging/publication failures, not provider-hop sites

`ToolPublicationError` is converted into a failed `PublishedToolResult`; these
sites do not raise the structured refusal through `_project_gateway_refusal`
and do not establish a provider-hop requirement:

| Code | Staging/publication sites |
|---|---|
| `task_input_authority_unavailable` | `sandboxes/tool.py:306, 314` |
| `task_input_binding_revoked` | `sandboxes/tool.py:339, 356` |
| `task_input_plan_changed` | `sandboxes/tool.py:346` |
| `task_input_authority_changed` | `sandboxes/tool.py:361` |
| `task_input_digest_changed` | `sandboxes/tool.py:372, 416, 425` |
| `task_input_session_changed` | `sandboxes/tool.py:378` |
| `task_input_bytes_unavailable` | `sandboxes/tool.py:418` |
| Dynamic task-input refusal | `sandboxes/tool.py:405` (`ToolPublicationError(code)`) |

### Honest RED/GREEN evidence

For the copy-token defect, the updated regression was copied into a temporary
worktree at pre-fix base `769c09c` and run there. The observed failure was:

```text
E AssertionError: assert 'task_input_workspace_read_required' not in 'Task input selection is required; select a committed workspace read (task_input_workspace_read_required).'
```

The assertion failed because the old copy embedded that refusal code. The
temporary worktree was removed after capturing the failure.

At pre-projection base `3027c8b`, the real gateway dispatch regressions observed
the blanket-code failures:

```text
assert 'unsupported_capability' == 'tool_input_unavailable'
assert 'unsupported_capability' == 'lease_lost'
```

The three real-publication binding-family cases were also run against that base;
their exact expected-code assertion failures were:

```text
assert 'unsupported_capability' == 'task_input_workspace_read_required'
assert 'unsupported_capability' == 'task_input_workspace_read_ambiguous'
assert 'unsupported_capability' == 'task_input_workspace_read_changed'
```

Binding-family qualification uses real publication through
`ToolGateway.execute_tool` in `tests/test_task8_gateway_input_chain.py`, then
calls the maintained step-preparation wrapper
`runs/task_graph.py:338-344` → `_project_gateway_refusal`; the dispatch catch is
`runs/task_graph.py:1174-1176`. The three binding-family cases qualify the
maintained wrapper/authority catch surface; the two dispatch cases qualify the
compiled-v5 gateway dispatch catch. Neither is compiled-v6 journey coverage.

The verified v6 delegation is
`runs/dispatch.py:25` (`("chat", 6)` → `build_conversation_graph`) →
`runs/conversation_graph.py:251-253` (answer node → `runtime.invoke_task_lifecycle`)
→ `runs/sessions/runtime.py:33-38` (`clients.task_turn`) →
`runs/worker.py:425-479` (nested `build_task_graph`) →
`runs/task_graph.py:515-553` (v6 task context) and `:1097-1104` (step preparation
→ `_bind_workspace_inputs_for_step` → `_project_gateway_refusal`). Compiled
chat-v6 binding-refusal journey coverage is deferred to unit 8F as a mandatory
carried RED requirement in the sub-plan's 8F section. Staging/publication
failures are separate: they become failed `PublishedToolResult`s rather than
raising the original HTTP refusal through this provider projection catch.

### Round 4 changes and evidence

The wrapper's projected-code assertion was absent at `32306f`
(`apps/api/tests/test_workspace_task_input_flow.py:2036`). The direct
invocation already asserted the structured refusal at lines 2021–2023, but that
is a different call than the maintained wrapper. Added the exact code assertion
next to its copy assertion in `apps/api/tests/test_workspace_task_input_flow.py`
(line 2036); this is coverage restoration, not a behavior change, so no RED is
claimed. The wrapper assertion before this round was:

```python
assert (
    precise_refusal.value.safe_message
    == SAFE_MESSAGES["task_input_workspace_read_required"]
)
```

After restoration, `apps/api/tests/test_workspace_task_input_flow.py:2036-2040`
contains:

```python
assert precise_refusal.value.code == "task_input_workspace_read_required"
assert (
    precise_refusal.value.safe_message
    == SAFE_MESSAGES["task_input_workspace_read_required"]
)
```

The copy regression now checks every task-input copy for snake_case identifier
tokens using `[a-z][a-z0-9]*(?:_[a-z0-9]+)+` and for every known
`task_input_*` refusal name in the provider vocabulary. On a temporary worktree
at `769c09c`, the strengthened regression failed with:

```text
E AssertionError: assert <re.Match object; span=(69, 103), match='task_input_workspace_read_required'> is None
E  +  where <re.Match object; span=(69, 103), match='task_input_workspace_read_required'> = <built-in method search of re.Pattern object at 0x7fdc9098b240>('Task input selection is required; select a committed workspace read (task_input_workspace_read_required).')
```

The temporary worktree was removed after capturing this observed RED.

The coordinator grounded the copy ruling at accepted base `3027c8b`: no
accepted provider or gateway copy used “committed”; accepted domain wording
includes “approved task input”, “bound task input”, “saved file”, and “stored
bytes”. Accordingly, only the three new entries were reworded to “saved”:
`task_input_workspace_read_ambiguous`, `task_input_workspace_read_invalid`, and
`task_input_committed_read_unavailable`. All other accepted entries, including
the gateway-derived literals, remain byte-identical; neither
`execution/gateway.py` nor `runs/task_graph.py` was changed.

The provider-hop inventory now separates step-path sites from the
single-operation-only `_require_selected_workspace_read_origin` path. In
particular, `inputs.py:1112,1118` and the removed-code classification at
`:740-747, :763-768` are not step-path sites.

### Round 5 report-only correction

Terra round 4 plus coordinator branch reading adjudicated two report-accuracy
issues: selector `requested_operation_id` raises had been listed as step-path
sites, and the dispatch mapping citation pointed to line 22 rather than line
25. Corrected the provider-hop inventory and citation above. The implementation
was already correct; this round changes no behavior, production code, or tests.
No RED is claimed.

### Round 5 verification

- `tests/test_task8_gateway_input_chain.py` with authorized endpoint:
  **16 passed, 0 skipped**.
- `tests/integration/test_task_input_authority_postgres.py` with authorized
  endpoint: **40 passed, 0 failed**.
- Accepted 13-module focused set with authorized endpoint:
  **331 passed, 0 skipped**.
- Credential-free full lane, verbatim:
  `lane total: 2 skipped, 2623 passed, in 192.2s across 8 shards`
  (0 failed).
- No production code or test files changed; Ruff/format checks were not run.
  `git diff --check` passed.

Every pytest invocation explicitly ignored
`tests/integration/test_tool_admission_postgres.py`; that fixed-database module
was never run, collected, or cleaned. PostgreSQL verification used only the
authorized endpoint through process environment and the tests' fresh
UUID-owned schemas; no database was created or dropped.

### Round 5 commit paths

The commit's `git diff --name-only HEAD^..HEAD` paths:

```text
.superpowers/sdd/2026-11-14-task-8-v5-reuse-and-input-staging/task-8E-Q4-report.md
```

### Round 4 verification (historical; pre-round-5 tree)

- `tests/test_provider_worker.py`: **57 passed** (strengthened copy regression
  and single-source regression included).
- `tests/test_workspace_task_input_flow.py` with authorized endpoint:
  **33 passed, 0 skipped**. Its credential-free run was **25 passed, 8 skipped**
  because the PostgreSQL-gated cases require the endpoint.
- `tests/test_task_graph.py` plus `tests/test_provider_worker.py`:
  **78 passed, 0 skipped**.
- `tests/test_task8_gateway_input_chain.py` with endpoint:
  **16 passed, 0 skipped**.
- `tests/integration/test_task_input_authority_postgres.py` with endpoint:
  **40 passed, 0 failed**.
- Accepted 13-module focused set with endpoint:
  **331 passed, 0 skipped**.
- `ruff check` passed. Format checks passed for `errors.py`, the entire
  workspace-flow test, and the changed ranges in `test_provider_worker.py`.
  Whole-file `ruff format --check tests/test_provider_worker.py` still reports
  pre-existing formatting; the coordinator verified the same deviation at
  `769c09c`, so unrelated ranges were not reformatted. `git diff --check`
  passed.
- Final credential-free full lane, verbatim:
  `lane total: 2 skipped, 2623 passed, in 191.5s across 8 shards`
  (0 failed; one skip each in shards 3 and 7).

Every pytest invocation explicitly ignored
`tests/integration/test_tool_admission_postgres.py`; that fixed-database module
was never run, collected, or cleaned. Endpoint runs used only the authorized
PostgreSQL URL through process environment and fresh UUID-owned test schemas;
no database was created or dropped.

### Round 4 commit paths

The commit's `git diff --name-only HEAD^..HEAD` paths:

```text
.superpowers/sdd/2026-11-14-task-8-v5-reuse-and-input-staging/task-8E-Q4-report.md
apps/api/src/openship/providers/errors.py
apps/api/tests/test_provider_worker.py
apps/api/tests/test_workspace_task_input_flow.py
```

### Round 3 verification (historical; pre-round-4 tree)

Every pytest invocation explicitly ignored
`tests/integration/test_tool_admission_postgres.py`; the fixed-database module
was never run, collected, or cleaned. PostgreSQL tests used only the authorized
endpoint with the fixtures' fresh UUID-owned schemas; no database was created
or dropped.

- Copy/single-source regressions: **2 passed, 0 skipped**.
- `tests/test_task_graph.py` plus `tests/test_provider_worker.py`:
  **78 passed, 0 skipped**.
- `tests/test_task8_gateway_input_chain.py` with endpoint:
  **16 passed, 0 skipped**.
- `tests/integration/test_task_input_authority_postgres.py` with endpoint:
  **40 passed, 0 failed**.
- Expanded focused set with endpoint (conversation graph, task graph/current
  lifecycle/state/contracts/admission/bindings, provider worker, gateway chain,
  authority PostgreSQL, execution gateway, sandbox task-input compatibility,
  sandbox tool lanes, and workspace-task-input flow):
  **421 passed, 0 skipped**.
- Ruff check passed. Ruff format checks passed for all changed Python ranges;
  whole-file format checking of `test_provider_worker.py` reports pre-existing
  formatting outside this diff. `git diff --check` passed.
- Final credential-free full lane, verbatim:
  `lane total: 2 skipped, 2623 passed, in 193.5s across 8 shards`
  (0 failed). The two skips were one each in shards 3 and 7; the prohibited
  fixed-database module was excluded and never collected.

The full lane initially exposed an existing assertion that required the
internal refusal code inside user-facing copy. It was updated in
`tests/test_workspace_task_input_flow.py` to assert the maintained
`SAFE_MESSAGES` copy instead; its targeted SQLite case passed and the final
full lane is green. This extra test path is required to land the copy correction.

### Round 3 commit paths

The single authorized commit contains exactly:

```text
.superpowers/sdd/2026-11-14-task-8-v5-reuse-and-input-staging/task-8E-Q4-report.md
apps/api/src/openship/providers/errors.py
apps/api/tests/test_provider_worker.py
apps/api/tests/test_workspace_task_input_flow.py
```

The workspace-flow assertion is included because the full lane demonstrated
that it pinned the removed token in safe copy. Coordinator-owned plan edits
remain unstaged. No gateway implementation, v6 clock, migration, or Task 12
work was included.

### Round 2 verification (historical; not round-3 verification)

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

### Round 2 commit state (historical; round 3 is uncommitted)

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

Other outstanding Task 8 limitations include staged-byte unavailability,
deployed SQLite classification, public-binding saturation, connector-credential
lookup, and the composed 8F journey. This does not claim 8E overall, 8F, or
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
