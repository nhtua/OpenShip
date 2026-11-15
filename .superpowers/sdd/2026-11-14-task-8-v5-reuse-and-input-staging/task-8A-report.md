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

## Fix round 3/5 — scoped re-review findings

### Changes in this round

- V6 task-state writes now execute in a separate SQLAlchemy session bound to
  the same engine/connection pool, so helper commits cannot commit unrelated
  pending work in the caller's session. Exceptions roll back the owned
  transaction. V5 retains caller-owned transaction behavior.
- The production result path now supplies its tool transcript append as an
  explicit transaction effect to `record_attempt_result`, making transcript
  plus attempt persistence one owned atomic mutation. V6 transcripts are
  accepted by the existing transcript persistence service.
- V6 plan waits carry current task context. Decision routes resolve context
  through task membership; decision application accepts that context, decodes
  v6 execution pins, resolves successor task membership, and validates recovery
  operation/attempt records across member runs.
- Step selection adapts the admitted v6 execution limits and the active
  initial-cycle allowance, rather than applying the old default TaskLimits or
  a fixed two-repair ceiling. Repair-cycle totals remain bounded by the pinned
  execution generation-attempt ceiling. The experimental `v6_clock.py` remains
  untouched and unwired.
- Recovery eligibility now decodes v6 pins and validates the active initial
  cycle allowance; unavailable or noninitial grant authority remains
  fail-closed.
- The successor lifecycle test now checks pending-step selection after opening
  a fresh session. Added focused tests for an operator-configured five-attempt
  initial cycle, v6 plan wait/decision resolution, and rollback of transcript
  plus attempt after an injected exception.

### RED/GREEN evidence

Commands below ran from `apps/api`.

- Owned mutation isolation RED:
  `uv run pytest -q tests/test_task_current_lifecycle.py::test_plan_mutation_commits_before_return_and_survives_caller_rollback`
  failed because the caller's unrelated uncommitted project edit was committed
  by the task helper. GREEN after isolated mutation ownership: **1 passed**;
  the plan survives caller rollback while the unrelated edit does not.
- Configured selection RED:
  `uv run pytest -q tests/test_task_current_lifecycle.py::test_v6_selector_uses_configured_initial_cycle_repair_allowance`
  failed with the fixed two-repair cap. GREEN after deriving selection limits
  from the initial-cycle authority: **1 passed**; configured total attempts 5
  permits the additional repair.
- V6 wait/decision RED:
  `uv run pytest -q tests/test_task_current_lifecycle.py::test_v6_plan_wait_resolves_from_current_task_membership`
  failed because the v6 task had no run-local task row for the wait path.
  GREEN after supplying and resolving task context: **1 passed**.
- Atomic transcript/attempt RED:
  `uv run pytest -q tests/test_task_current_lifecycle.py::test_v6_transcript_and_attempt_rollback_as_one_owned_mutation`
  first exposed that v6 was rejected by transcript persistence; after enabling
  v6 it failed on the injected post-transcript exception as expected. GREEN
  with explicit transaction effect and rollback: **1 passed**.
- Fresh-session selection assertion is included in
  `test_admitted_plan_persists_and_reloads_for_successor_membership`.
- Final focused suite:
  `uv run pytest -q tests/test_task_current_lifecycle.py tests/test_task_decisions.py tests/test_task_recovery.py tests/test_task_graph.py tests/test_conversation_graph.py -x`
  — **111 passed**, one existing SQLAlchemy deprecation warning.
- The normal commit-hook API lane completed all four shards: **2019 passed,
  1 skipped, 1 failed**. The sole failure was the legacy counter contract
  expecting three repairs to be rejected. Since v6's admitted allowance can
  exceed two repairs, the contract regression now verifies 23 is accepted and
  24 is rejected:
  `uv run pytest -q tests/test_task_contracts.py::test_progress_binds_pending_decision_to_revision_and_counters`
  — **1 passed** after that adjustment. The subsequent normal commit-hook
  rerun completed with `API Unit Tests` passing.
- Ruff check on all touched API source/test files — **all checks passed**.
- PostgreSQL contention was not exercised. Static review of touched verification
  paths confirms artifact bytes are snapshotted before authority locks and
  artifact identity is revalidated under the mutation lock; no artifact byte
  read was added while authority locks are held.

### Residual gaps

- REQUIRED composed v6 worker/session/database integration coverage is still
  missing. The tests cover the graph handoff and durable lifecycle helpers,
  but do not yet enable the planning-v2 gate inside an isolated test and drive
  the real production dispatcher through planning, persistence, selection,
  wait/resume, operation recording, and successful committed-evidence
  verification followed by fresh-session reload. Task 8A remains **PARTIAL**.
- Wait/decision coverage in this round exercises a v6 initial task context;
  successor-run recovery lookups are adapted to task membership, but a
  successor-run wait/resume integration test remains part of the composed
  worker-path gap.
- PostgreSQL contention qualification remains open in Task 8E. The prohibited
  `tests/integration/test_tool_admission_postgres.py` was not run or cleaned.
- No live/paid calls, production database, push, merge, or deployment.

## Fix round 4 — F5 composed integration test (BLOCKED AT THAT ROUND)

### Status and obstacle

**BLOCKED at round four; superseded by round five below.** At that point I did
not add a test or change runtime code. The maintained worker path's v6 checkpointer is not available against
the repository's normal SQLite test database: `Worker._v6_saver_context`
requires the production `GuardedPostgresSaver` unless a checkpointer is
explicitly injected, and the injected saver is documented in that method as
a fixture. The existing unit fixture supplies SQLite, while `TEST_POSTGRES_URL`
is unset in this environment. The PostgreSQL v6 saver uses a separate psycopg
connection and `GuardedPostgresSaver` checks/updates session ownership through
PostgreSQL SQL, so simply injecting `InMemorySaver` would bypass the guarded
publication/checkpoint boundary the requested worker integration is meant to
exercise. I stopped rather than produce a test that claims the guarded
production path while substituting that boundary.

### TDD and verification

- Environment probe (from `apps/api`):
  `if [ -n "$TEST_POSTGRES_URL" ]; then echo TEST_POSTGRES_URL=set; else echo TEST_POSTGRES_URL=unset; fi`
  — `TEST_POSTGRES_URL=unset`.
- No RED test was written or run, no GREEN test was run, no Ruff command or
  normal commit hooks were run, and no commit was created. Thus the required
  TDD evidence and F5 acceptance are outstanding.
- The existing dispatcher enforcement was not altered; its production gate
  remains `planning_v2_enabled == False` by default. `runs/tasks/v6_clock.py`
  remains untouched and unwired.
- PostgreSQL contention qualification remains open in Task 8E. The prohibited
  `tests/integration/test_tool_admission_postgres.py` was not run.

### Needed at that point

Provide an authorized disposable PostgreSQL test endpoint (and permission to
run a new uniquely-schema-scoped integration test against it), or coordinate a
test harness that exercises `GuardedPostgresSaver` without replacing its
authorization/publication behavior. The composed gated worker/session/database
journey, including decision resume, committed-evidence success, and fresh
session reload, remains required.

## Fix round 5 — F5 composed integration test (IMPLEMENTED)

### Deliverable

Added `apps/api/tests/integration/test_v6_composed_worker_postgres.py`. The test
creates and cleans up only a UUID-suffixed owned schema on the authorized
`TEST_POSTGRES_URL`, runs migrations in that schema, and executes the maintained
production dispatcher/worker with `planning_v2_enabled` overridden only for
the test. It uses the real `GuardedPostgresSaver`, session ownership, operation
admission/publication, and database task ledger. Only model and HTTP provider
transports are synthetic; the search operation uses an initialized temporary
local artifact store and the operation's committed JSON result as evidence.

The assertion path includes initial validated plan persistence and step
selection, a durable plan-confirmation wait and decision resume, a successful
search operation, step verification, and a fresh SQLAlchemy session asserting
the same plan plus the completed projection, selected/succeeded step, and
recorded successful verification verdict. The test also checks the committed
operation result and independently verifies the verdict against persisted
operation evidence.

### TDD evidence

- RED command (from `apps/api`):
  `TEST_POSTGRES_URL='<authorized-disposable-postgres-url>' uv run pytest -q tests/integration/test_v6_composed_worker_postgres.py::test_v6_inbox_admission_pins_worker_execution -x`
  — **1 failed**; the resumed worker ended with `tool_limit_exceeded` before
  dispatching the planned step. Subsequent runs exposed the corresponding
  v6-specific authorization omissions (`unsupported_capability`) and the
  missing temporary artifact-store identity in the integration setup.
- GREEN command (same working directory and authorized endpoint):
  `TEST_POSTGRES_URL='<authorized-disposable-postgres-url>' uv run pytest -q tests/integration/test_v6_composed_worker_postgres.py::test_v6_inbox_admission_pins_worker_execution -x`
  — **1 passed, 1 existing SQLAlchemy deprecation warning** (6.67s).
- Related regression command:
  `uv run pytest -q tests/test_task_budgets.py tests/execution/test_gateway.py`
  — **28 passed, 1 existing SQLAlchemy deprecation warning** (16.24s).
- Ruff:
  `uv run ruff check src/openship/runs/sessions/admission.py src/openship/runs/worker.py src/openship/runs/budget.py src/openship/execution/admission.py src/openship/execution/gateway.py tests/integration/test_v6_composed_worker_postgres.py`
  — passed. `git diff --check` — passed.

### Runtime defects fixed and remaining scope

- V6 task admission now pins the current server-resolved model/capability
  snapshot, task limits, and a loop budget consistent with those bounded task
  ceilings, retaining the existing resolved deadline.
- Durable model/tool budget admission and operation admission/publication now
  accept graph version 6; existing live-claim, pinned-capability, and evidence
  checks remain in force.
- The worker recognizes only the narrow case where the matching task wait and
  open decision are already durable after the fenced checkpoint write is
  rejected. It does not continue writing under a released fence.
- Production `planning_v2_enabled` default remains `False`; the dispatcher
  gate is unchanged. `runs/tasks/v6_clock.py` remains untouched and unwired.
  No Task 12 allowance/grant integration was added.
- PostgreSQL contention qualification beyond this composed lifecycle test
  remains open under Task 8E. The prohibited
  `tests/integration/test_tool_admission_postgres.py` was not run.
- Commit `6301fe8` (`test: cover composed v6 worker lifecycle`) contains only
  the five implementation files and the new integration test. The report and
  all coordinator-owned/pre-existing changes remain unstaged.
- Normal commit-hook retry completed: API Ruff Lint **Passed**, API Unit Tests
  **Passed**, and staged Rayloc secret scan **Passed**. Web hooks were skipped
  because no web files were staged. The initial hook attempt reached the
  command timeout during API Unit Tests; the retry used a longer timeout and
  completed successfully.
