# Task 8A report — PARTIAL

## Status

**PARTIAL.** The v6 graph now hands task turns to the reused task graph through
`SessionRuntime`, and the worker supplies the v6 task invocation dependencies.
The feature gate remains disabled. The lifecycle and reviewer regressions
below pass in focused tests, but a production-shaped worker-to-durable-task
end-to-end test has not yet been added; Task 8A is not marked complete.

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
- Reused inference assessment/planning and backend verification through the
  v6 session runtime's task-turn hook;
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

## Residual gap

The v6 session graph now invokes the reused task graph; its state lookups and
mutations carry the current task context. The regression for this handoff uses
a fake task-turn callback, not a production-shaped worker/session/database
journey that proves plan, tool call, persisted result, and verification all
occur through the composed v6 graph. That end-to-end proof remains necessary
before calling the lifecycle complete. The feature gate remains disabled.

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

## Fix round 2/5 — scoped re-review findings

### Changes in this round

- Recovery searches unsettled operations by `(run_id, logical_call_id)` across
  the current task's member bindings, validates the operation's originating
  run/scope, and resolves the attempt/artifact against that originating run.
- Added operator setting `planning_v2_total_attempts_per_cycle` (default 3).
  Initial cycle creation is server-owned and pins that configured allowance.
  V6 mutations reject over-bound cycles, fabricated initial grant IDs, and all
  non-initial cycles while validated grant persistence is unavailable, with
  explicit refusal codes.
- For graph v6, `save_plan`, `record_task_call`, `record_attempt_result`, and
  `record_verification` now commit their authority mutation before returning.
  The same helpers retain caller-owned commits for v5, preserving its existing
  rollback contract. Read-only state helpers remain non-committing. Decision
  and recovery helpers remain caller-committed because their durable
  wait/command records are committed with their existing event/run-status
  transaction; they were not restructured in this round.
- Result-only verification snapshots the referenced artifact's scope,
  readiness, and identity alongside the byte read, then locks and revalidates
  that identity before recording a verdict. The byte read stays outside the
  authority-lock section.
- `conversation_graph.py` now invokes the reused task graph through
  `SessionRuntime`; the worker provides the task graph's model, budget,
  authority, and gateway dependencies. The graph's existing v6 dispatch gate
  still refuses execution while `planning_v2_enabled` is false.
- The successor lifecycle regression now commits and reloads in a separate
  session. The no-cross-task regression continues to use distinct task rows.

### RED/GREEN evidence

Commands below ran from `apps/api`.

- Cross-run recovery RED:
  `uv run pytest -q tests/test_task_current_lifecycle.py::test_admitted_plan_persists_and_reloads_for_successor_membership`
  failed while the successor could not reconcile the origin-run unsettled
  operation. GREEN after member-run search: **1 passed**.
- Cycle authority RED:
  `uv run pytest -q tests/test_task_current_lifecycle.py::test_v6_attempt_above_three_requires_and_records_a_validated_cycle`
  failed when the fabricated cycle was accepted. GREEN after server-owned
  initial-cycle creation and bound/grant refusal checks: **1 passed**.
- Mutation transaction RED:
  `uv run pytest -q tests/test_task_current_lifecycle.py::test_plan_mutation_commits_before_return_and_survives_caller_rollback`
  failed because the caller rollback discarded the plan. GREEN after the helper
  took ownership of its transaction: **1 passed**.
- Referenced-artifact race RED:
  `uv run pytest -q tests/test_task_verification.py::test_result_only_referenced_artifact_is_revalidated_after_byte_snapshot`
  failed when readiness changed after the evidence snapshot. GREEN after
  identity/readiness revalidation: **1 passed**.
- V6 task-turn handoff RED:
  `uv run pytest -q tests/test_conversation_graph.py::test_v6_task_turn_uses_runtime_task_lifecycle`
  failed because the graph used the ordinary answer callback. GREEN after
  `SessionRuntime` task-turn invocation: **1 passed**. This test does not
  replace the missing composed worker-to-database end-to-end test.
- Focused final suite:
  `uv run pytest -q tests/test_task_current_lifecycle.py tests/test_task_verification.py tests/test_conversation_graph.py tests/test_task_graph.py tests/test_task_budgets.py`
  — **55 passed**, one existing SQLAlchemy deprecation warning.
- Ruff:
  `uv run ruff check src/openship/runs/budget.py src/openship/runs/conversation_graph.py src/openship/runs/sessions/runtime.py src/openship/runs/task_graph.py src/openship/runs/tasks/clock.py src/openship/runs/tasks/recovery.py src/openship/runs/tasks/state.py src/openship/runs/tasks/v6_state.py src/openship/runs/worker.py tests/test_conversation_graph.py tests/test_task_current_lifecycle.py tests/test_task_graph.py tests/test_task_verification.py`
  — all checks passed.
- `git diff --check` passed.

The initial normal commit-hook API lane reported three regressions:
`confirmed_recovery_choice` still used the former unsettled-operation helper
signature; a cycle-unit test still accepted a fabricated noninitial grant; and
the new transaction helper had changed v5 rollback semantics. After correcting
those, each focused regression passed:

- `uv run pytest -q tests/test_task_recovery.py::test_repeat_creates_new_attempt_without_replaying_completed_steps`
  — **1 passed**.
- `uv run pytest -q tests/test_task_run_bindings.py::test_v6_attempt_four_requires_new_cycle`
  — **1 passed**; fabricated noninitial grants are now refused.
- `uv run pytest -q tests/test_task_state.py::test_plan_state_rolls_back_with_its_public_event`
  — **1 passed**; v5 remains caller-committed.
- The normal commit-hook API test lane then passed in all four shards, along
  with API Ruff and the staged-secret scan. Its configured pytest marker
  excludes PostgreSQL, live-provider, full-stack, and JetStream tests.

### Residual gaps

- Add and run a composed v6 worker/session/database integration test that
  demonstrates planning, persistence, step selection, and verification through
  the production runtime path. Feature gate remains disabled.
- PostgreSQL lock-contention qualification remains Task 8E scope and was not
  run. No PostgreSQL, live/paid call, production database, prohibited fixed-name
  integration test, push, merge, or deployment was used.
