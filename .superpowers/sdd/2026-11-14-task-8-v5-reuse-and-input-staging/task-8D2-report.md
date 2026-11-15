# Task 8D2 report

## Initial round 1 status (superseded by round 2 below)

**Blocked / incomplete; no production changes made.** The repository state at
`9bf5df1` does not provide a safe dispatch-to-staging bridge that can be
completed by simply removing the current refusal. `resolve_chat_inputs` in
`apps/api/src/openship/execution/admission.py` refuses graph-v6 inputs before
operation creation, while `prepare_execution` in `sandboxes/tool.py` refuses
all graph-v6 requests both before and after byte reads. The operation persists
the existing artifact-reference list, but no current maintained call chain
resolves a consuming task step at sandbox preparation time and supplies a
durable-derived pin context. The request specifically prohibits trusting model
arguments or creating a second durable pin store.

The accepted `OperationInputPin` in `capabilities/contracts.py` is only an
in-memory contract. Safe implementation requires carrying its context through
the admitted operation and actual Python handler while ensuring the call
binding identifies exactly one current step, then sharing locked claim/session/
plan/artifact revalidation across the admission and staging boundaries. Merely
opening the v6 branch or trusting `input_artifact_refs` would violate the
accepted binding-table authority and fail-closed requirements. No speculative
partial implementation was committed.

## RED / GREEN evidence

Commands ran from `apps/api`.

- **Baseline refusal regression (not a new RED):**
  `uv run pytest -q tests/test_task_input_bindings.py::test_sandbox_staging_fails_closed_without_pinned_task_authority -x`
  — **1 passed**, confirming current behavior refuses with
  `task_input_authority_unavailable`. This is a baseline guard, not a new
  acceptance test and does not constitute Task 8D2 RED evidence.
- **Focused baseline:**
  `uv run pytest -q tests/test_task_input_dispatch_staging.py tests/test_task_input_bindings.py -x`
  — **82 passed**, 1 existing SQLAlchemy deprecation warning. This is baseline
  verification only, not 8D2 GREEN.
- **Required full credential-free API lane:**
  `uv run python scripts/run_selected_tests.py --full-lane`
  — in progress at report preparation; final result to be recorded from the
  command output before handoff.
- No GREEN run was possible because implementation and a valid end-to-end
  regression were not produced. No PostgreSQL test was run; contention
  qualification remains open under 8E, not passed.

## Residual gaps

- No actual gateway → admission → maintained Python handler → preparation
  integration test asserting exact staged bytes and exact artifact identity.
- Missing precise-refusal coverage for absent/duplicate/revoked binding,
  changed plan/session epoch, stale claim and byte mutation during I/O.
- No proof that consumer source/profile requirements are sourced from its own
  admitted snapshot or that a data binding cannot grant source permission.
- Graph-v6 task staging remains fail-closed; production gate default remains
  disabled. `runs/tasks/v6_clock.py` and the forbidden fixed-database test were
  not touched/run.
- PostgreSQL contention qualification remains explicitly open (8E).

## Round 1 handoff (superseded)

Continue 8D2 only with an integration design that places derived pin context on
the existing admitted operation/request path without duplicating durable
authority. Do not mark 8D2 complete or treat the existing refusal regression as
acceptance evidence.

## Fix round 2/5 — controller ruling implemented in part

**Status: partial; dispatch-derived pins now travel with existing operation
input refs and are rechecked during staging.** The task graph passes the
consuming task/step context to gateway admission. Admission resolves the
selected artifact to its binding and serializes `{artifact, pin}` in the
existing `input_artifact_refs` JSON. No column or migration was added.
`python_tool` reads both wrapped refs and legacy bare refs, builds the sandbox
request from the operation's persisted pin, and staging checks current plan,
session, binding and artifact identity before and after byte reads. Publication
and artifact deletion readers accept the wrapped shape. Legacy no-pin
operations continue to use bare refs.

### Exact RED / GREEN evidence

Commands ran from `apps/api`.

- **RED — admitted ref had no pin serialization support:**
  `uv run pytest -q tests/test_task_input_dispatch_staging.py::test_admitted_input_ref_retains_its_resolved_binding_pin -x`
  — failed as expected with `TypeError: _input_refs() got an unexpected
  keyword argument 'pins'`.
- **GREEN — pin serialization:**
  same command — **1 passed**.
- **RED — v6 preparation refused even a binding-derived request:**
  `uv run pytest -q tests/test_task_input_bindings.py::test_sandbox_stages_only_the_bytes_from_the_current_task_binding -x`
  — failed because the test fixture lacked the persisted session identity
  expected by the initial resolver (`task_input_authority_changed`). The
  resolver was corrected to derive the session from the current run and check
  it against the durable binding.
- **GREEN — exact staged bytes and pin identity:**
  same command — **1 passed**; asserts staged bytes and complete `ArtifactRef`
  (ID, SHA-256, size, media type), plus the binding ID.
- **RED — revoked binding refusal used an unregistered publication error:**
  `uv run pytest -q tests/test_task_input_bindings.py::test_sandbox_refuses_a_revoked_binding_before_reading_input_bytes -x`
  — failed with `ValueError: unknown tool publication error code` while raising
  `task_input_binding_revoked`. Added safe publication messages for the precise
  task-input refusal codes.
- **GREEN — revoked binding is refused before the input byte reader:**
  `uv run pytest -q tests/test_task_input_bindings.py::test_sandbox_refuses_a_revoked_binding_before_reading_input_bytes tests/test_task_input_bindings.py::test_sandbox_stages_only_the_bytes_from_the_current_task_binding -x`
  — **2 passed**, 1 existing SQLAlchemy deprecation warning.
- **Focused suites:**
  `uv run pytest -q tests/test_task_input_dispatch_staging.py tests/test_task_input_bindings.py tests/sandboxes/test_python_tool.py tests/sandboxes/test_tool.py tests/execution/test_gateway.py tests/test_sandbox_task_input_compatibility.py -x`
  — **163 passed**, 1 existing SQLAlchemy deprecation warning, with the
  consuming-step gateway regression included.
- **Focused admission/binding/gateway rerun:**
  `uv run pytest -q tests/test_task_input_dispatch_staging.py tests/test_task_input_bindings.py tests/execution/test_gateway.py -x`
  — **106 passed**, 1 existing SQLAlchemy deprecation warning.
- **Ruff / whitespace:**
  `uv run ruff check src/openship/execution/admission.py src/openship/execution/gateway.py src/openship/execution/publication.py src/openship/runs/task_graph.py src/openship/sandboxes/contracts.py src/openship/sandboxes/python_tool.py src/openship/sandboxes/tool.py src/openship/artifacts/service.py tests/test_task_input_dispatch_staging.py tests/test_task_input_bindings.py && git diff --check`
  — passed before the final plan-step validation tightening.
- **Required full credential-free API lane:**
  `uv run python scripts/run_selected_tests.py --full-lane`
  — final successful run: **2,555 passed, 1 skipped, 0 failed** across 8 shards.
  This supersedes the preceding full-lane attempts described below.
- **Full-lane regression found during round-2 verification:**
  one run of the same full-lane command reported **2,548 passed, 1 skipped,
  2 failed, 5 errors**. Failures included
  `tests/test_workspace_task_input_flow.py::test_real_workspace_read_publication_binds_for_consuming_step[sqlite]`
  from the then-current missing-context test path and
  `tests/test_sandbox_profile_writes.py::test_flag_creates_or_merges_without_deleting_other_profiles`
  (`sandbox-images: profile codec exceeded its 10 second deadline`).
  Four migration fixture setup errors timed out after 30 seconds, including
  `test_malformed_image_is_unverified`, `test_the_shards_flag_forces_shards_on_a_narrowed_plan`,
  and two sandbox image tests. These concurrent full-lane runs overloaded the
  environment; targeted workspace-read rerun passed after supplying task context.
  This attempt is superseded by the successful full-lane run above.
- **Additional full-lane attempt:**
  `uv run python scripts/run_selected_tests.py --full-lane`
  — **2,545 passed, 1 skipped, 3 failed, 10 errors**. The three
  `test_aws_worker_restart_never_replays_a_dispatched_request[...]` failures
  imported an older in-flight source snapshot containing a temporary
  `IndentationError` at `execution/admission.py:357`; that indentation was
  corrected and Ruff plus targeted tests pass afterward. Ten unrelated setup
  errors were Alembic migrations timing out after 30 seconds under concurrent
  shard load. This run predates the final task-step/context and assertion
  updates and is superseded by the successful full-lane run above.
- **Context-routed consuming dispatch regression:**
  `uv run pytest -q 'tests/test_workspace_task_input_flow.py::test_real_workspace_read_publication_binds_for_consuming_step[sqlite]' -x`
  — first rerun passed after the test's maintained consumer `_admit` call was
  updated to supply the consumer task/step context. A preceding attempt exposed
  the expected fail-closed response when the v6 consumer supplied no context.
  This retains the workspace-read path's existing behavior; only
  `python_execute` consuming inputs resolve task pins.
- PostgreSQL-marked staging/binding command:
  `TEST_POSTGRES_URL='<authorized-disposable-postgres-url>' uv run pytest -q tests/test_task_input_dispatch_staging.py tests/test_task_input_bindings.py -m postgres -x`
  — **84 deselected**, exit 5; these modules currently have no tests marked
  `postgres`. This is not PostgreSQL evidence.
- **Authorized PostgreSQL task-input flow:**
  `TEST_POSTGRES_URL='<authorized-disposable-postgres-url>' uv run pytest -q 'tests/test_workspace_task_input_flow.py::test_real_workspace_read_publication_binds_for_consuming_step[postgres]' -x`
  — **1 passed**, 1 existing SQLAlchemy deprecation warning. Uses the fixture's
  UUID-owned schema and verifies actual gateway consumer admission persists
  the exact artifact and binding/task/plan/session pin identity. It does not
  run Python sandbox preparation on PostgreSQL and is not contention evidence.

### Residual gaps

- The new positive byte-staging regression exercises the real
  `prepare_execution` boundary, but does not yet drive the entire gateway →
  admission → maintained Python handler → preparation chain. No claim is made
  that this exact end-to-end chain is verified.
- Complete no-binding / ambiguous-binding / revoked-binding / changed plan or
  epoch / stale claim / post-read byte-change refusal coverage is not yet
  present as an integrated matrix.
- PostgreSQL coverage verifies gateway consumer admission and persisted pin
  identity, but not sandbox byte preparation. PostgreSQL contention
  qualification remains open (8E), not passed.
- The gate default remains disabled; no migration was added. `v6_clock.py`, the
  forbidden fixed-database test, coordinator-owned plan, and pre-existing
  Task 9 report were not intentionally changed.

## Commit

- `8e479482c50659d0e194e0a16ddb0a55d6bb31c8`
  (`feat(api): carry task input pins through staging`)
- Commit hooks: API Ruff passed, API unit tests passed, staged Rayloc secret
  scan passed. The commit contains only 8D2 source and test files; the
  coordinator plan and pre-existing Task 9 report remain unstaged.

## Fix round 3/5 — scoped reviewer defects

**Status: implemented; focused tests and Ruff pass; full credential-free API
lane is being rerun.** The current base already had precise missing/ambiguous
binding rejection, plan identity revalidation, `input_ids` extraction and
invalid-value refusal, and detailed binding-refusal propagation. This round
makes the plan snapshot explicitly `(revision, digest)` and preserves the exact
engine validated by the independent committed-read check for each subsequent
owned binding session. Added a shared-connection-pool regression asserting
fail-closed refusal and no binding mutation. Existing regressions exercise
connection-bound refusal, real `python_execute`-shape `input_ids`, and invalid
UUID values.

### Exact RED / GREEN evidence

Commands ran from `apps/api`.

- **RED:** No fresh RED run was recorded for this round. The controller-identified
  selector, binding cardinality, plan snapshot, and detailed refusal behaviors
  were already present in base `8e47948`; therefore their existing passing
  regressions cannot honestly be represented as this round's RED evidence.
- **GREEN — shared connection, connection-bound, and capability selector
  regressions:**
  `uv run pytest -q tests/test_workspace_task_input_flow.py::test_shared_connection_engine_refuses_before_owned_binding_session tests/test_workspace_task_input_flow.py::test_connection_bound_session_refuses_without_independent_commit_boundary tests/test_workspace_task_input_flow.py::test_python_execute_input_ids_mapping_selects_exact_artifact tests/test_workspace_task_input_flow.py::test_invalid_selected_input_id_is_a_controlled_refusal`
  — **4 passed**, 1 existing SQLAlchemy deprecation warning.
- **GREEN — focused binding, staging, and workspace-flow suites:**
  `uv run pytest -q tests/test_task_input_bindings.py tests/test_task_input_dispatch_staging.py tests/test_workspace_task_input_flow.py -x`
  — **101 passed, 1 skipped**, 1 existing SQLAlchemy deprecation warning.
- **Ruff / whitespace:**
  `uv run ruff check src/openship/runs/tasks/inputs.py src/openship/runs/task_graph.py tests/test_workspace_task_input_flow.py tests/test_task_input_bindings.py tests/test_task_input_dispatch_staging.py && git diff --check`
  — passed.
- **Required full credential-free API lane:**
  `uv run python scripts/run_selected_tests.py --full-lane`
  — **2,556 passed, 1 skipped, 0 failed** across 8 shards (188.5s).

### Residual gaps carried to 8D3

- Add the full gateway → Python handler → preparation chain test.
- Add the complete refusal matrix, including absent and ambiguous binding,
  binding revocation, changed plan/session epoch, stale claim, and byte mutation
  after I/O; assert each precise refusal and absence of partial state.
- Prove consumer dispatch with distinct producer connector, credential, and
  profile identifiers, and tie admitted operation to the validated consuming
  step's own capability. Include that dependent input grants no executable
  source permission and consumer source/profile requirements use its own
  snapshot.
- Consolidate `bind_workspace_reads_for_step` and
  `bind_workspace_read_input`; currently they independently resolve authority,
  and differ on requiring a successful `TaskStepAttempt`.
- PostgreSQL contention qualification remains open (8E), not passed.
- Feature-gate production default remains disabled. `v6_clock.py` and the
  forbidden fixed-database integration test remain untouched/unrun.
