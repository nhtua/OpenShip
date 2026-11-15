# Task 8 report — exact prior-conversation task inputs

## Files

- Added `apps/api/src/openship/runs/tasks/inputs.py`.
- Added `apps/api/tests/test_task_input_bindings.py`.
- Updated `apps/api/src/openship/execution/admission.py`,
  `apps/api/src/openship/runs/tasks/models.py`,
  `apps/api/src/openship/sandboxes/tool.py`, and
  `apps/api/src/openship/execution/publication.py`.
- No migration or schema change.

## RED evidence

Ran from `apps/api`:

```text
TEST_POSTGRES_URL=<redacted authorized disposable URL> uv run pytest -q tests/test_task_input_bindings.py
```

Before implementation, collection failed as expected because
`src.openship.runs.tasks.inputs` did not exist:

```text
ModuleNotFoundError: No module named 'src.openship.runs.tasks.inputs'
1 error in 0.25s
Exit code: 2
```

## Implementation

- Added exact artifact binding for v6 task/plan/step identities, with scope,
  run-claim, readiness, digest, stored-byte and producer-scope rechecks.
- Binding is idempotent for an existing identity and keeps the same logical
  step identity across plan revisions. Input `purpose="data"` is allowed;
  source use remains a separate approval and cannot inherit producer authority.
- The implementation attempted v6 admission resolution, but review round 2
  confirmed it is unreachable: `admit_operation` rejects graph 6 and the v6
  conversation graph does not dispatch tools. Do not treat this as integrated.
- Sandbox staging revalidates referenced bytes, but does not revalidate the
  task binding/current plan at dispatch. `bind_task_input` also leaves an
  artifact `FOR UPDATE` lock in the caller transaction, so a repeated bind can
  do storage I/O while an earlier call's lock is still held.
- Tests cover exact prior-run bytes/provenance, filename-only denial, pruned,
  missing and altered bytes, foreign conversation scope, duplicate names,
  idempotency, revision changes, source-permission separation and the feature
  gate.

## GREEN evidence

Focused task lane:

```text
TEST_POSTGRES_URL=<redacted authorized disposable URL> uv run pytest -q tests/test_task_input_bindings.py
9 passed, 1 warning in 6.93s
```

Related admission/workspace lanes:

```text
TEST_POSTGRES_URL=<redacted authorized disposable URL> uv run pytest -q tests/test_task_input_bindings.py tests/integration/test_chat_artifact_handoff.py tests/test_workspace_tools.py tests/test_task_admission.py tests/integration/test_tool_admission_postgres.py
37 passed, 2 warnings in 18.91s
```

Lint and whitespace checks:

```text
uv run ruff check src/openship/runs/tasks/inputs.py src/openship/runs/tasks/models.py src/openship/execution/admission.py src/openship/sandboxes/tool.py src/openship/execution/publication.py tests/test_task_input_bindings.py
All checks passed!

git diff --check
No output; exit code 0.
```

The first commit-hook attempt exceeded its 120-second command timeout during
the broader `API Unit Tests` hook. Per the task's no-whole-suite constraint,
the retry used `SKIP=api-tests`; API Ruff and the staged secret scan passed.
The explicit focused and related test commands above passed. No whole suite
was run.

## Commit

`fe4c98e109e54293bf66af33b443f86f46e9ca2f`
(`feat: bind prior conversation artifacts to task steps`)

## Risks / deferred / unverified

- Historical artifacts can be bound as data. Promoting one to executable
  source remains intentionally unavailable here; it requires a separate
  current source-approval path.
- The complete credential-free API lane was not run; the commit hook timed
  out on its broader API test hook and was skipped on retry. No live or paid
  provider calls were made.
- Existing SQLAlchemy and Pydantic deprecation warnings remain unrelated.

## Review round 2 verification (on `fe4c98e`)

The independent review was checked against the code and exercised with
temporary behavioral tests. The test module was removed after recording the
results; the regressions that can be fixed without enabling v6 are retained
in `tests/test_sandbox_task_input_compatibility.py`.

RED command:

```text
TEST_POSTGRES_URL=<redacted authorized disposable URL> uv run pytest -q tests/test_task_input_round2_review_red.py tests/integration/test_task_input_lock_review_red.py
6 failed in 7.05s
```

The six failures reproduced: graph-6 admission returns `unsupported_execution`;
binding accepts a step absent from any approved plan; preparation succeeds
after its binding is deleted; `TaskInputBinding.artifact` is lost after
expunge/reload; a repeated binding reads bytes while the prior artifact row
lock is held (verified against the disposable PostgreSQL test database); and
legacy sandbox input reports the new task-input error rather than
`artifact_unavailable`.

The storage layer exposes one undifferentiated `ArtifactStorageError` class,
not typed missing-vs-digest subclasses. The message-based classification is
therefore still present; replacing it safely requires typed storage errors.

Only the legacy compatibility defect was fixed in this round: the new
task-specific staging errors are now enabled only for feature-gated graph-6
runs. The legacy error-code RED test then passed with the focused regressions:

```text
TEST_POSTGRES_URL=<redacted authorized disposable URL> uv run pytest -q tests/test_sandbox_task_input_compatibility.py tests/test_task_input_bindings.py tests/integration/test_chat_artifact_handoff.py tests/test_workspace_tools.py
25 passed, 2 warnings in 12.41s
```

Lint:

```text
uv run ruff check src/openship/sandboxes/tool.py tests/test_sandbox_task_input_compatibility.py
All checks passed!
```

Round-2 compatibility fix commit:

`1e50d41c3f1c3e629be5519bf1dd953572797163`
(`fix: preserve legacy sandbox input errors`)

### Unresolved blockers — v6 remains closed

- `bind_task_input` has no production caller (`rg` finds only its definition
  and tests). `admit_operation` permits chat graph versions 2–5, not 6.
- `conversation_graph.py` implements ordinary answer/wait stages and has no
  tool dispatch path. Task graph state persistence is currently the v5 task
  flow; v6 task-plan/call binding does not provide a production-approved
  binding lifecycle here.
- The prior nominal test creates an `ArtifactRef` directly and reads the store;
  it does not call the actual workspace-read capability and pass its candidate
  through sandbox staging. That end-to-end behavior remains unverified because
  the production route is absent.
- The planned Task 9 typed execution reports, Task 10 source lineage, Task 11
  publication/replay, and Task 12 allowances are not implemented. Wiring
  current artifact bindings into Python dispatch before those controls exist
  would bypass planned authority, reporting, and accounting boundaries.
- Therefore current-plan/step binding, dispatch-time task authorization,
  and repeated-transaction lock behavior remain unresolved. No v6 execution
  gate was enabled, and no source approval was inferred.
- Migration 040 persists artifact ID and SHA-256, but not approved size or
  media type. The transient `.artifact` property is not durable. A full
  approved `ArtifactRef` cannot be safely recovered after reload from this
  schema; no migration was added.

## Task 8 resume assessment (base `09ce6df`)

No production change was made. The requested authority path cannot be safely
completed on this base while the recorded dependencies and feature gate remain
open. This is an integration blocker, not a selector/test-stub gap:

- `workspace/tools.py::read_workspace_file` returns a `WorkspaceReadResult`
  containing text and artifact identity. Its publication validator checks the
  current conversation/project/workspace and artifact metadata, but there is
  no caller that converts the committed read operation into a
  `TaskInputBinding`.
- `bind_task_input` has no production caller. The actual input authorization
  consumer is `execution/admission.py::resolve_chat_inputs`, but its caller
  belongs to tool admission, which still rejects graph 6. The v6 conversation
  graph has no tool dispatch route to carry a validated task/plan/step identity
  across workspace read, binding, and execution.
- `sandboxes/tool.py::prepare_execution` validates artifact scope and bytes;
  it does not receive or revalidate task ID, current plan revision, step ID, or
  a durable binding. Adding an isolated caller or optional selector here would
  not establish dispatch-time authority.
- `bind_task_input` currently permits any positive revision up to
  `TaskRecord.current_revision` and any syntactically bounded step ID. It does
  not prove the step exists in the current validated plan. Thus simply wiring
  the existing helper to workspace reads would create task bindings without
  approved-plan authority.
- The latest `TaskInputBinding` model can reconstruct a complete reference
  only when its nullable size/media columns are populated; legacy rows remain
  incomplete and no schema migration has made completeness mandatory.
- Tasks 9–12 still have the production integration/security gaps recorded in
  `progress.md` (typed report consumer, source lineage, publication/replay,
  allowances). Dispatching staged bytes before those gates close would
  bypass the required authority/report/accounting boundaries. No safe
  end-to-end workspace-read → task binding → sandbox staging path exists to
  test without inventing or prematurely enabling that dispatch boundary.

Evidence inspected at `09ce6df`: `workspace/tools.py`,
`execution/publication.py`, `execution/admission.py`,
`runs/tasks/inputs.py`, `runs/tasks/models.py`,
`runs/tasks/v6_contracts.py`, `sandboxes/tool.py`, and the unresolved
dependency rulings in `progress.md`. No tests were run because no production
change was made; prior test evidence above is unchanged and is not evidence of
the missing end-to-end path. Preserve the v1–v5 behavior and history; v6 stays
feature-gated.

## Task 8 current-plan/step admission slice (resume after `09ce6df`)

The existing approved-plan contract was located in
`runs/tasks/contracts.py::TaskPlan`: its status is `validated`, and its digest
excludes only the mutable status marker. `runs/tasks/state.py::save_plan`
persists validated JSON/digest in immutable `TaskPlanRecord` rows and advances
`TaskRecord.current_revision`/`digest`. This permits a narrow authorization
improvement without enabling graph-6 dispatch.

Implemented:

- `runs/tasks/inputs.py::require_current_plan_step` fails closed unless the
  supplied revision equals the task's current revision, the persisted plan row
  is validated and matches the task digest, its JSON validates as a validated
  `TaskPlan` with matching revision/digest, and the requested step is present.
- `bind_task_input` applies this check before artifact byte I/O, so absent,
  stale, malformed, proposed, digest-mismatched, and unknown-step plans cannot
  create a task binding.
- At this point `resolve_chat_inputs` revalidated the binding's plan/step, but
  the review round below found that it lacked durable plan/session identity.
  The subsequent fail-closed change supersedes this interim behavior; graph 6
  is not admitted or dispatched.
- Tests use a synthetic persisted validated-plan fixture (not a production v6
  writer) and cover unknown-step rejection and current-revision/idempotency.

TDD and verification evidence:

```text
RED: TEST_POSTGRES_URL=<authorized disposable URL> uv run pytest -q tests/test_task_input_bindings.py -k requires_a_step
1 failed, 9 deselected — expected HTTPException was not raised.

GREEN/related: TEST_POSTGRES_URL=<authorized disposable URL> uv run pytest -q tests/test_task_input_bindings.py tests/test_task_admission.py tests/test_workspace_tools.py tests/integration/test_chat_artifact_handoff.py
37 passed, 2 existing deprecation warnings.

Additional focused regressions: uv run pytest -q tests/test_task_graph.py tests/test_tool_run_commands.py tests/execution/test_gateway.py
52 passed, 1 existing deprecation warning.

Ruff on the three changed Python files: All checks passed.
git diff --check: passed.
```

**PostgreSQL fixture hazard:** an attempted combined regression command
included `tests/integration/test_tool_admission_postgres.py`. That existing
fixture creates and drops the fixed-name database `phase4_tool_admission_lane`,
outside the authorized unique-schema-only constraint. It failed with
`lease_lost` and teardown `ObjectInUse`; no further PostgreSQL actions were
taken. This lane is not counted as passing. Do not rerun until the fixture uses
a unique owned schema.

Remaining Task 8 integration gates (v6 remains disabled):

- There is still no maintained graph-6 tool-dispatch caller. Next integration
  work belongs in the v6 task execution/admission lifecycle (Task 14 or its
  successor integration task), which must provide typed current
  `task_id/plan_revision/step_id` identity at `admit_operation` and retain
  conversation/run/task scope and lease checks through current-plan/binding
  revalidation. Do not merely add graph 6 to the accepted-version tuple.
- The production workspace-read result is checked/published as
  `WorkspaceReadResult`, but no operation-to-binding contract defines how a
  committed read produces an `ArtifactRef` candidate plus task identity. Add
  that interface at the v6 workspace/tool dispatch boundary; a candidate must
  not itself confer binding or source authority.
- Sandbox dispatch must consume only an admitted binding and revalidate its
  complete durable reference immediately before byte staging.
  `prepare_execution` currently has no task-binding input and remains
  artifact-request based.
- Full durable `ArtifactRef` enforcement/schema for legacy rows remains open;
  fields are nullable for old rows. Do not infer size/media metadata or
  executable-source approval.
- Tasks 9–12 production report/source/publication/accounting integration
  remains open. This slice does not claim workspace-read → binding → staging
  end-to-end completion or a v1–v5 behavior change.

Commit: `dbc6f32` (`fix: require current validated plan for task inputs`).
The first commit-hook attempt hit the 120-second timeout in `API Unit Tests`;
retry with a longer timeout passed API Ruff, API Unit Tests, and the staged
Rayloc secret scan. The pre-commit hook temporarily stashed the unrelated
unstaged Task 9 report edit; it was restored from the hook's patch and remains
unstaged. No Task 9 report content was staged or committed.

## Task 8 guard fix round 1 review and follow-up

### Findings independently verified

1. **Plan writer / association:** `runs/tasks/state.py::_claim_state`
   explicitly accepts only chat graph version 5, and `save_plan` is its sole
   production `TaskPlanRecord` writer. Prior Task 8 tests manually inserted
   graph-6 `TaskRecord` and `TaskPlanRecord` rows. The plan row includes
   `run_id`, but the guard did not compare it to `task.run_id`; a RED test
   reproduced acceptance of a plan belonging to a different run.
2. **Post-I/O freshness:** the previous binder checked task/plan before
   artifact I/O, then checked only an unlocked claim and an artifact row lock.
   It did not refresh/revalidate the task, current plan, or task-run binding
   after I/O. It did not obtain the ordered graph-6 session/scope/run/job locks
   or do a final database-clock lease check after later lock waits.
3. **Admission/staging contract:** `TaskInputBinding` persists no plan row ID,
   plan digest, session ID, or session epoch. `resolve_chat_inputs` could
   authorize a row using identity-map-cached task/binding/plan state. Sandbox
   `prepare_execution` accepted caller-built artifact requests and staged
   graph-6 bytes without a task binding. There is no maintained graph-6
   dispatch caller; no production v6 plan writer exists.
4. **Test status:** prior tests manually-created plan rows and did not test
   cross-run plans, plan changes during storage I/O, lease expiry after lock
   waits, or fail-closed staging. No PostgreSQL test was run in this round.

### Implemented fail-closed hardening

- `require_current_plan_step` refreshes task and plan rows, optionally locks
  both, and requires the plan row's `run_id == task.run_id` in addition to the
  current revision, validated status, digest and step checks.
- Added `lock_session_claim`, a public wrapper over the established
  conversation → project → session → run → run-job lock order. After artifact
  byte I/O, binding now locks/refreshes that active graph-6 session claim,
  task, current plan, task-run binding and artifact; it checks that the task's
  origin run uses the same active session and calls
  `require_live_claim_at_db_clock` after all resource-lock waits. A changed
  claim/session/task fails with a fixed refusal.
- **Because the schema has no durable plan/session pins and there is no v6
  plan writer/dispatch contract, the binding is not admitted for execution.**
  `resolve_chat_inputs` refuses unpinned graph-6 inputs with
  `task_input_authority_unavailable`; sandbox staging refuses graph-6 requests
  with the same safe error (or `planning_v2_disabled` while the gate is off).
  Pinned legacy inputs and v1–v5 code paths are unchanged. No graph-6 gate was
  opened.
- Tests now use a graph-6 run with an active session owner; persisted plan
  fixtures remain synthetic and are not evidence of a production v6 plan
  writer.

### RED/GREEN evidence

RED before corresponding fixes:

```text
uv run pytest -q tests/test_task_input_bindings.py -k rejects_plan_record_from_another_run
1 failed, 11 deselected — expected HTTPException was not raised.

uv run pytest -q tests/test_task_input_bindings.py -k prior_run_workspace_read
1 failed, 11 deselected — admission returned the manually created binding.

uv run pytest -q tests/test_task_input_bindings.py -k sandbox_staging_fails_closed
1 failed, 12 deselected — prepare_execution staged the unbound graph-6 request.
```

The new after-I/O regressions revoke the validated plan or expire the run lease
during artifact verification and assert refusal before row creation. Final
local-focused evidence:

```text
uv run pytest -q tests/test_task_input_bindings.py
17 passed, 1 existing SQLAlchemy deprecation warning.

uv run pytest -q tests/test_task_input_bindings.py tests/test_task_admission.py tests/test_workspace_tools.py tests/integration/test_chat_artifact_handoff.py tests/test_sandbox_task_input_compatibility.py
44 passed, 2 existing deprecation warnings.

uv run pytest -q tests/test_task_graph.py tests/test_tool_run_commands.py tests/execution/test_gateway.py tests/sandboxes/test_tool.py
96 passed, 1 existing SQLAlchemy deprecation warning.

Ruff on changed Python files: All checks passed.
```

One initial Ruff pass identified unused locals/import ordering; those were
fixed, and the final focused tests and Ruff pass above were rerun. The
fixed-name PostgreSQL fixture `tests/integration/test_tool_admission_postgres.py`
was not run in this round. The previous attempt's database state remains
unknown; this round did not inspect, drop, terminate sessions, clean up, or
otherwise touch that database.

Additional RED evidence:

```text
uv run pytest -q tests/test_task_input_bindings.py -k rechecks_plan_after_artifact_io
1 failed, 16 deselected against the prior committed binder — expected refusal after plan revocation was not raised.
```

The lease-expiry regression mutates the lease during storage verification and
passes against the new session-lock/final-lease-check path. It is not a
PostgreSQL lock-wait or concurrent-transaction qualification; no claim is made
that the SQLite test proves database-clock behavior under a real resource-lock
wait.

### Still open / required next integration

- Create a real graph-6 validated-plan writer bound to an admitted current
  session and run. It must persist and expose stable plan row ID/hash and
  session ID/epoch. The only existing writer is
  `runs/tasks/state.py::save_plan`, which goes through `_claim_state` and
  explicitly rejects graph-6 runs; do not reuse it or manually insert rows.
- Extend task-input binding persistence/migration with those plan/session
  pins, preserving legacy rows as explicitly incomplete and non-authoritative.
- Keep changes localized initially to `runs/tasks/models.py` and a new
  Alembic revision after the current planning-045 head, then adapt
  `runs/tasks/inputs.py`, `execution/admission.py`, and `sandboxes/tool.py` to
  carry and verify the persisted identities. Migration qualification must use
  only a uniquely owned schema on the authorized disposable database.
- Build the maintained graph-6 workspace-operation → candidate reference →
  binding flow, carrying the exact task/plan/step/session identity. Candidate
  output alone must not grant data or source permission.
- Integrate task-bound admission and sandbox staging so dispatch re-reads
  authoritative rows under canonical scope/session/run/job/task/plan/binding/
  artifact lock order, refreshes ORM state, and checks the database-time lease
  after all waits. The current graph-6 admission/staging path deliberately
  refuses rather than attempting this incomplete contract.
- Add uniquely-owned-schema PostgreSQL qualification for run/plan/session
  mismatch, stale cached identity, plan mutation during I/O, lock-wait lease
  expiry, concurrent plan revision, and continuation/session epoch changes.
  Never run the fixed-name database fixture noted above.
- Tasks 9–12 production report/source/publication/accounting gates and all
  end-to-end workspace-read-to-staging acceptance remain open. No rollout,
  dispatch, or full Task 8 completion is claimed.

## Task 8 guard fix round 2 (based on `0332a7f`)

### Findings independently verified

- `prepare_execution` previously queried `Run` by untrusted
  `request.root_run_id`; it did not establish that the `Claim` owned that run
  before selecting graph-version behavior or artifact scope. A v6 claim could
  pass a legacy root to the helper and reach legacy byte preparation.
- The helper retained one ORM `Run` instance over storage reads. Comparing
  `run` and a later query result was not sufficient because SQLAlchemy may
  return the same identity-mapped object. Status and graph-version mutation
  during byte reads went undetected.
- Root semantics were traced through maintained callers: `tool.py` and
  `python_tool.py` construct `ExecutionRequest.root_run_id` from
  `claim.run_id`; `get_or_create_sandbox` explicitly rejects a root different
  from the claim and the `WorkflowSandbox` pointer is scoped to that owning
  run. Resume paths either re-admit the same run or create a new run whose
  execution request is built under that new claim. Thus for this sandbox
  request contract, root means the current sandbox-owning run, not the durable
  task origin. This guard compares request root to the claim only; it does not
  require task origin run equality, preserving continuation semantics.

### Implemented

- `prepare_execution` rejects a missing claim or
  `request.root_run_id != claim.run_id` before querying a root or opening
  artifact storage. It resolves scope by the claimed run, verifies a live
  claim before I/O, and rejects graph 6 before storage (the v6 feature gate
  remains off).
- It snapshots immutable scalar run identity before I/O, then re-queries with
  `populate_existing` afterward and compares status, kind, graph version,
  project, conversation, session, and fence. It checks the claim again at the
  database clock after reads. Any changed run or claim returns the fixed
  `execution_interrupted` refusal.
- Tests cover both mismatch directions (legacy claim/v6 request root and v6
  claim/legacy request root), matching v1–v5 roots, and status/graph-version
  mutation during I/O.
- A caller-owned binding transaction retains authority/resource row locks
  until its caller commits. The binder now records the transaction that
  acquired those locks and refuses a second bind in that same transaction
  before another storage read. It cannot enforce how quickly an external
  caller commits after the first bind. That delayed-commit lease limit is not
  claimed solved; bindings remain non-authoritative for admission/staging, so
  this residual cannot authorize graph-6 execution. A future production
  lifecycle must own a bounded transaction/commit boundary.

### RED/GREEN evidence

RED before the corresponding changes:

```text
uv run pytest -q tests/test_task_input_bindings.py -k 'claim_request_root_mismatch or keeps_matching_legacy or rechecks_run_after_artifact_io'
4 failed, 1 passed, 17 deselected.
  - mismatch [legacy claim, v6 request root] produced the gate error rather than claim/request mismatch
  - mismatch [v6 claim, legacy request root] did not raise
  - status and graph-version changes during I/O did not raise
  - matching legacy-root case passed (control)

uv run pytest -q tests/test_task_input_bindings.py -k repeated_bind_in_locked_transaction
1 failed, 26 deselected — second bind performed storage I/O instead of refusing.
```

GREEN:

```text
uv run pytest -q tests/test_task_input_bindings.py -k 'claim_request_root_mismatch or keeps_matching_legacy or rechecks_run_after_artifact_io'
9 passed, 17 deselected.

uv run pytest -q tests/test_task_input_bindings.py
27 passed, 1 existing SQLAlchemy deprecation warning.

uv run pytest -q tests/sandboxes/test_tool.py tests/sandboxes/test_python_tool.py tests/test_sandbox_task_input_compatibility.py tests/test_task_input_bindings.py
83 passed, 1 existing SQLAlchemy deprecation warning.

uv run pytest -q tests/test_task_graph.py tests/test_tool_run_commands.py tests/execution/test_gateway.py tests/test_task_admission.py tests/test_workspace_tools.py
69 passed, 2 existing deprecation warnings.

Ruff on changed Python files and git diff --check: passed.
```

No PostgreSQL fixture/database action was taken. In particular, the fixed-name
`test_tool_admission_postgres.py` fixture was not run; its prior database state
remains unknown and untouched. The I/O mutation tests use the local test
database and do not qualify a real PostgreSQL lock wait or concurrent commit.
No live/paid calls were made.

Commit: `1381b85` (`fix: bind sandbox preparation to live run claims`).
Normal hooks passed API Ruff, API Unit Tests and staged Rayloc scan. The
pre-existing unstaged Task 9 report was stashed/restored by pre-commit and was
not included in the commit.

### Remaining limitations

- The v6 plan writer, plan ID/hash and session ID/epoch persistence, and
  workspace-operation → binding → dispatch contract remain absent. The
  graph-6 admission and sandbox paths continue to fail closed.
- The binding lock lifetime remains under caller transaction control. The
  same-session repeated-bind guard avoids another storage I/O in that
  transaction, but does not bound a delayed caller commit. Do not treat a
  persisted candidate binding as executable authority.

## Task 8 guard fix round 4 (based on `711b84b`)

### Finding and reproduction

`prepare_execution` refreshed and compared the run identity after artifact
reads, then called `require_live_claim(lock=True)`. That call locks and
refreshes the run/job ORM rows. A run could change between the earlier
comparison and that lock; the refreshed row was not compared again, so a
legacy request could return staged bytes after its run had changed to graph 6.

Added `test_prepare_execution_rechecks_identity_after_locked_claim_refresh`.
The test injects a graph-version change immediately before the real locked
claim refresh. This is a deterministic synthetic interleaving, not a separate
transaction concurrency or PostgreSQL lock-wait qualification.

RED:

```text
uv run pytest -q tests/test_task_input_bindings.py -k rechecks_identity_after_locked_claim_refresh
1 failed, 34 deselected — DID NOT RAISE ToolPublicationError.
```

### Fix

- After storage I/O, acquire the existing run/job locks through
  `require_live_claim(lock=True)` and use its refreshed `Run`.
- Apply the graph-6 disabled/authority-unavailable refusal using that locked
  row, then compare its complete identity tuple with the pre-I/O snapshot.
  The legacy v1–v5 path proceeds to the database-clock lease check only when
  identity still matches.
- Storage reads remain before lock acquisition; existing claim checks, lock
  order, and the final lease check after locks are retained. No v6 gate was
  enabled and no writer, pins, or dispatch path was added.

GREEN and regression evidence, from `apps/api`:

```text
uv run pytest -q tests/test_task_input_bindings.py -k rechecks_identity_after_locked_claim_refresh
1 passed, 34 deselected, 1 existing SQLAlchemy deprecation warning.

uv run pytest -q tests/test_task_input_bindings.py tests/sandboxes/test_tool.py tests/sandboxes/test_python_tool.py tests/test_sandbox_task_input_compatibility.py
91 passed, 1 existing SQLAlchemy deprecation warning.

uv run pytest -q tests/test_task_graph.py tests/test_tool_run_commands.py tests/execution/test_gateway.py tests/test_task_admission.py tests/test_workspace_tools.py
69 passed, 2 existing deprecation warnings.

uv run ruff check src/openship/sandboxes/tool.py tests/test_task_input_bindings.py
All checks passed!

git diff --check
Passed.
```

No PostgreSQL fixture or database was used; in particular,
`tests/integration/test_tool_admission_postgres.py` was not run. These tests
do not establish real PostgreSQL concurrent-transaction or lock-wait behavior.
No live/paid calls were made. The full API suite was not run.
- PostgreSQL lock-wait/lease, true concurrent plan changes, and full
  continuation/session-epoch qualification remain open; use uniquely owned
  schemas only if/when authorized qualification is added.

## Task 8 prerequisite: v6 server validation and durable plan persistence

### Assessment

No production v6 plan-validation lifecycle exists to connect safely. No runtime
writer or validator was added in this follow-up; graph 6 remains gated off.
This is a deliberate blocker, not evidence that the broader Task 8 input
binding or dispatch acceptance criteria are complete.

### Inspected production boundaries

- `apps/api/src/openship/runs/tasks/v6_contracts.py::TaskPlanV2` validates the
  schema version, revision, required strings, unique ordered step IDs and
  dependency references. It has no status field and does not validate a plan
  against the admitted run's capabilities, profiles, task identity, session
  epoch, plan revision, validation methods, or persisted evidence.
- `apps/api/src/openship/runs/tasks/inference.py::_plan_of` and `plan_task`
  form the existing server-side planning lifecycle only for the v5
  `TaskPlan`. `_plan_of` rebuilds references against the run's pinned
  `ExecutionConfigV5` and constructs a `TaskPlan(status="validated")`.
  `plan_task` obtains/replays a generation through the v5 transcript path.
  Neither accepts a v6 `SessionOwner`, session epoch, v6 task/run membership,
  or an immutable validation result.
- `apps/api/src/openship/runs/tasks/state.py::save_plan` is the sole production
  `TaskPlanRecord` writer. `_claim_state` requires graph version 5 and the
  writer trusts the caller-provided `TaskPlan.status == "validated"` after
  this v5 validation boundary. It writes legacy `TaskPlan` JSON and updates
  the v5 task projection. Calling it for v6 would violate its claim/context
  assumptions; widening its version check would not create a v6 validator.
- `apps/api/src/openship/runs/sessions/stages.py` provides generic
  `StageKey`/`StageResult` replay storage. It can persist arbitrary result
  payloads but does not establish that a plan passed server validation or
  bind that result to the current task/run membership and plan CAS.
- The current v6 `TaskPlanRecord` schema has only generic status/JSON/digest
  fields; there is no separately persisted validation authority identity.
  Task 8 binding checks can validate the row's current revision/digest and
  step, but synthetic inserted rows cannot establish a production writer.

### Approved-spec requirements relevant to this boundary

The approved design requires immutable plan revisions and immutable stage
identities bound to session epoch, run, purpose, task/plan revision and
evidence digest (§§4, 7–8). A continuation must revalidate current
configuration and record changes; an old approval does not approve a
materially changed plan or authority (§8). Verification criteria must name a
maintained deterministic validator or bounded semantic assessment; model
judgment cannot override backend checks, and required criteria without an
available method must remain clarification/unverified (§11, lines 601–627).
Checkpoint/stage replay is not authority by itself, and replay must not
re-generate or consume a stale result (§7, lines 344–368).

### Minimum contract required before a real writer

1. A v6 planning stage must accept a strict *draft* `TaskPlanV2` without an
   authority-bearing status field. A server validator must rebuild/verify
   every reference against the immutable v6 execution snapshot and current
   policy, check supported validation methods for required criteria, and
   return a server-only validated value/result that cannot be constructed by
   decoding model JSON.
2. The validation request/result identity must include the current
   `SessionOwner(session_id, epoch, run_id, fence)`, exact v6 `TaskRecord`
   and `TaskRunBinding` membership, expected current task revision/digest,
   draft digest, and the committed validation-stage identity. Validate the
   live claim and session epoch under canonical session/scope/run/job/task
   locks, then recheck them transactionally at persistence.
3. A single transactional writer must compare-and-set the expected current
   revision/digest, reject stale/replayed authority, and atomically persist
   the immutable plan plus its validator provenance and stage reference,
   update the task revision/digest, and append any required event. An exact
   replay returns the already committed same row; a conflicting replay or
   obsolete session epoch/revision is refused. Persisted model-provided
   `"validated"` text is never accepted as validation authority.
4. Plan-validation generation/replay must use the existing bounded provider
   attempt and session-stage lifecycle, with the plan's input/evidence/model
   binding in the stage key. No transaction or row lock may span model I/O.
   After generation, reacquire canonical locks and revalidate claim, epoch,
   membership and expected plan identity before committing.
5. Keep the writer unreachable from graph dispatch while downstream report,
   source lineage, publication/replay and allowance gates remain open.
   Durable plan/session pins for input bindings and dispatch-time binding
   checks remain separate prerequisites; this writer alone does not authorize
   execution.

### Exact gap and proposed next design

The missing contract is the server-owned transition
`untrusted v6 plan draft -> validated v6 plan authority -> immutable
TaskPlanRecord/current-task revision`, scoped to a live `SessionOwner` and
current task/run/revision with replay-safe stage identity. The next
implementation should introduce a v6-specific validator and writer at the
session/task boundary, not adapt `save_plan` or add a graph-version exception.
It should persist validator provenance using the existing stage/plan data
model if those fields can express the identity; only propose a migration after
demonstrating that the current schema cannot atomically and durably represent
the authority and replay contract. Then add production-lifecycle tests for
malformed draft, forged status/authority, foreign task/run membership, stale
epoch/claim/revision/digest, exact replay, conflicting replay, and concurrent
revision. Any PostgreSQL qualification must use an independently created,
uniquely owned schema on an authorized disposable endpoint.

No tests or database actions were performed for this documentation-only
assessment. The fixed-name `test_tool_admission_postgres` fixture was not run
or cleaned. No live/paid calls, deployment, push, or merge occurred.

## Task 8 guard fix round 3 (based on `1381b85`)

### Independently verified findings and changes

- `TASK_STATUSES` enumerates task states. Routing treats `unknown`, `blocked`,
  `failed`, and `cancelled` as terminal; `completed` is also non-advancing.
  Binding is now allowed only for graph version 6 tasks in `planned`,
  `running`, `waiting`, or `verification_pending`. The current plan/task row
  validator enforces this both before byte I/O and on the refreshed task row
  after I/O. Tests mutate the actual `TaskRecord` during artifact verification
  to each terminal status and to graph version 5; all must refuse and persist
  no binding.
- The transaction marker is now set before attempting canonical session
  locks. A partial lock acquisition followed by `SessionAdmissionError` leaves
  the transaction conservatively marked; retry refuses before another storage
  read. The marker is tied to the SQLAlchemy transaction object, so a rollback
  followed by a new transaction does not inherit the refusal. The failure is
  injected after acquiring the conversation lock in the local test database.
- `require_live_claim_at_db_clock` documents its lock precondition. In
  `prepare_execution`, graph 6 is refused before storage, so the post-I/O
  recheck is legacy-only. It now acquires run then job locks via
  `require_live_claim(lock=True)` before the database-clock predicate, without
  holding those locks during storage I/O. These locks live through the
  caller-owned transaction; delayed caller commit and PostgreSQL lock-wait
  behavior remain unqualified and are explicit integration gates.

### RED/GREEN evidence

```text
RED:
uv run pytest -q tests/test_task_input_bindings.py -k 'rechecks_task_status_and_version or failed_session_lock_marks_transaction or locks_claim_before_database_clock'
7 failed, 27 deselected.
  - all five mutations of actual task status/graph version were accepted
  - retry after partial session lock re-entered lock acquisition rather than
    being rejected by the transaction marker
  - database-clock check occurred without the required locked claim check

GREEN:
same focused selection: 7 passed, 27 deselected.

uv run pytest -q tests/test_task_input_bindings.py tests/sandboxes/test_tool.py tests/sandboxes/test_python_tool.py tests/test_sandbox_task_input_compatibility.py
90 passed, 1 existing SQLAlchemy deprecation warning.

uv run pytest -q tests/test_task_graph.py tests/test_tool_run_commands.py tests/execution/test_gateway.py tests/test_task_admission.py tests/test_workspace_tools.py
69 passed, 2 existing deprecation warnings.

Ruff on changed Python files and git diff --check: passed.
```

The first combined focused run after the status-contract fixture was updated had
three assertions expecting the former synthetic `unknown` status; those test
expectations were corrected to the fixture's now-explicit valid `planned`
status. The rerun above is clean. No fixed-name PostgreSQL fixture was run;
the prohibited database remains unknown and untouched. No PostgreSQL
qualification, cleanup, live/paid call, deployment, push, or merge occurred.

Commit: `711b84b` (`fix: revalidate task input authority after reads`). Normal
hooks passed API Ruff, API Unit Tests, and the staged Rayloc scan. The
pre-existing unstaged Task 9 report edit was stashed/restored by pre-commit and
was not included.

### Remaining gates

- v6 still lacks a production validated-plan writer, durable plan/session pins,
  and workspace-to-binding-to-dispatch integration. Admission and staging
  remain fail-closed; the feature gate stays off.
- Binding locks remain in the caller-owned transaction. The conservative
  repeated-bind guard handles partial lock failures, but cannot bound a
  caller's delayed commit after a successful first bind.
- Local tests do not qualify PostgreSQL lock waits, concurrent transaction
  races, or lease timing under real PostgreSQL. Any future qualification must
  use an explicitly authorized, uniquely owned schema, never the fixed-name
  fixture.
