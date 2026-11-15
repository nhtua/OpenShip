# Task 8A report — PARTIAL / BLOCKED

## Status

**PARTIAL / BLOCKED.** Implemented and verified a context-based v6 task
planning/persistence/projection/verification path and retained all focused
regressions. The complete current conversation graph does not yet invoke that
path: `conversation_graph.py` still routes v6 input through its ordinary answer
node, and `SessionRuntime` does not expose a task-inference invocation or
current task context to it. Therefore this does not yet make the actual v6
conversation lifecycle use the planner, and Task 8A is not marked complete.

## Changes made

- Added frozen `TaskExecutionContext` carrying graph version, current run,
  task membership, session/epoch, pinned v6 execution snapshot, and optional
  plan revision/digest identity.
- Refactored task state reads and mutations to accept/validate that context.
  For v6, state resolves a task through `TaskRunBinding` (or the origin run
  for initial planning), validates session ownership/epoch, pinned execution
  snapshot, task scope/initiator, current membership, and plan identity.
  V6 run-ID-only plan/progress reads refuse rather than silently falling back
  to origin-run ownership. V5 task graph behavior remains unchanged.
- Updated attempt/call/verification state helpers to record against task
  membership while retaining current-run operation scope and committed
  operation/artifact evidence. Added run identity to current call-binding
  records so logical call IDs remain run-local within a task.
- Reused inference `_plan_of` reference rebuilding and backend verification;
  v6 plan step counts are checked against the admitted `max_plan_steps`.
  Removed hard-coded eight-step ceilings from task plan/progress/public event
  summaries, plus the corresponding eight-entry repair map and 16/24-entry
  progress collections that prevented larger admitted task allowances.
- Added `tests/test_task_current_lifecycle.py`: real plan-draft validation,
  initial persistence, successor membership after the origin run is terminal,
  fresh context reload/step selection, current-run call/result recording,
  backend verification of missing output, foreign membership refusal,
  invalid capability/profile refusal, and admitted 9-step versus 8-step
  allowance enforcement.
- Rewrote no historical serialization frameworks and did not alter the v6
  feature gate, clocks/accounting, migration/schema, or coordinator plan/specs.

### Historical test coverage

- The earlier implementation removed `test_v5_attempt_limit_still_holds`,
  which was incorrect because the v5 graph and database ordinal constraint
  remain registered. It has been restored in
  `tests/test_task_run_bindings.py`; current v6 attempt limits now require
  validated cycle authority rather than inheriting the v5 ceiling.

## Verification

From `apps/api`:

- RED: `uv run pytest -q tests/test_task_current_lifecycle.py`
  - Initially failed during collection because the production
    `task_context` module did not exist (expected missing implementation).
  - During development, test failures exposed missing current projection
    fields, run-local call-binding UUID decoding, and event step ceilings;
    each was corrected.
- Final focused regressions:
  `uv run pytest -q tests/test_task_current_lifecycle.py tests/test_task_contracts.py tests/test_task_v6_contracts.py tests/test_task_state.py tests/test_task_graph.py tests/test_task_run_bindings.py`
  - **93 passed**, one existing SQLAlchemy `MovedIn20Warning` from
    `src/openship/auth/models.py:7`.
- Final Ruff:
  `uv run ruff check src/openship/events/schemas.py src/openship/runs/tasks/contracts.py src/openship/runs/tasks/inference.py src/openship/runs/tasks/projections.py src/openship/runs/tasks/recovery.py src/openship/runs/tasks/state.py src/openship/runs/tasks/task_context.py src/openship/runs/tasks/verification.py tests/test_task_current_lifecycle.py tests/test_task_run_bindings.py`
  - **All checks passed.**
- Final format check:
  `uv run ruff format --check src/openship/events/schemas.py src/openship/runs/tasks/contracts.py src/openship/runs/tasks/inference.py src/openship/runs/tasks/projections.py src/openship/runs/tasks/recovery.py src/openship/runs/tasks/state.py src/openship/runs/tasks/task_context.py src/openship/runs/tasks/verification.py tests/test_task_current_lifecycle.py tests/test_task_run_bindings.py`
  - **10 files already formatted.**
- `git diff --check` passed.
- Normal commit-hook attempt initially failed only three legacy prompt-contract
  fixtures whose lightweight v5 `SimpleNamespace` omitted `task_limits`.
  Root cause was the new limit lookup assuming all v5-shaped test executions
  carried that optional attribute. The v5 inference path now defaults to its
  historical eight-step limit when absent; v6 continues to use its admitted
  episode allowance.
- Re-run of the full hook unit lane:
  `uv run pytest -q -m 'not postgres and not provider_live and not full_stack and not jetstream'`
  - **2463 passed, 1 skipped, 207 deselected**, 98 existing warnings, in
    1022.43 seconds.
- The normal commit hook’s `API Ruff Lint` passed on the first attempt. Its
  complete API unit lane passed after the v5 fallback correction above.

No PostgreSQL, live/paid provider, production database, hazardous fixed-name
integration test, push, merge, or deployment was used.

## Residual gap / blocker

The new state path is exercised through the actual inference draft validator,
database plan persistence, task-run membership, step selector, operation
recording, and backend verifier, not manually fabricated validated plan rows.
However, graph version 6 still runs `conversation_graph.py`'s ordinary answer
path and `SessionRuntime` lacks the task inference dependencies/authority
context needed to invoke the reused task graph. Existing `task_graph.py` is
still registered for graph 5 and its callers still use the run-ID APIs. Wiring
the actual v6 session graph into the refactored lifecycle (and then ensuring
its continuation/decision flow reaches the same task identity) remains
necessary before calling this a complete current lifecycle. The feature gate
remains disabled.

The prior blocked issue about run semantics is resolved and was not reopened:
one persistent conversation session across bounded runs, with task authority
from task membership; no terminal-run reopening or run-record migration.

## Fix round 1/5 — reviewer findings

### Changes in this round

- Recovery now resolves v6 tasks using validated current-run membership and
  locates operations by the pair `(run_id, logical_call_id)`. Settled attempt
  identity and recovery targeting are run-local, so a successor binding cannot
  resolve to an origin-run operation with the same logical call ID.
- V6 call/attempt writes require an active cycle row matching the immutable
  context's cycle identity, ordinal, allowance and grant. Attempts persist
  graph version and cycle identity. The hard-coded v6 ceiling of three was
  removed; missing cycle authority refuses explicitly. The v5 1–3 bound and
  its database constraint/test remain intact.
- Task progress, verification and disposition events now use the current
  claimed run identity. Public summaries requested through a successor run
  resolve the member task and report that successor run ID.
- State mutations refresh and lock the conversation session with
  `populate_existing()` before validating its owner/epoch, following the
  conversation/project → session → run/job → task order. A stale identity-map
  session-owner regression now refuses.
- Passing verification snapshots artifact/result identities and reads stored
  bytes before taking authority row locks; it then re-reads and revalidates
  those identities under the short mutation lock scope. The validated task
  context is passed to both result-only evidence lookups.
- The removed v5 attempt-limit regression was restored. The successor test now
  covers recovery, successful committed result-only evidence, successor
  summaries/events, and real separately-created foreign task membership.

### RED/GREEN evidence

Commands below ran from `apps/api`.

- Cycle-authority RED:
  `uv run pytest -q tests/test_task_current_lifecycle.py::test_v6_attempt_above_three_requires_and_records_a_validated_cycle`
  initially failed because the v6 mutator did not yet enforce a validated
  cycle. GREEN after implementation: **1 passed**; it also verifies a valid
  cycle can record ordinal 4 with graph version 6 and cycle identity.
- Session-refresh RED:
  `uv run pytest -q tests/test_task_current_lifecycle.py::test_v6_mutation_refreshes_session_owner_before_accepting_authority`
  initially failed while stale session state was accepted. GREEN after
  refreshing/locking the session: **1 passed**.
- Successor recovery/evidence RED:
  `uv run pytest -q tests/test_task_current_lifecycle.py::test_admitted_plan_persists_and_reloads_for_successor_membership`
  exposed incorrect run-local matching / result-only evidence context during
  development. GREEN after recovery and verifier changes: **1 passed**.
- Final focused regressions:
  `uv run pytest -q tests/test_conversation_graph.py tests/test_task_current_lifecycle.py tests/test_task_verification.py tests/test_task_recovery.py tests/test_task_run_bindings.py tests/test_task_state.py tests/test_task_graph.py`
  — **113 passed**, one existing SQLAlchemy deprecation warning.
- Ruff:
  `uv run ruff check src/openship/runs/tasks/contracts.py src/openship/runs/tasks/projections.py src/openship/runs/tasks/recovery.py src/openship/runs/tasks/state.py src/openship/runs/tasks/task_context.py src/openship/runs/tasks/verification.py tests/test_task_current_lifecycle.py tests/test_task_run_bindings.py`
  — **All checks passed.**
- Format:
  `uv run ruff format --check src/openship/runs/tasks/contracts.py src/openship/runs/tasks/projections.py src/openship/runs/tasks/recovery.py src/openship/runs/tasks/state.py src/openship/runs/tasks/task_context.py src/openship/runs/tasks/verification.py tests/test_task_current_lifecycle.py`
  — **7 files already formatted.**

### Files changed in this round

`apps/api/src/openship/runs/tasks/contracts.py`,
`projections.py`, `recovery.py`, `state.py`, `task_context.py`,
`verification.py`, `apps/api/tests/test_task_current_lifecycle.py`, and
`apps/api/tests/test_task_run_bindings.py`.

### Residual gaps

- The actual v6 `conversation_graph.py` / `SessionRuntime` still invokes the
  ordinary answer path; the task lifecycle helpers are not wired into the
  production v6 conversation path. The existing task graph is v5-specific
  (`ExecutionConfigV5`, run-local callers and graph-version checks), while the
  v6 session runtime only supplies answer/publish clients. Integrating it
  safely requires adapting the task graph invocation/continuation contract to
  the current session runtime, not merely dispatching the existing v5 graph.
  This round does not claim Task 8A complete.
- PostgreSQL lock-contention qualification remains Task 8E scope and was not
  run. Session refresh and lock ordering are covered locally, not by a
  PostgreSQL contention test.
- No full API lane was run in this fix round. No PostgreSQL, live/paid call,
  production database, hazardous fixed-name integration test, push, merge, or
  deployment was used.
