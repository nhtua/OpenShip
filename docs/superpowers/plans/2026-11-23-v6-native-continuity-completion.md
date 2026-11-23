# V6-Native Agent Completion — Integration Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Wire the v6 machinery delivered across the last 321 commits into one continuing agent and prove it on newly created conversations: one graph, one canonical plan, one stage context/evidence catalog, one dispatch/publication/verification path, and every model-selectable ability reachable through that path.

**Architecture:** Keep the delivered session, ownership, guarded checkpointer, inbox, queue, relay, gateway, artifact, input-binding, sandbox-report, source-lineage, accounting, decision, successor, verification, repair, projection, retention and restore foundations. Replace only the integration seams that prevent them from forming one agent: the nested in-memory task bridge, the split executable plan contracts, the prompt-only evidence catalog, the assessment-to-task fallback and fixture-seeded continuity tests. Establish a connected walking skeleton first and extend it vertically; every task must leave the highest available connected gate green.

**Tech Stack:** Existing Python, FastAPI, SQLAlchemy/Alembic, LangGraph, PostgreSQL, JetStream, OpenSandbox, Vue/Pinia, Vitest and Playwright. Keep locked dependencies: LangGraph `1.2.12`, checkpoint `4.2.0`, PostgreSQL saver `3.1.2`; no upgrade is required.

**Spec:** [V6-native agent completion](../specs/2026-11-23-v6-native-continuity-completion-design.md), approved for planning (revision 2). Read the spec and this plan together.

**Status:** DRAFT revision 2 — awaiting review and execution confirmation. Baseline code/docs head `297b30b`; preparing this plan changes no product code, database, test selection or running service. No unit below has started. The ephemeral audit notes are untracked and are not committed.

## 1. Strategy: vertical slices behind one connected gate

The previous sequence landed many horizontal layers while the actual
application→worker→planner→gateway→verifier→END→follow-up path stayed broken.
This plan reverses that order. The connected harness is created at the start of
the first product task, before its implementation change; that change makes the
ordinary two-turn path real, and each later task extends the same path rather
than adding an independently accepted subsystem.

### 1.1 Gate ladder

| Gate | Level | Controlling command / evidence |
| --- | --- | --- |
| G0 | Connected credential-free, in-process application + real worker | `tests/test_v6_native_connected.py`: new conversation, two turns, one root thread, no nested task graph, invalid interpretation no dispatch |
| G1a | Connected CF plan → real gateway → verify → verified `END` | Same connected module: product-created task/plan/attempt/operation/verdict; no seeded success rows |
| G1 | G1a plus restart → earlier-artifact follow-up and inspected-evidence answer | Same connected module plus the follow-up cases |
| G2 | Connected CF ability matrix | `tests/test_v6_native_abilities.py`: every model-selectable capability through one path; operator/manual abilities through their doors |
| G3 | CF plus owned PostgreSQL: each G3 property's connected/service-adjacent cases as they land | PG connected/replay/continuation/lifetime modules; repair/waits/accounting/replay/lifecycle/secrecy |
| G4 | Owned real services and mounted browser | `tests/integration/test_v6_native_jetstream.py`; `tests/full_stack/test_planning_v2.py`; `apps/web/tests/full-stack/planning-v2.spec.ts` |

The ladder is cumulative. A task is **GREEN** only when its unit RED/GREEN is
satisfied **and** every connected case that already exists at its level or below
is rerun green. A task may add connected cases; it may not remove, skip, deselect
or replace one. A red existing case leaves the task **OPEN**, even if every unit
test passes. `G1a` is not a substitute for `G1`, and no lower gate closes a
property whose required level is higher.

### 1.2 What every connected test may and may not do

Allowed setup data: test users/accounts, projects, conversations, uploaded
input artifacts, static model scripts and maintained transport doubles.

Forbidden substitutes: `TaskRecord`, `TaskPlanRecord`, attempts, operations,
source versions, verification reports, decisions, grants, successor runs, or a
`TaskSummaryV2` composed as a fixture success. A connected test must observe
these rows/effects being created by the real planner, dispatcher, publisher and
verifier.

A capability transport double may replace only external I/O (model SDK, HTTP,
connector, sandbox process). It may not replace admission, graph routing, plan
validation, gateway dispatch, publication or verification.

### 1.3 Why this plan will not repeat the last failure

- G0 exists before the first product change and fails on the current bridge.
- Task 1 removes the bridge and makes G0 green; Task 2 makes the real
  writer→executor→verifier→END path green; Task 3 makes restart and
  earlier-artifact continuity green.
- No task closes a property whose required level has not been observed.
- The parent close explicitly enumerates the never-landed Task 19 harness,
  process and browser files and cannot call the work complete without them.
- The progress ledger records `implemented`, `connected at G0-G4`, and
  `service/live` separately. A lower state never implies a higher one.

## 2. Reuse and replacement map

| Existing component | Plan treatment |
| --- | --- |
| `runs/sessions/{models,ownership,admission,checkpointer}.py` | Reuse. Bind the single graph to the session owner/fence and guarded saver. |
| `runs/sessions/{stages,reconcile}.py` | Reuse. Extend input receipts and replay reconciliation; do not add another persistence layer. |
| `runs/inbox/`, `runs/queue.py`, `messaging/relay.py` | Reuse. Add new-generation exclusion and successor delivery through the maintained doors. |
| `execution/{gateway,publication,python_publication}.py`, `artifacts/` | Reuse as the only dispatch/publication path. |
| `workspace/`, `runs/tasks/inputs.py`, `execution/admission.py`, `sandboxes/tool.py` | Reuse exact artifact discovery, binding, staging and dispatch checks. |
| `sandboxes/{client,reports,diagnostics,outputs,source_versions}.py` | Reuse typed reports, bounded diagnostics and source lineage. |
| `runs/tasks/{allowances,v6_clock,clock}.py`, `runs/budget.py` | Reuse cumulative allowance/active-time semantics. |
| `runs/tasks/{v6_decisions,continuation}.py` | Reuse typed decisions, grants and successor admission. |
| `runs/tasks/{checks,v6_verification}.py` | Reuse criterion evaluators and byte/provenance checks. |
| `runs/tasks/{v6_projections,repair}.py`, `runs/sessions/projections.py` | Reuse projections and repair algorithms. |
| `events/retention.py`, `workspace/maintenance.py`, `runs/sessions/restore.py`, `chat/lifecycle.py` | Reuse retention/restore policy and consistency reporting. |
| Existing tests | Keep current safety tests; retire only compatibility-only tests with a reviewed replacement map. |

Do not rebuild these. Replace only:

- `runs/task_graph.py` as a nested runtime engine (extract algorithms).
- `Clients.task_turn` / `invoke_task_lifecycle` bridge.
- Split `TaskPlan` / `TaskPlanV2` executable contracts.
- Prompt-only evidence list.
- Fixture-seeded task/plan/verdict journeys.
- Per-ability graph nodes or a second planner/dispatcher.

## 3. Global constraints

- V6 only for the new agent runtime: no v5 fallback, no run-local in-memory task
  graph, no checkpoint conversion, no compatibility adapter that executes v5.
- Initial qualification uses **new conversations only**; preserve old
  conversations, jobs, checkpoints and artifact bytes unchanged.
- Runtime generation is `v6-native-1`, graph version `6`, state version `2`;
  older graph-6 state is not compatible.
- Keep `planning_v2_enabled=False` in source and ordinary deployment defaults.
  Disabled admission blocks; it never chooses an older graph.
- Reuse the maintained model runner, gateway, queue, outbox, artifact store and
  authority/accounting ledgers. No second scheduler, gateway or tool-outcome
  store.
- Full admitted history, normalized tool exchanges and provenance; no last-N
  window, summary, silent clipping or provider fallback on context overflow.
- Current context/evidence is not an execution grant. Recheck scope, readiness,
  digest and current policy at reads/dispatch; missing bytes stay missing.
- One canonical plan writer/reader/verifier; backend-assigned task IDs, exact
  revision/digest approvals and immutable historical revisions.
- Base task allowances remain `(32 steps, 64 tool calls, 128 model turns, 256
  generation attempts)` with `48,000` output-token reservation and `4,000`
  per-request output. Default repair cycle remains **three total automatic
  attempts**. Repair attempts, episode limits and per-turn provider retries are
  independent dimensions; never substitute one for another.
- Preserve the current default `LoopLimits` episode sizing unless an operator
  admits a larger episode. Multi-generation mechanics use an explicitly pinned
  scenario; default-sized work that exceeds an episode continues only through an
  authenticated bound continuation.
- No automatic replay of uncertain work, inferred consent, terminal-run
  reopening, duplicate grants or paid escalation after exhausted work.
- Test model responses are static, with live SDK construction poisoned. No
  credential-free or service qualification contacts the manual model server at
  `127.0.0.1:1212`; live-provider acceptance is separately authorized. No
  service start, live call, dev migration or activation is authorized by plan
  approval alone.
- PostgreSQL tests use process-env `TEST_POSTGRES_URL`, existing `openship_test`,
  and owned `planning_v2_test_<32 hex>` schemas via
  `tests/fixtures/planning_v2/pg_scope.py`; never CREATE/DROP databases or target
  manual-QA `openship`.
- Every pytest invocation inherits
  `PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py'`;
  ordinary lane discovery must not touch services.
- Never run two full API lane sweeps concurrently; allow at least 600000 ms for
  a sweep. Web measurements use `pnpm test:run`, never watch mode.
- New migrations only; applied revision bytes remain unchanged. Task 1 alone
  owns the initial schema revision; later schema needs require a recorded plan
  amendment.
- Explicit-path staging and fresh scanned message files; natural hooks and
  staged secret scan must pass. Do not bypass a broken test gate or suppress an
  observed failure.
- Preserve historical results, including the PG `plan_invalid` failure and the
  exit-5 hook exception, until their owning units produce replacement evidence.
- Update this plan with each unit's commit, RED/GREEN evidence, gate level,
  review verdict, blockers and remaining criteria. Partial progress never closes
  P01-P28.
- No push, merge, unrelated work deletion or cleanup of the user's old
  conversations.

## 4. Shared interfaces

Define each name once and import it. Do not create interchangeable dictionaries.

### 4.1 Task 1: runtime boundary and spine

- `RUNTIME_GENERATION = "v6-native-1"`; `STATE_VERSION = 2` in
  `runs/sessions/eligibility.py`.
- `require_native_conversation(db: Session, *, conversation_id: UUID) -> Conversation`;
  `native_conversation_predicate() -> ColumnElement[bool]`. The former validates
  and refuses; it never imports or creates a session.
- `ExecutionConfigV6` gains required `runtime_generation: Literal["v6-native-1"]`;
  a native session must have graph 6/state 2 and match its eligible conversation.
  Update every current `ExecutionConfigV6` constructor in source and tests
  (Task 1's own search; Task 0's inventory lists the affected test modules);
  legacy graph-6 fixtures that represent old sessions use a non-native value and
  are covered by the exclusion proof, never admitted.
- `build_conversation_graph(checkpointer: BaseCheckpointSaver, *, runtime_factory: Callable[[], SessionRuntime]) -> CompiledStateGraph`
  remains the sole current agent factory.
- `Interpretation` in `runs/nodes/interpretation.py`:
  `classification: Literal["informational","clarification","task","blocked"]`,
  explanation, citation tokens, missing-information fields. Invalid envelopes are
  refusals, never `Interpretation("task")`.
- Each node module exports
  `build_nodes(*, runtime_factory: Callable[[], SessionRuntime]) -> dict[str, Callable[[ConversationGraphState], dict]]`.
  Nodes perform owned ledger transitions, then return serializable deltas.
- `SessionRuntime` keeps the existing claim/execution/model config/session
  factory/scoped clients and adds
  `run_stage(context: StageContext, *, key: StageKey) -> StageResult`.

### 4.2 Task 2: canonical plan

- `TaskPlanV2` is extended in place; no `TaskPlanV3`:
  `schema_version=2`, `task_id`, `revision`, `goal`, `summary`, `constraints`,
  `steps`. Canonical digest is SHA-256 over canonical JSON excluding any computed
  digest field. Status lives in the ledger.
- `TaskStepV2`: `id`, `title`, `intent`, `dependencies`, optional
  `capability: CapabilityRef | None`, optional `profile_id`, `input_bindings`,
  `output_aliases`, `completion_criteria`. A step that selects a capability must
  select a model-selectable admitted one; a result-only step declares no
  capability and must derive its verified outputs from declared inputs.
- `PlannedInput` has backend-derived `binding_id`, artifact citation token and
  nonempty reason. Derive the binding ID from task/revision/step/artifact/digest;
  materialize authority through the existing binding door before dispatch.
- `StepOutputRef(step_id: str, alias: str)` is a tagged selector, not an artifact
  UUID. Criterion evidence accepts existing `EvidenceBinding` or a
  `StepOutputRef`; the verifier resolves selectors to committed outputs.
- `PlanDraft` / `StepDraft` mirror model-controlled fields but exclude task IDs,
  digests, ledger status and binding IDs; capability selection is an admitted,
  model-selectable ID. Reject unknown fields, cyclic/unordered dependencies,
  duplicate IDs/aliases, foreign inputs, operator-only capabilities and
  unsupported criterion kinds.
- `validate_plan_draft(draft: PlanDraft, *, task_id: UUID, revision: int, execution: ExecutionConfigV6, catalog: EvidenceCatalog) -> TaskPlanV2`
  in `runs/tasks/inference.py`.
- `canonical_plan_bytes(plan: TaskPlanV2) -> bytes` in
  `runs/tasks/v6_contracts.py` supplies the one encoding. Store exactly those
  bytes; hash those bytes for approvals, reads and verification.
- `resolve_step_outputs(db, *, task_id: UUID, plan_revision: int, step_id: str) -> dict[str, EvidenceBinding]`
  in `runs/tasks/v6_verification.py`; only committed owned outputs resolve.

### 4.3 Task 3: stage context and evidence

- `StagePurpose = Literal["interpret","answer","plan","execute","verify","diagnose"]`.
- `StageContext` in `runs/sessions/context.py` is frozen and contains
  `request: ModelRequest`, `catalog: EvidenceCatalog`, `input_digest: str`,
  `evidence_digest: str`, `model_binding: str`, `entry_ids: tuple[UUID, ...]`,
  `input_frontier: int`.
- `build_stage_context(db: Session, *, state: ConversationState, runtime: SessionRuntime, purpose: StagePurpose, input_ref: str | None = None) -> StageContext`.
  The request has already passed context-size admission.
- `EvidenceRef` in `runs/sessions/evidence.py`: `token`, kind
  `artifact|operation|message|report`, record UUID, optional digest,
  availability `metadata|inspected|missing`, producer run/operation IDs. Tokens
  are typed and origin-bound; artifact/report tokens include the immutable
  digest; operation tokens include the result digest; message tokens include the
  message UUID.
- `EvidenceCatalog.refs: tuple[EvidenceRef, ...]` with unique token identity;
  `EvidenceCatalog.require(token: str, *, inspected: bool = False) -> EvidenceRef`
  raises typed `EvidenceReferenceError` for unknown/stale/foreign/insufficient
  evidence.
- `commit_stage_input(db: Session, *, key: StageKey, context: StageContext) -> str`
  in `runs/sessions/stages.py` appends an immutable input receipt to the existing
  stage ledger. It records entry/evidence references, digests, frontier, plan
  identity and model binding, not credentials or a second transcript. The
  receipt is distinct from a completed generation result.
- `build_stage_context(..., input_ref=...)` reconstructs exactly that admitted
  snapshot and checks its digests before reuse.

### 4.4 Tasks 5-7: repair, waits, replay

- Cursor vocabulary in `runs/sessions/state.py` names `run_id`, optional
  `task_id`, `plan_revision`, `step_id`, `attempt`, `stage_key`, `decision_id`,
  `stage`, `stage_input_ref`; no permission grants or database/client objects.
- `no_progress_signature(report: PythonExecutionReportV1, *, input_digests: tuple[str, ...]) -> str | None`
  in `runs/tasks/repair.py`. Hash task/step, input digests, outcome, exit code,
  exception type and sanitized exception message; exclude source/version IDs,
  filenames, line numbers and per-attempt identities. Missing diagnostic facts
  return `None`. Use only for early stop, never for evidence reuse or authority.
- Keep `failure_fingerprint` source-aware for freshness/integrity; add the
  separate normalized no-progress identity for stopping.
- Waits use the existing `TaskDecisionRequestV2`, `TaskDecisionCommandV2` and
  `TaskDecisionResultV2`; resume supplies only the validated committed identity.
- Keep `admit_task_successor`, `reconcile_session_resume`,
  `reconcile_wait_to_end`; adapt runtime generation and plan digest without
  reopening an origin or resetting allowance/cycle usage.

### 4.5 Task 11: native service stack

- `NativeStack` exposes `api_url`, `web_url`, `scope`, `broker`,
  `artifact_root`, `call_log`; methods `start()`, `restart_worker()`,
  `run_browser() -> CompletedProcess`, `stop()`. Only lane-owned resources are
  affected.
- `planning_v2_process.py --role api|worker|relay` parses only the declared role
  and constructs the lane's known environment before startup.

## 5. Execution, review and evidence protocol

Use the previously selected sequential subagent method if confirmed at plan
review: exactly one implementer or reviewer in flight. Preserve the recorded
implementer `strata/qwen3.8-flash-next-coder-iq1_m` and reviewer
`openai/gpt-6.1-terra` unless the user changes them. Check availability at
execution time; stop rather than silently substitute a model. Do not launch
agents while preparing or reviewing this plan.

Each task is a review boundary. Its implementer reads the spec, Global
Constraints, shared interfaces, predecessors' verified evidence and its own
task. A fresh reviewer checks spec scope, test reach/non-vacuity, replacement
coverage and credential/resource safety before the next dependent task starts.
Controller measurements are distinct from implementer claims. Final review
covers the entire range, not a stack of inferred unit approvals.

For every task, record three different states: implemented, connected at the
named gate, and required service/browser evidence. A blocked service gate can
leave a commit landed but the task/property OPEN. Do not exhaust a fix budget and
relabel a missing acceptance leg as optional.

Every commit step means: update this plan's verified evidence; stage only the
task's explicit paths; scan staged changes; write a fresh message file in
`/tmp/opencode`; scan that exact file immediately before `git commit --file`.
Hooks run normally. Never use `git add -A`, amend or `--no-verify`.

### 5.1 Verification commands

Run API commands from `apps/api`. Define these shell helpers in the execution
shell; every direct/subprocess pytest also inherits the same ignore option:

```bash
export PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py'
cf() {
  env -u TEST_POSTGRES_URL uv run pytest -q \
    -m 'not postgres and not provider_live and not full_stack and not jetstream' "$@"
}
cg() {
  env -u TEST_POSTGRES_URL uv run pytest -q tests/test_v6_native_connected.py "$@"
}
cgall() {
  env -u TEST_POSTGRES_URL uv run pytest -q \
    tests/test_v6_native_connected.py tests/test_v6_native_abilities.py "$@"
}
pg() {
  OPENSHIP_TEST_PLANNING_V2_POSTGRES=1 uv run pytest -q -m postgres "$@"
}
```

- `CF`: `cf <the unit's listed credential-free modules>`; zero failures.
- `CG0`/`CG1a`/`CG1`: `cg` (the same file grows as gates are added); zero
  failures, nonzero executed tests, no skipped mandatory case.
- `CG2`: `cg tests/test_v6_native_abilities.py`; zero failures, every
  parameterized capability case collected and executed.
- `CGALL` (from Task 4 onward): `cgall`; runs every existing connected case at
  G2 and below. A later task that names a G3/G4 slice must still run `CGALL`.
- `API`: `env -u TEST_POSTGRES_URL uv run python scripts/run_selected_tests.py --full-lane`;
  zero failures, nonzero executed tests, counts reconciled through Task 0's
  inventory.
- `LINT`: `uv run ruff check .` from `apps/api`; keep root's seven pre-existing
  findings separately attributed, never call root lint clean.
- `WEB`, from `apps/web`: `pnpm test:run`, `pnpm typecheck`, `pnpm build`; zero
  failures and no watch process left behind.
- `PG7`: `pg` followed by these exact modules, preserving their identity:
  `tests/integration/test_session_checkpoints_postgres.py`,
  `test_session_ownership_postgres.py`, `test_task_continuation_postgres.py`,
  `test_task_continuation_decisions_postgres.py`,
  `test_planning_v2_migration_postgres.py`, `test_session_restore_postgres.py`,
  `test_v6_composed_worker_postgres.py` (all under the same integration
  directory). Baseline is 1 failed/52 passed. Task 2 must make the real composed
  path pass; do not xfail, deselect or silently replace that test.
- New PG modules use `pg <module>` only after service permission and safe
  process-env `TEST_POSTGRES_URL` preflight.
- Broker: `OPENSHIP_TEST_PLANNING_V2_POSTGRES=1 OPENSHIP_TEST_V6_NATIVE_JETSTREAM=1
  uv run pytest -q -m jetstream tests/integration/test_v6_native_jetstream.py`;
  Task 11 defines/preflights the new selector explicitly.
- Full stack: `OPENSHIP_FULL_STACK_PLANNING_V2=1 uv run pytest -q -m full_stack
  tests/full_stack/test_planning_v2.py`. The harness launches the dedicated web
  full-stack command, never the manual dev UI.
- Schema: from `apps/api`, `uv run alembic --config alembic.ini heads`. After
  Task 1 expect exactly `planning048 (head)` and 48 revision files.

These are future verification commands, not claims that they ran during
planning. In service fixtures, an unselected lane may skip; once selected,
missing configuration fails before migration, connection or process launch.

Executable PG7 command from `apps/api`, after defining `pg` above:

```bash
pg tests/integration/test_session_checkpoints_postgres.py \
  tests/integration/test_session_ownership_postgres.py \
  tests/integration/test_task_continuation_postgres.py \
  tests/integration/test_task_continuation_decisions_postgres.py \
  tests/integration/test_planning_v2_migration_postgres.py \
  tests/integration/test_session_restore_postgres.py \
  tests/integration/test_v6_composed_worker_postgres.py
```

## 6. Phases and tasks

### Phase 0 — Make the gate real

#### Task 0: Test selection executes real tests and the retirement map is frozen

**Files**

- Modify `apps/api/scripts/run_selected_tests.py`, `apps/api/scripts/testselect.py`.
- Extend `apps/api/tests/test_run_selected_tests.py`, `apps/api/tests/test_testselect.py`.
- Create `docs/testing/v6-native-test-transition.md`.
- Read `.pre-commit-config.yaml`; change it only if the tested selector repair
  requires the hook to invoke a different already-defined command.

**Interfaces**

- Keep `run(argv, *, repo_root, changed, runner, plan, shard_runner, cpus) -> int`
  and `testselect.map_files(...)`; no new undocumented CLI arguments.
- Distinguish a genuinely irrelevant markdown `Skip` from selected modules with
  zero credential-free tests. For an all-service selection, choose an affected
  credential-free guard module when known, otherwise the full credential-free
  lane.
- An entire selected/sharded run with no executed tests fails. Empty individual
  shards are harmless only when another shard executed tests and all real exits
  succeeded.
- The inventory maps old node IDs to retain, rewrite-current or
  retire-compatibility-only, with a replacement node ID, owning task and
  retained safety assertion for every retirement.

- [ ] **1. RED:** add `test_service_only_selection_runs_credential_free_guard`,
  `test_all_empty_shards_fail`, `test_one_empty_shard_with_real_passing_tests_succeeds`,
  `test_markdown_only_skip_is_explicit`, and
  `test_selection_maps_node_paths_to_their_tests` (using a temporary fixture
  repository, because the product `runs/nodes/` package is created in Task 1).
  Assert subprocess arguments and exit outcomes, not only printed text:
  `assert all_empty_exit != 0`; `assert executed_test_count > 0` for a test gate.

  ```python
  assert all_empty_exit != 0
  assert service_selection_executed_tests > 0
  assert markdown_skip.reason
  ```

- [ ] **2. Verify RED:** `cf tests/test_run_selected_tests.py tests/test_testselect.py`.
  Capture the existing exit-5/empty-success behavior before changing it.
- [ ] **3. Implement:** repair selection/reporting without weakening markers or
  treating collection failure as success. Populate the transition inventory with
  exact collected node IDs and classifications: retain, rewrite-current, or
  retire-compatibility-only; each proposed retirement names a replacement node
  ID, owning unit and retained safety assertion. Review inventory before any
  removal. Never retire the real composed-worker `plan_invalid` regression.
- [ ] **4. GREEN:** CF modules, LINT, and one API sweep; reproduce the hook on a
  service-only staged change in a disposable test repository using the real
  launcher entry point. The launcher deliberately resolves its own index, so do
  not assume an inherited temporary `GIT_INDEX_FILE` overrides that behavior.
  Prove the ordinary index is unchanged. Record real gate success as the
  resolution of the old governance exception, preserving its history.
- [ ] **5. Commit/review:** `fix: make native agent test gates execute real checks`.
  Accept only if no production behavior changed and the selection guard is real.

### Phase 1 — One conversation spine

#### Task 1: New-conversation boundary, one v6 graph and the connected walking skeleton

**Files**

- Create `apps/api/alembic/versions/048_v6_native_runtime_generation.py`.
- Create `apps/api/src/openship/runs/sessions/eligibility.py`.
- Create `apps/api/src/openship/runs/nodes/{__init__,interpretation,publication}.py`.
- Rewrite `apps/api/src/openship/runs/conversation_graph.py`.
- Modify `apps/api/src/openship/chat/{models,routes,schemas}.py`.
- Modify `runs/sessions/{models,admission,ownership,checkpointer,state,context,runtime}.py`,
  `runs/inbox/{admission,promotion}.py`, `runs/{routes,service,queue,worker,dispatch}.py`,
  `execution/admission.py`, `messaging/relay.py`, `events/retention.py` under
  `apps/api/src/openship`.
- Modify `apps/api/src/openship/runs/tasks/v6_contracts.py` for
  `runtime_generation` and `apps/api/src/openship/runs/tasks/inference.py` only
  for the existing interpretation/plan prompt helpers the new node reuses; leave
  citation validation and task fallback for Task 3.
- Create `apps/api/tests/fixtures/planning_v2/native_journey.py`,
  `apps/api/tests/test_v6_native_connected.py`,
  `apps/api/tests/test_v6_native_graph.py`,
  `apps/api/tests/test_v6_native_worker.py`,
  `apps/api/tests/test_v6_native_eligibility.py`,
  `apps/api/tests/integration/test_v6_native_generation_postgres.py`.
- Adapt only the current-admission test families listed in Task 0's inventory.
- Extend `apps/api/tests/conftest.py` so new PG modules own their schema and do
  not trigger the global SQLite Alembic subprocess.
- Register `owned_planning_v2_scope` in `apps/api/pyproject.toml`; mark native
  service modules with it. `conftest.py` skips its global SQLite setup only for
  that explicit owned-scope marker, not for an unchecked naming convention.

**Interfaces**

- Migration `revision="planning048"`, `down_revision="planning047"`: nullable
  `conversations.agent_runtime: String(32)`, **no server default or
  UPDATE/backfill**; widen the session state-version CHECK to allow 1 and 2
  without changing old values. ORM matches. New native sessions use 2 only.
- Server-created new conversations receive `agent_runtime="v6-native-1"`; never
  accept that marker as an unchecked client update. Creating a conversation while
  execution is disabled remains allowed; agent submission then blocks.
- `require_native_conversation` raises HTTP 409 code
  `conversation_runtime_unavailable` for null/unknown generation. With the
  rollout gate off, new agent submission returns HTTP 503 code
  `planning_v2_disabled`. Both precede Message/inbox writes.
- Native execution configuration is derived directly as v6, not via an
  `ExecutionConfigV5` temporary object. Until Task 2 wires planning, a valid
  `task` or `clarification` interpretation returns an explicit truthful
  `task_path_not_ready` response with zero dispatch; it never calls the old
  bridge. Informational answers work.
- The worker constructs the single graph with its guarded saver, root session
  thread, new-input delta and synchronous durability. `Clients.task_turn` and
  `invoke_task_lifecycle` are removed.
- `NativeJourney` fixture: authenticates through existing test auth, creates a
  project/conversation through application HTTP, submits messages through real
  inbox admission and runs `Worker.process_job` over the resulting command. It
  may replace SDK/external-data transport only. Expose `create_conversation()`,
  `upload_csv(name, data)`, `submit(text)`, `drain()`, `snapshot()`,
  `restart_worker()`, `requests`, `live_factory_calls`, `ledger()`.
- `NativeJourney` defaults to unmodified admitted deployment limits. For later
  multi-stage mechanics, `scenario="pinned-episode"` explicitly supplies an
  admitted `TaskLimits` (max 8 steps, 16 tool calls, 16 model turns, 16
  generation attempts, 4000 per-request/48000 total output tokens, 1800-second
  episode) and a resolved model/loop snapshot whose caps admit them, because
  admission intersects task ceilings with the provider snapshot. These values are
  at or below the base task allowance 32/64/128/256 and never enlarge it; the
  repair-cycle total remains 3. Assert those exact pinned values. Label these
  tests as non-default-episode evidence.
- The pinned scenario builds the admitted configuration before the run is
  claimed. It must not reuse the legacy `_widen_v6_loop_limits` helper, which
  edits the `Run` row after admission, and it must not seed task, plan, attempt,
  operation or verdict rows. If admission cannot express the pinned values, that
  is a product/admission gap to record, not a fixture edit.

- [ ] **1. RED — boundary:**
  `test_new_conversation_gets_server_generation`,
  `test_old_submission_writes_nothing`, `test_old_graph6_session_is_not_native`,
  `test_disabled_new_submission_has_no_v5_fallback`,
  `test_old_pending_jobs_are_not_claimed_relayed_or_expired`,
  `test_migration_preserves_old_rows_and_checkpoint_bytes`.
  Seed old data only for this exclusion proof; fingerprint before/after all
  related rows and files. Assert `after == before`, zero new Message/inbox/job/
  session rows, and unchanged existing leases/status/outbox attempt fields.

  ```python
  assert old_rows_after == old_rows_before
  assert old_artifact_hashes_after == old_artifact_hashes_before
  assert response.status_code == 409
  assert response.json()["error"]["code"] == "conversation_runtime_unavailable"
  ```

- [ ] **2. RED — spine and G0:**
  `test_new_conversation_two_turns_share_one_thread`,
  `test_first_answer_appears_in_second_request`,
  `test_native_worker_never_builds_inmemory_saver`,
  `test_worker_never_calls_task_turn`,
  `test_invalid_interpretation_never_mints_task_or_dispatch`,
  `test_task_path_is_explicitly_not_ready_without_dispatch`,
  `test_new_episode_clears_transients_not_entries`,
  `test_gate_off_never_calls_legacy_factory`,
  `test_native_state_version_is_two`.
  Drive two HTTP turns; assert the same root thread, the first public answer in
  the second request, zero task rows/operations for informational replies, zero
  live factory calls and zero nested graph constructions.

  ```python
  assert first_thread_id == second_thread_id == str(session_id)
  assert first_public_answer in second_request_text
  assert invalid_interpretation_task_count == invalid_interpretation_dispatches == 0
  assert live_factory_calls == []
  assert nested_graph_constructions == 0
  ```

- [ ] **3. Verify RED:** CF eligibility/graph/worker modules; PG generation
  module; `cg` G0 must fail on the current bridge. Missing service leaves the PG
  leg OPEN. `test_task_path_is_explicitly_not_ready_without_dispatch` is a
  transitional test: Task 2 retires it with
  `test_real_planner_to_verified_end_without_seeded_rows` as its reviewed
  replacement; it is not evidence that the task path is complete.
- [ ] **4. Implement:** enforce generation at public submission before
  persistence, inbox promotion, exact claims, worker, relay selection and
  background recovery/retention, with matching native state-version guards. Do
  not create a session merely because none exists. Keep manual non-agent tool
  APIs functional on eligible new conversations; requests/jobs targeting old
  conversations must still refuse without writes, not become a back door to
  modifying them. Remove the bridge now.
- [ ] **5. GREEN:** CF, `cg` G0, PG generation module, LINT, API; verify one head
  048 and byte-identical applied revisions 001-047. Run a populated owned-schema
  upgrade from 047, without mutating old row values. Never migrate the dev DB.
- [ ] **6. Commit/review:** `feat: run new conversations on one v6 graph`.
  P01/P02/P04/P25 are green at G0; P03 is provisional until later scans.

### Phase 2 — Plan, execute, verify and continue

#### Task 2: Canonical plan and first connected verified execution

**Files**

- Modify `apps/api/src/openship/runs/tasks/{v6_contracts,contracts,inference,state,v6_state,v6_verification,verification,inputs,v6_decisions,v6_projections}.py`.
- Modify `apps/api/src/openship/runs/tasks/task_context.py` for current plan
  identity, and `apps/api/src/openship/sandboxes/source_versions.py` only for
  canonical plan reads.
- Create the strict evidence types in `apps/api/src/openship/runs/sessions/evidence.py`
  (Task 3 populates real scoped records; Task 2 uses synthetic catalog entries
  for unit validation).
- Create `apps/api/src/openship/runs/nodes/{planning,execution}.py`; wire them
  in `conversation_graph.py`.
- Modify `runs/{conversation_graph,worker}.py`, `execution/admission.py`,
  `sandboxes/tool.py::prepare_execution` under `apps/api/src/openship`.
- Extend `apps/api/tests/fixtures/planning_v2/native_journey.py`.
- Create `apps/api/tests/test_v6_native_plan.py`,
  `apps/api/tests/test_v6_native_plan_verification.py`,
  `apps/api/tests/test_v6_native_tasks.py`,
  `apps/api/tests/fixtures/planning_v2/data/wages.csv`,
  `apps/api/tests/fixtures/planning_v2/responses/native-wages.json`.
- Update `apps/api/tests/integration/test_v6_composed_worker_postgres.py` only to
  use the current contract/runtime fixture; preserve its tested production-worker
  door and strengthen its original assertions rather than deleting the failing
  leg.

**Interfaces**

- Nodes: `draft_plan`, `publish_plan`, `select_step`, `prepare_attempt`,
  `dispatch`, `inspect_result`, `verify`, `finish_task`.
- A new task gets server candidate identity
  `uuid5(session_id, "task:" + str(admitted_message_id))`. Replaying that input
  reuses the identity; only publication of a validated canonical plan creates its
  `TaskRecord`/membership through the maintained writer. Informational or invalid-
  interpretation turns create no task. Existing-task continuation is selected
  solely by Task 6's validated command, not a model-supplied task UUID.
- `planning.py` uses the canonical draft validator and the same StageContext/
  citation catalog as interpretation. `execution.py` uses the current
  `TaskExecutionContext`, maintained `bind_workspace_reads_for_step`, gateway
  dispatch/publication and verifier.
- A step that selects a capability selects only a model-selectable admitted
  one. The backend rebuilds the `CapabilityRef`; a foreign, operator-only or
  non-admitted capability is refused at plan validation. A result-only step
  declares no capability and must derive its verified outputs from declared
  inputs.
- `wages.csv` columns `city,wage`; rows Alder/10, Birch/20, Cedar/30,
  Dogwood/40, Elm/50, Fir/60. Expected descending top five: Fir, Elm, Dogwood,
  Cedar, Birch. Mean is 35.0. Tests parse the stored CSV independently, not a
  scripted model assertion.
- Task 2 uses auto mode for the first connected path; copilot approval waits are
  Task 6's scope. A failed step produces a truthful `repair_not_ready` stop until
  Task 5 wires repair; it is not a success and not a bridge fallback.
- Replace Task 1's transitional
  `test_task_path_is_explicitly_not_ready_without_dispatch` with
  `test_real_planner_to_verified_end_without_seeded_rows` in the Task 0 map. The
  replacement must be observed green before the transitional test is removed.
- The first connected execution uses `python_execute` with the maintained
  synthetic sandbox transport to write `result.json` containing the mean; the
  verification criterion is `numeric_value` on the resolved `StepOutputRef`.
  This exercises the real planner, writer, gateway, publication and verifier
  without needing the actual OpenSandbox service. Task 12 repeats it with the
  actual sandbox.

- [ ] **1. RED:**
  `test_draft_roundtrips_through_writer_executor_verifier`,
  `test_writer_and_verifier_share_canonical_plan`,
  `test_output_alias_requires_no_future_uuid`,
  `test_approval_digest_matches_execution`,
  `test_referenced_step_cannot_disappear`,
  `test_unsupported_check_cannot_pass`,
  `test_empty_required_checks_do_not_verify_output`,
  `test_plan_draft_rejects_foreign_capability`,
  `test_plan_draft_rejects_cyclic_dependencies`,
  `test_plan_draft_rejects_operator_only_capability`,
  `test_task_identity_derives_from_admitted_message`.
  Assert stored `schema_version == 2`, loaded plan equals validated plan and
  exact digest equality through approval/verification; tamper bytes and expect
  the specific integrity refusal.

  ```python
  assert json.loads(stored_plan_json)["schema_version"] == 2
  assert loaded_plan == validated_plan
  assert approved_digest == executed_digest == verified_digest
  assert output_selector.alias == "result"
  ```

- [ ] **2. RED — connected G1a (verified `END` only; full G1 is Task 3):**
  `test_real_planner_to_verified_end_without_seeded_rows`.
  Upload `wages.csv`; submit "Compute the mean wage and write result.json"; run
  the real worker; assert the task/plan/attempt/operation/verdict were created
  by the product, the graph reached its own verified `END`, the stored plan is
  canonical, the staged input digest matches the uploaded CSV, and the verified
  mean is 35.0. Assert no `TaskRecord`/`TaskPlanRecord`/`TaskAttempt` seed exists
  before submission.

  ```python
  assert ledger.count("tasks") == 0 and len(journey.ledger().plans) == 0
  assert stored_plan.schema_version == 2
  assert task_status == "completed" and required_verdicts == {"passed"}
  assert actual_mean == 35.0
  assert staged_input_sha256 == uploaded_csv_sha256
  ```

- [ ] **3. Verify RED:** CF plan/verification/task modules and the authorized PG
  composed-worker module; capture the original `plan_invalid` before replacing
  the incompatible product path.
- [ ] **4. Implement:** canonical plan/draft/output selectors; the v6 writer
  branch stores `canonical_plan_bytes` and hashes those; every v6 reader and the
  verifier consume the same type. Preserve the existing deterministic/semantic
  evaluators over backend-resolved bytes. Do not add a universal validation
  framework or change source replay authority. Keep the v5 writer branch only
  for still-existing v5 callers; it is removed in Task 10.
- [ ] **5. GREEN:** CF, `cg` G1a (verified `END`), PG7 (the real composed
  worker now passes with zero bypasses), LINT, API. If the PG composed path still
  fails, Task 2 and P05 remain OPEN. G1 remains not-yet-built until Task 3's
  restart and follow-up cases land.
- [ ] **6. Commit/review:** `refactor: unify the native executable plan contract`.
  P05/P06 are green at G1a; P07-P09 remain Task 3; P26/P27 remain Task 3/7.

#### Task 3: Complete context/evidence and the restart follow-up journey

**Files**

- Extend `apps/api/src/openship/runs/sessions/evidence.py` with scoped record
  resolution.
- Modify `runs/sessions/{state,context,history,stages}.py`,
  `runs/transcript.py`, `execution/{publication,python_publication}.py` under
  `apps/api/src/openship`.
- Modify `runs/tasks/inference.py` to replace `_allowed_refs`/assessment
  fallback with catalog validation and truthful no-dispatch failure.
- Create `apps/api/tests/test_v6_native_context.py`,
  `apps/api/tests/test_v6_native_evidence.py`,
  `apps/api/tests/test_v6_native_history.py`,
  `apps/api/tests/test_v6_native_followups.py`.
- Adapt `apps/api/tests/test_session_context.py` and current session-history tests
  through Task 0's map.
- Extend `native_journey.py` with chart/follow-up helpers and static responses.

**Interfaces**

- `StageContext` is built for every model-assisted stage; the prompt and the
  validator consume the same `EvidenceCatalog`.
- Transcript/operation commits index normalized messages into `SessionEntry` in
  the same owned transaction, with replay-safe IDs. Extend the existing
  append/read functions; do not create another writable transcript.
- `ConversationState` uses state version 2, retains task/artifact/stage refs and
  the admitted frontier, and has one current `ExecutionCursor`. Projection must
  not strip tool calls/results to a role/content history string.
- Keep inbox `input_frontier` distinct from `applied_entry_sequence` (initially
  -1). A tool result committed after a later user message was queued is included
  for the active admitted episode; that later message is not.
- Commit a stage-input receipt before a paid stage. Reconstructing from that
  receipt excludes the stage's own subsequently appended response; otherwise a
  checkpoint-lag replay would change its own input digest and pay again.
- `EvidenceCatalog.require(token, inspected=False)` distinguishes metadata from
  inspected evidence; capability names are not tokens; unknown/foreign tokens
  refuse.
- Interpretation uses the catalog for citations. If it remains invalid after the
  bounded correction, publish `interpretation_invalid` or
  `evidence_reference_invalid` with zero dispatch. Remove
  `evidence_only_assessment`'s `classification="task"` fallback.
- History overflow raises `context_limit_exceeded` before provider dispatch,
  preserving the input and session.

- [ ] **1. RED — context/evidence/history:**
  `test_prior_artifact_prompt_token_validates_in_same_catalog`,
  `test_metadata_is_not_inspection`, `test_capability_name_is_not_evidence`,
  `test_foreign_or_changed_digest_token_is_refused`,
  `test_complete_tool_pairs_survive_end_and_provider_change`,
  `test_replayed_entry_is_noop_conflict_is_integrity_error`,
  `test_later_queued_input_is_excluded`,
  `test_tool_result_after_queued_input_is_included`,
  `test_stage_input_receipt_excludes_its_own_later_response`,
  `test_overflow_has_zero_model_calls`.
  A metadata-only chart can satisfy `require(token)` but must fail
  `require(token, inspected=True)`; a full request exceeds a deliberately tiny
  limit without dropping the first message.

  ```python
  assert rendered_tokens == frozenset(ref.token for ref in context.catalog.refs)
  with pytest.raises(EvidenceReferenceError):
      metadata_catalog.require(chart_token, inspected=True)
  assert overflow_model_calls == 0
  assert normalized_call_ids == normalized_result_ids
  ```

- [ ] **2. RED — connected G1:**
  `test_chart_task_reaches_verified_end_after_real_execution`,
  `test_restart_then_style_follow_up_uses_exact_prior_chart_and_csv`,
  `test_top_five_reads_exact_prior_csv_and_ranks_independently`,
  `test_axis_answer_uses_inspected_evidence_without_plan`,
  `test_missing_axis_evidence_is_read_or_reported_missing`,
  `test_new_task_shares_context_not_authority`,
  `test_changed_bytes_between_plan_and_dispatch_refuse`.
  Start a new conversation; create a real chart; let the graph reach its own
  verified `END`; restart the worker; ask for the top five; ask what the X axis
  represents; ask for a style change. Assert exact old artifact staging bytes,
  no re-upload, zero follow-up download requests, different task IDs, the
  expected top five, and an inspected-evidence axis answer with no dummy plan.

  ```python
  assert top_five == ["Fir", "Elm", "Dogwood", "Cedar", "Birch"]
  assert followup_task_id != chart_task_id
  assert staged_input_sha256 == producer_csv_sha256
  assert followup_download_requests == 0
  assert axis_task_count == 0 and axis_dispatch_count == 0
  assert chart_task_status == "completed"
  ```

  Use the explicit `scenario="pinned-episode"` episode for this multi-stage
  mechanism proof. Add
  `test_default_episode_stops_before_its_fourth_model_call` using untouched
  deployment defaults. Completion of default-sized ranking via authenticated
  continuation remains Task 6's scope; Task 3 alone does not close P09's
  default-episode leg.

- [ ] **3. Verify RED:** CF new modules plus `tests/test_session_context.py`.
  Pin the observed fresh-task/artifact citation mismatch with synthetic IDs, not
  private payloads copied from the dev conversation.
- [ ] **4. Implement:** assemble stage-specific instructions over one full
  normalized context/evidence projection. Preserve origin-qualified tool-call
  pairing, private continuation binding and unavailable byte markers. Short
  ownership transactions must not span artifact/model I/O. Ensure the chart and
  follow-up use the maintained gateway/publication/verification path, not a
  fixture result.
- [ ] **5. GREEN:** CF, `cg` G1, LINT, API. Assert identical catalog tokens in
  rendered requests and validators, no bare-UUID acceptance, no SDK/client
  creation on overflow.
- [ ] **6. Commit/review:** `feat: share native context and evidence across stages`.
  P02/P03/P07/P08/P09/P26/P27 are green at their named levels; P09's default-
  episode continuation is Task 6.

#### Task 4: Every model-selectable ability through the one path

**Files**

- Create `apps/api/tests/test_v6_native_abilities.py`,
  `apps/api/tests/fixtures/planning_v2/ability_transports.py`.
- Extend `apps/api/tests/fixtures/planning_v2/native_journey.py`.
- Modify `execution/admission.py`, `execution/gateway.py`,
  `capabilities/catalog.py`, `capabilities/definitions.py` only for real v6
  selection/dispatch defects found by the tests.
- Do not modify capability handlers merely to make the matrix pass.

**Interfaces**

- Model-selectable IDs: `brave_web_search`, `tavily_web_search`,
  `workspace_list_files`, `workspace_read_file`, `download_file`,
  `python_execute`, `aws_read_catalog`, `aws_read`.
- Operator/manual IDs: `sandbox_analysis`, `aws_check_connection`,
  `aws_s3_bucket_metadata`, `aws_s3_bucket_storage`.
- Plan validation accepts only model-selectable admitted capabilities; operator
  abilities remain reachable through their maintained manual/operator doors.
- No graph node calls a capability handler directly. Capability-specific test
  doubles are allowed only as external transport.

- [ ] **1. RED — model-selectable matrix:**
  `test_each_model_selectable_capability_is_plan_selectable` (parameterized over
  the eight IDs),
  `test_each_selected_capability_dispatches_through_gateway`,
  `test_capability_result_publishes_evidence_token_and_is_citable`,
  `test_unadmitted_capability_refused_at_plan_time`,
  `test_operator_only_capability_refused_as_plan_step`,
  `test_no_graph_node_dispatches_a_handler_directly`.
  For search/download/AWS use the maintained static HTTP/connector doubles; for
  workspace use the real store; for Python use the genuine `PythonArguments` and
  maintained publication path (synthetic sandbox transport only).

  ```python
  assert plan_step.capability.id == capability_id
  assert gateway_dispatches == 1
  assert published_evidence_token in context.catalog.tokens
  assert direct_handler_calls == 0
  ```

- [ ] **2. RED — operator/manual abilities:**
  `test_sandbox_analysis_remains_reachable_through_manual_door`,
  `test_aws_readiness_abilities_remain_operator_only`,
  `test_operator_observation_evidence_is_citable_when_published`,
  `test_manual_tool_api_keeps_maintained_gateway_path`.
- [ ] **3. Verify RED:** CF ability module; take the collected node-ID snapshot
  before touching capability definitions.
- [ ] **4. Implement:** resolve capability manifest schema versions 1/2/3 for
  plan selection, preserve `model_selectable=False`, and ensure the
  gateway/publication path already used by manual tools is the same one the graph
  uses. Add no per-ability graph branches.
- [ ] **5. GREEN:** CF, `cgall` (G1 must remain green, G2 matrix green), LINT,
  API. Record any capability whose real service requires credentials as
  CF-with-double only; its real service leg is G4/authorization, not a closure
  claim.
- [ ] **6. Commit/review:** `feat: route every model-selectable ability through one plan path`.
  P10 is green at G2.

### Phase 3 — Repair, waits, recovery and lifecycle

#### Task 5: Bounded evidence-backed repair

**Files**

- Create `apps/api/src/openship/runs/nodes/repair.py`; wire it in
  `conversation_graph.py`.
- Modify `runs/tasks/{repair,v6_clock,clock}.py`,
  `sandboxes/{source_versions,reports}.py`,
  `execution/python_publication.py` under `apps/api/src/openship`.
- Create `apps/api/tests/test_v6_native_repair.py`; extend `native_journey.py`
  and static response/source fixtures only as needed for reached error paths.
- Adapt current `apps/api/tests/test_python_repair_loop_v6.py` and
  `apps/api/tests/test_planning_v2_exhaustion.py` through the reviewed test map.

**Interfaces**

- Nodes: `diagnose_failure`, `prepare_repair`, `repair_stop`.
- Preserve the source-aware `failure_fingerprint`, `RepairAssessmentKey` and
  `assessment_is_current_for_claim` as freshness/integrity checks, adapted to
  the canonical plan identity and the evidence digest.
- Add `no_progress_signature(...)` as specified in §4.4. For a settled Python
  exception with parsed diagnostics, hash task/step, input digests, outcome, exit
  code, exception type and sanitized message; exclude source/version IDs,
  filenames, line numbers and per-attempt identities. Missing facts return
  `None`.
- Two distinct source byte strings with the same normalized `KeyError` prove the
  early stop. Do not add an identical-source replay mechanism.
- A repair stop publishes retained structured diagnostics and its exact limiting
  dimension without another model call.

- [ ] **1. RED:**
  `test_keyerror_fresh_diagnosis_corrected_source_same_step`,
  `test_zero_exit_wrong_mean_stays_unverified`,
  `test_default_three_attempts_no_fourth_generation_dispatch_or_source`,
  `test_second_matching_failure_stops_before_exhaustion_event`,
  `test_no_inference_budget_uses_retained_report_without_model_call`,
  `test_uncertain_dispatch_never_enters_automatic_repair`.
  Assert default pinned total equals 3, source ancestry/digests, fresh stage
  evidence key, exact counts and no broad alternative refusal accepted.
  Assert changed-source evidence fingerprints differ while equal known
  no-progress signatures match; changed input or exception message does not
  match; unavailable diagnostics cannot manufacture a match.

  ```python
  assert default_cycle_attempts == 3
  assert exhausted_dispatches == 3 and fourth_source_count == 0
  assert evidence_fingerprint_v1 != evidence_fingerprint_v2
  assert no_progress_signature_v1 == no_progress_signature_v2
  assert early_stop_dispatches == 2 and exhaustion_events_after_early_stop == 0
  ```

- [ ] **2. RED — connected G3:** `test_connected_keyerror_repair_same_step`;
  start a new conversation, run a Python step that raises `KeyError`, obtain a
  fresh diagnosis, write corrected source, execute and verify the same logical
  step. Use the maintained synthetic sandbox transport. Add the wrong-result and
  exhaustion variants. Multi-generation mechanics use the explicitly pinned
  episode; default-sized work is tested at its stop and continued
  in Task 6.
- [ ] **3. Verify RED:** CF new repair and existing repair/exhaustion modules.
- [ ] **4. Implement:** diagnose published failed report bytes through the shared
  catalog; version corrected source and retry the same logical step inside
  existing reservations/clock limits. Supported verification gates dependencies.
  Preserve redaction and honest unavailable diagnostics without altering known
  exit facts.
- [ ] **5. GREEN:** CF (including `tests/test_v6_native_repair.py`), CGALL, LINT,
  API, PG7. Count attempts, paid calls, source versions and exhaustion events
  from their own ledgers.
- [ ] **6. Commit/review:** `feat: repair native failures with bounded evidence`.
  P12/P13/P14 are green at G3.

#### Task 6: Persist waits and consume continuation authority exactly once

**Files**

- Create `apps/api/src/openship/runs/nodes/waits.py`; wire fixed wait edges.
- Modify `runs/tasks/{v6_decisions,decisions,clarification,continuation,allowances,v6_clock,routes}.py`,
  `runs/{worker,queue}.py`, `runs/sessions/{runtime,admission}.py` under
  `apps/api/src/openship`.
- Create `apps/api/tests/test_v6_native_waits.py`,
  `apps/api/tests/test_v6_native_continuation.py`.
- Adapt `apps/api/tests/test_task_allowances_v6.py` and current
  decision/continuation tests through Task 0's map.
- Extend current PG continuation/decision modules from PG7 without changing
  their ownership boundaries.

**Interfaces**

- Nodes: `prepare_wait`, `wait`, `resume_decision`; preparation allocates a
  durable request identity before the wait. `wait` calls
  `interrupt({"request_id": ...})` only; no inference, ID allocation,
  publication or execution before the interrupt.
- Public commands retain the existing authenticated `TaskDecisionCommandV2`
  binding and actions. Resume supplies only the validated committed decision
  identity.
- Keep `admit_task_successor`, `reconcile_session_resume`,
  `reconcile_wait_to_end`; adapt runtime generation and plan digest without
  reopening an origin or resetting allowance/cycle usage.

- [ ] **1. RED:**
  `test_copilot_plan_approval_executes_exact_reviewed_digest`,
  `test_clarification_fifo_wait_survives_worker_restart`,
  `test_typed_yes_cannot_grant_continuation`,
  `test_duplicate_ack_loss_creates_one_successor_and_grant`,
  `test_stale_expired_wrong_actor_command_dispatches_nothing`,
  `test_episode_successor_preserves_usage_and_source_history`,
  `test_long_wait_charges_no_active_time`,
  `test_default_sized_ranking_completes_via_bound_episode_continuation`.
  Compare counters and live owner identity before/after actual commands; replay
  returns the same successor/grant IDs, not merely the same count.

  ```python
  assert replay.successor_id == first.successor_id
  assert replay.grant_id == first.grant_id
  assert origin_status_after == origin_status_before
  assert consumed_after_wait == consumed_before_wait
  assert typed_yes_dispatches == 0
  ```

- [ ] **2. Verify RED:** CF waits/continuation; authorized PG continuation
  modules. Freeze/advance an injected clock for expiry tests; never sleep.
- [ ] **3. Implement:** use `Command(resume=committed_identity)` on the same root
  thread for a valid interrupt; `None` only for unfinished recovery; dict delta
  only at idle new input. Reconcile successor ownership before resuming the
  interrupted node; preserve current decision-expiry and hard-cap semantics.
- [ ] **4. GREEN:** CF (including waits/continuation modules), CGALL, LINT, API,
  PG7; assert request-before-interrupt durability, nonterminal parked runs
  release workers, stop preserves partial output, and a browser-independent
  duplicate command cannot add work.
- [ ] **5. Commit/review:** `feat: resume native waits with task-owned authority`.
  P15/P16 are green at G3; P09's default-episode continuation closes here.

#### Task 7: Crash reconciliation and actual PostgreSQL ownership

**Files**

- Modify `runs/sessions/{stages,reconcile,checkpointer}.py`,
  `runs/{worker,transcript,checkpoints}.py` only at current runtime boundaries.
- Create `apps/api/tests/test_v6_native_replay.py`,
  `apps/api/tests/integration/test_v6_native_replay_postgres.py`.
- Extend `apps/api/tests/integration/test_session_checkpoints_postgres.py` and
  `test_session_ownership_postgres.py`; reuse owned-schema/per-child attestation
  and barrier helpers from `apps/api/tests/fixtures/planning_v2/`.

**Interfaces**

- Existing `StageKey` fields remain exact replay identity; canonical input and
  evidence digests originate in Task 3, never a second handwritten function.
- Retain `load_committed_stage`/`commit_stage_result` and public response
  identity/outbox intent. Every side-effect boundary commits evidence before a
  checkpoint references it. Lost uncommitted output remains a charged explicit
  disposition, not a fabricated recoverable result.
- Recovery validates accepted checkpoint/head/receipt and current claim/epoch
  before loading cursor or pending writes.

- [ ] **1. RED:** parameterize
  `test_kill_after_commit_before_checkpoint_does_not_repeat_effect` over model
  stage, tool publication, wait record and final response/outbox;
  `test_changed_evidence_or_model_binding_cannot_reuse_stage`;
  `test_stale_put_and_put_writes_after_lease_expiry_have_zero_effect`;
  `test_unsettled_dispatch_remains_uncertain_without_replay`.
  Two real child processes attest their own DB/schema connections and reach
  barriers; identify the losing writer and inspect pending writes as well as
  final rows. Thread-only competition does not close P18.

  ```python
  assert child_database == "openship_test"
  assert child_schema == scope.schema
  assert committed_effect_count == 1
  assert stale_writer_pending_writes == 0
  assert uncertain_dispatch_count_after == uncertain_dispatch_count_before
  ```

- [ ] **2. Verify RED:** CF replay; selected new PG module plus current
  checkpoint/ownership modules. Attribute the earlier intermittent pending-write
  `OwnershipError`; do not rerun it until green without preserving evidence.
- [ ] **3. Implement:** reconcile authoritative committed deltas before any paid
  call; guard both saver write paths transactionally. Use the already locked
  saver interfaces, not a different checkpoint engine. Keep transactions short
  and no row locks across network calls.
- [ ] **4. GREEN:** CF (including `tests/test_v6_native_replay.py`), CGALL, LINT,
  API, PG replay module and PG7. Demonstrate one accepted lineage, exactly one
  committed effect per identity, unchanged uncertain dispatch count and no fresh
  model call for an already committed stage.
- [ ] **5. Commit/review:** `fix: reconcile native stages under fenced ownership`.
  P17/P18/P27's restart leg are green at G3.

#### Task 8: Preserve new-session lifetime and prove secrecy on failure

**Files**

- Modify `apps/api/src/openship/events/retention.py`,
  `apps/api/src/openship/workspace/maintenance.py`,
  `apps/api/src/openship/chat/lifecycle.py`,
  `apps/api/src/openship/runs/sessions/{restore,admission}.py`.
- Create `apps/api/tests/test_v6_native_lifetime.py`,
  `apps/api/tests/test_v6_native_secrecy.py`,
  `apps/api/tests/integration/test_v6_native_lifetime_postgres.py`.
- Adapt `apps/api/tests/integration/test_planning_v2_qualification_postgres.py` and
  the existing restore PG module with the new-generation case.

**Interfaces**

- Retain `validate_restored_session(...) -> SessionConsistencyReport`,
  `ensure_execution_allowed(...)` and maintained admission suspension.
- Use Task 1's native predicates consistently in cleanup/recovery. Unknown/old
  conversations are excluded; new native sessions protect full referenced
  checkpoint/transcript/evidence/artifact lifetime after terminal runs.
- Credential/privacy inventory explicitly covers config-text locals, connection
  maps, auth parse/exception rendering, child environments and public responses.
  Keep only named credential bindings, never credential values in durable state.

- [ ] **1. RED:**
  `test_terminal_run_retention_preserves_native_context_and_bytes`,
  `test_archive_during_wait_preserves_thread_and_refuses_execution`,
  `test_missing_restore_bytes_block_real_admission`,
  `test_old_active_and_terminal_data_are_untouched_by_all_sweeps`,
  `test_config_connect_auth_failure_renders_hide_sentinel`,
  `test_incompatible_private_continuation_never_enters_request_or_public_json`.
  Assert real file hashes/checkpoint data, not only row existence; use synthetic
  secret sentinels and inspect captured logs/exceptions without printing them.

  ```python
  assert checkpoint_bytes_after == checkpoint_bytes_before
  assert artifact_sha256_after == artifact_sha256_before
  assert restore_refusal_code == report.report_classes[0]
  assert admission_refusal_reason == RESTORE_BLOCKED_REASON
  assert secret_sentinel not in captured_renderings
  assert old_rows_after == old_rows_before
  ```

- [ ] **2. Verify RED:** CF lifetime/secrecy; selected owned-schema PG lifetime
  and restore modules.
- [ ] **3. Implement:** protection follows current session references, not last
  run status. Restore reporting must cause actual admission refusal; explicit
  rebuild remains audited and outside automatic recovery. Close each inventoried
  failure-render leak rather than claiming blanket secrecy.
- [ ] **4. GREEN:** CF (including lifetime/secrecy modules), CGALL, LINT, API,
  PG lifetime/restore and PG7. Preserve the old governance/evidence ledger while
  recording exactly which hygiene/lifecycle residues are now demonstrated.
- [ ] **5. Commit/review:** `fix: retain native continuity through lifecycle boundaries`.
  P20/P21 and 19F's lifecycle/hygiene residues are green at G3.

### Phase 4 — Presentation, removal, services and full qualification

#### Task 9: Coherent projections and usable browser recovery

**Files**

- Modify `apps/api/src/openship/runs/tasks/{v6_projections,routes}.py`,
  `runs/sessions/projections.py`, `events/schemas.py`, `execution/projections.py`.
- Modify `apps/web/src/{types/index.ts,services/api.ts,stores/chat.ts}`,
  `components/chat/{TaskDecision,TaskTimelineEntry,PythonOperation}.vue`,
  `views/ChatView.vue`.
- Extend `apps/web/tests/{ChatStore,PlanningV2Mount}.test.ts`;
  create `apps/api/tests/test_v6_native_public_projection.py`.

**Interfaces**

- Native public plan/step fields are projections of Task 2's canonical plan; no
  fixture-only command fields or legacy plan adapter.
- Preserve authenticated decision snapshot bindings and idempotent request IDs.
- Reuse the existing `retryLaneRefresh(operationId: string)` and
  `laneDebtForTask(taskId: string)`; add a task-scoped
  `retryTaskLaneRefresh(taskId: string)` (or reuse `retryV6Refresh` after its
  current `decisionPendingRefresh` early return no longer hides pure lane debt)
  that re-arms only lanes attributed to that task. It uses the maintained
  authenticated snapshot/lane reads and never authorizes task continuation or
  sends a decision command.
- Mount the task-scoped refresh control on `TaskTimelineEntry` when
  `laneDebtForTask(taskId) > 0`, even when no decision is open and no last result
  exists. Keep decision retry and lane-refresh semantics separate; no silent
  automatic convergence promise.

- [ ] **1. RED:**
  `test_event_snapshot_canonical_plan_parity` at API level; web cases
  `retained debt after reload has a working refresh control`,
  `retained debt without an open decision is retryable`,
  `stale overlap cannot erase newer evidence`,
  `lost decision ack retries the same request id`,
  `a metadata-only chart never renders a verified axis claim`,
  `hostile diagnostics and internal envelopes stay inert/private`.
  Mount the real ChatView/card tree and trigger the actual control; assert the
  authenticated read dispatched, debt covered by server evidence and no
  decision/grant command issued by refresh alone.

  ```typescript
  expect(retryPayload.client_request_id).toBe(firstPayload.client_request_id)
  expect(authenticatedReadCalls).toHaveLength(1)
  expect(continuationCommandCalls).toHaveLength(0)
  expect(laneDebtForTask(taskId)).toBeGreaterThan(0)
  expect(reloadedTask).toEqual(streamedTask)
  ```

- [ ] **2. Verify RED:** CF projection; from `apps/web`,
  `pnpm test:run tests/ChatStore.test.ts tests/PlanningV2Mount.test.ts`.
- [ ] **3. Implement:** fold one current projection for streaming/reload, retain
  task/run/operation linkage, bounded refresh recovery and honest status/copy.
  Distinguish delivered run, partial task and verified task; no UI consent
  inference.
- [ ] **4. GREEN:** CF, CGALL, LINT, API and WEB. Record new web test counts
  against 46/506; mounted component proof does not yet close browser P22.
- [ ] **5. Commit/review:** `feat: present native continuity and recover retained refreshes`.

#### Task 10: Remove obsolete agent execution paths without losing safety tests

**Files**

- Modify `apps/api/src/openship/runs/{dispatch,service,worker}.py`,
  `runs/tasks/{contracts,inference,state,routing,clock,projections}.py` and
  current native consumers identified by import search.
- Delete `apps/api/src/openship/runs/task_graph.py` after its algorithms are
  covered in Tasks 1-8. Remove superseded chat-agent factories/modules only when
  an import/caller inventory proves they serve agent execution alone.
- Remove automatic legacy bootstrap callers, not existing data or migration
  files. Preserve manual tool/analysis modules used by maintained tool APIs.
- Update `docs/testing/v6-native-test-transition.md` and exact test files
  approved there; create `apps/api/tests/test_v6_native_dispatch_removal.py`.
- Retire `tests/fixtures/planning_v2/journey.py`,
  `tests/test_planning_v2_journeys.py` and
  `tests/test_planning_v2_integration_journeys.py` only after the connected
  replacement covers their retained assertions. Keep the security/authority
  assertions; do not delete a test merely because it imported the old graph.

**Interfaces**

- Agent dispatch accepts only chat graph 6 plus matching runtime generation/
  state schema. Old persisted agent runs receive a non-mutating unavailable
  disposition **before claim**; they are not failed/finalized by a v6 worker.
- Generic historical message/artifact reads need no execution compatibility.
- No `ExecutionConfigV5` object is constructed by current agent admission,
  planning, execution, verification or recovery. Shared non-agent contracts
  remain only where actual manual-tool callers require them.

- [ ] **1. RED:**
  `test_native_dispatch_imports_no_legacy_agent_factory`,
  `test_worker_has_no_nested_task_graph_or_inmemory_saver`,
  `test_old_delivery_is_not_claimed_or_mutated`,
  `test_manual_tool_command_keeps_maintained_gateway_path`.
  Include executable import/call tests, not grep alone; use source/import
  inventory only as supporting evidence.

  ```python
  assert legacy_factory_calls == []
  assert nested_graph_invocations == 0
  assert unmapped_retired_test_ids == set()
  assert old_rows_after_delivery == old_rows_before_delivery
  ```

- [ ] **2. Verify RED:** CF removal module plus Task 1/8 exclusion suites; take a
  collected node-ID snapshot and compare it to Task 0's retirement map before
  deletion.
- [ ] **3. Implement:** remove obsolete routing and compatibility-only branches,
  simplifying current consumers directly. For each retired test, record the exact
  replacement node ID and observed assertion evidence in the same change.
  Missing replacement coverage blocks removal; preserving a broken v5 test just
  to hold a pass count is not the solution.
- [ ] **4. GREEN:** CF, CGALL, all implemented G3 modules (must remain green),
  LINT, API, WEB and PG7. All retained current safety tests pass; no unexpected
  collection drop or service deselection. Update reconciled count floors and
  measured code head without rewriting historical counts.
- [ ] **5. Commit/review:** `refactor: remove superseded agent execution paths`.
  P24 closes only with the reviewed map, imports and actual dispatch proof.

#### Task 11: Owned process lanes and actual broker recovery

**Files**

- Create `apps/api/tests/fixtures/planning_v2/native_stack.py`,
  `apps/api/tests/full_stack/planning_v2_process.py`,
  `apps/api/tests/integration/test_v6_native_jetstream.py`.
- Extend `apps/api/tests/fixtures/planning_v2/{pg_scope,broker,model_transport}.py`,
  `apps/api/tests/test_planning_v2_lane_selection.py`, `apps/api/tests/conftest.py`.
- Modify `apps/api/src/openship/{messaging/relay.py,runs/worker.py}` only if a
  reached current-path recovery defect needs correction; keep its test first.
- Add `apps/api/tests/test_v6_native_stack_preflight.py`.

**Interfaces**

- `NativeStack` consumes the existing owned PG scope and construction-bound
  broker provisioner. Its worker/relay/API children use real entry points,
  native generation and static SDK transport. It must never import the old
  full-stack helpers that CREATE/DROP databases.
- `planning_v2_process.py --role api|worker|relay` parses only the declared role;
  constructs the lane's known environment before startup. No ambient database
  URL, model key/profile, fixed port or dev account is inherited.
- `OPENSHIP_TEST_V6_NATIVE_JETSTREAM=1` explicitly selects the new broker file;
  additionally require the PG selector and process-env test URL. Selection
  preflight fails closed; absence of selection skips without connection.
- Use maintained `Worker.process_job`, relay failure-handoff publication and
  fetched-message delivery/ACK preparation. Fixture workers/manual ACK do not
  satisfy the qualification.

- [ ] **1. RED:**
  `test_child_env_cannot_inherit_manual_db_or_live_model`,
  `test_selected_missing_sandbox_profile_fails_before_launch`,
  `test_unselected_service_discovery_never_connects`,
  `test_failed_connect_releases_claim_and_cleans_only_recorded_resources`;
  real-broker cases `test_redelivery_after_worker_death_is_once_only`,
  `test_successor_fetched_delivery_acks_once`,
  `test_failure_handoff_uses_maintained_relay`,
  `test_expired_lease_recovers_without_duplicate_effect`.
  Snapshot foreign resources before/after, identify connection ownership by
  credential exclusivity/nonce attestation, and inspect actual ACK ownership.

  ```python
  assert live_factory_calls == []
  assert foreign_resources_after == foreign_resources_before
  assert owned_resources_remaining == []
  assert successor_ids == {expected_successor_id}
  assert acked_message_id == fetched_message_id
  ```

- [ ] **2. Verify RED:** CF preflight/lane modules. Run selected broker RED only
  with explicit service permission; otherwise record BLOCKED, never fake GREEN.
- [ ] **3. Implement:** child environment allowlist, per-child DB/schema
  attestation, static model poison, runtime marker, bounded process lifecycle,
  recorded resource cleanup and failure-safe claim release. Verify existing
  sandbox service/image readiness read-only; bind-mount drift is a reported
  prerequisite blocker, not permission to rewrite secret mounts.
- [ ] **4. GREEN:** CF, CGALL, LINT, API and selected real broker command.
  Assert no leaked lane process/broker resource; foreign resources/dev services
  unchanged. Record all credential surfaces actually exercised on failure.
- [ ] **5. Commit/review:** `test: qualify native workers on owned service lanes`.
  P19 is green at G4; P23 remains Task 12.

#### Task 12: Full connected sandbox/browser journey and close

**Files**

- Create `apps/api/tests/full_stack/planning_v2_harness.py`,
  `apps/api/tests/full_stack/test_planning_v2.py`,
  `apps/web/tests/full-stack/planning-v2.spec.ts`.
- Extend Task 11's native stack and static fixtures; use the actual OpenSandbox
  client/gateway and qualified managed image, not prewritten image/results.
- Update `docs/operations/planning-v2.md` and `docs/validations.md` with
  executable current commands and measured boundaries.

**Interfaces**

- `NativeStack.run_browser()` calls
  `OPENSHIP_FULL_STACK_PLANNING_V2=1 pnpm test:e2e:full-stack --
  tests/full-stack/planning-v2.spec.ts` from `apps/web`.
  The harness injects lane URLs/account/conversation; never manual dev
  credentials.
- The browser owns creation of its fresh conversation and uses the actual
  authenticated UI/HTTP submission. Static responses may bind runtime-generated
  citation/record IDs through the transport fixture, never seed task/plan/
  operation/verdict rows.
- Fixture expected top-five rows come from Task 2's six-row CSV; numeric checks
  and decoded image content are independently inspected. Axis answer must cite
  retained inspection, not merely say a plausible label.

- [ ] **1. RED:**
  `test_actual_chart_end_restart_ranking_axis_and_style_followup`,
  `test_actual_keyerror_repair_wrong_result_and_exhaustion`,
  `test_actual_uncertain_dispatch_has_no_automatic_replay`.
  Browser journeys: `same conversation survives END restart and reload`,
  `lost decision acknowledgement yields one successor`,
  `lane debt recovery and hostile diagnostics stay honest`.
  Assert stable root thread across runs, correct different-task membership,
  actual old artifact staging bytes, graph's own verified `END`, exact
  command/operation counts, and normalized stream==reload snapshots.

  ```python
  assert current_thread_id == initial_thread_id
  assert top_five == ["Fir", "Elm", "Dogwood", "Cedar", "Birch"]
  assert live_model_requests == 0
  assert uncertain_automatic_replays == 0
  assert actual_sandbox_output_inspections > 0
  ```

- [ ] **2. Verify RED:** selected full-stack command with explicit service
  permission; missing selected prerequisite fails. Do not use the existing
  user's conversation as setup, and do not mark component-only evidence P23.
- [ ] **3. Implement:** complete the static scripts and orchestration fixtures.
  If a product defect is reached, add the narrow regression and fix in its
  owning product module, with scope recorded and reviewed; do not patch around
  it in the fixture. Keep default ceilings visible. Split the connected base
  journey into bounded tasks/episodes rather than widen limits to fit a script.
  When an admitted episode expires mid-deliverable, the actual authenticated UI
  confirms the bound episode continuation; do not silently renew work.
- [ ] **4. GREEN:** CF changed fixtures, CGALL, LINT, API, WEB, PG7, Task 7/8
  PG modules, Task 11 real broker and full-stack/browser, sequentially. Capture
  actual package/image identities, counts, live factory count zero and owned
  teardown proofs.
- [ ] **5. Commit/review:** `test: prove native v6 continuity across sandbox and browser`.
  P23 is green at G4. No narrowed-scope close if any mandatory service/browser
  leg is unrun.

## 7. Acceptance-to-task map

| Property | Primary implementation owner | Required evidence / final owner |
| --- | --- | --- |
| P01 | Task 1 | CG0 new-conversation eligibility and HTTP→worker path |
| P02 | Task 1/3/7 | CG0 two turns/no bridge; G3 restart |
| P03 | Task 1/8/10/11 | Old-row/file fingerprints across migration, submission, scans and delivery |
| P04 | Task 1/3 | CG0 invalid interpretation; G1 axis/citation behavior |
| P05 | Task 2 | Canonical writer/reader/verifier and real PG composed worker |
| P06 | Task 2 | CG1a: product-created plan → verify → END |
| P07 | Task 3 | CG1 restart/style follow-up with exact artifact |
| P08 | Task 3 | CG1 axis answer with inspected evidence/no plan |
| P09 | Task 3/6 | G1 top-five + G3 default-episode continuation |
| P10 | Task 4 | G2 model-selectable matrix and operator/manual doors |
| P11 | Every connected task | No seeded task/plan/attempt/operation/verdict; final audit |
| P12 | Task 5 | G3 KeyError → corrected source → verified same step |
| P13 | Task 2/5 | Wrong result/zero exit/unsupported check unverified |
| P14 | Task 5/6 | Exact attempt/early-stop/exhaustion counts and continuation |
| P15 | Task 6/7 | Typed wait tests, PG restart, browser-absent resume |
| P16 | Task 6/11 | Successor identity/accounting and real delivery |
| P17 | Task 7 | Reached-barrier CF/PG kills and no uncertain replay |
| P18 | Task 7 | PG process competition, both saver paths, stale pending writes |
| P19 | Task 11 | Selected real JetStream worker/relay/ACK/lease expiry |
| P20 | Task 8 | CF/PG lifetime/restore with real bytes and admission refusal |
| P21 | Task 3/8/11/12 | Context/secrecy plus child-env/error-render/browser probes |
| P22 | Task 9/12 | Mounted web and selected browser journeys |
| P23 | Task 11/12 | Actual OpenSandbox/browser command, preflight and teardown |
| P24 | Task 0/10 | Reviewed node-ID map, import/dispatch proof and full suites |
| P25 | Task 0 | Launcher executes real tests, all-empty fails, hook reproduced |
| P26 | Task 3 | Overflow blocks before model dispatch |
| P27 | Task 1/3/7 | Complete history/tool pairs across END/restart/provider change |
| P28 | Separate | Explicitly authorized live-provider acceptance |

No row is checked off while only its lower-level half passes.

## 8. Test transition, schema and residue ledger

### 8.1 Test transition rules

Task 0 records exact node IDs before changes. Per-task retirement updates include
old node, reason it was compatibility-only, replacement node(s), retained
assertions, observed RED/GREEN and reviewer verdict. Rewrites that preserve a
security assertion are not classified as optional deletion.

Tasks 1-9 adapt their affected current-contract test constructors in the same
change. If a compatibility-only test must retire before Task 10, its Task 0 map
replacement must already pass and its reviewer must explicitly accept the
retirement. Task 10 is the final removal/import audit, not permission to leave
earlier commits with failing or silently deselected suites.

Keep current semantic/authority tests even if their setup constructs the
obsolete plan shape; rewrite their setup to the canonical contract. Retire only
tests whose requirement was to execute/read v5 as an agent.

The original API `2,890/29/0` and web `46/506` measurements remain historical.
For each new head record added/replaced/retired counts and unexpected
differences. The active gate is zero unexplained regression, nonempty execution
and replacement safety coverage—not an artificial promise that removal adds
tests.

### 8.2 Schema boundary

Only Task 1 introduces revision 048. Existing JSON plan rows support the new
canonical contract, and old generations are excluded, so do not rewrite old plan
payloads. If a later task proves a schema change is required, stop and amend its
explicit file/DDL/data-preservation scope before coding.

Old stored values and applied migration bytes stay intact. A populated owned
schema can contain old records purely to prove they remain untouched; it is not
compatibility qualification. No development migration command appears in this
plan.

### 8.3 Previous Task 19 residues and the promised missing files

| Previous gap | Required owner/result here |
| --- | --- |
| `plan_invalid` PG gate | Task 2: real canonical write→execute→verify passes; PG7 identity retained |
| Exit-5 `api-tests` governance exception | Task 0: natural hook selects/executed tests and reports genuine empty runs |
| Lost/inconsistent prior evidence/context | Task 3: same catalog, complete normalized history, actual follow-ups |
| No-progress evidence | Task 5: two distinct source versions/same normalized failure reach early stop; no new identical-source reuse authority |
| 19F lifecycle/hygiene | Task 8/7/11: reached lifecycle/error-render/child-env cases, remaining inventory explicit |
| 19G worker/relay/ACK/lease-expiry/cleanup | Task 11: real maintained doors and recorded-owned cleanup |
| 19D/19H browser/debt/order halves | Task 9/12: usable authenticated refresh plus real browser interleavings |
| Promised but absent `apps/api/tests/full_stack/planning_v2_harness.py` | Task 12 creates it and uses it |
| Promised but absent `apps/api/tests/full_stack/planning_v2_process.py` | Task 11 creates it and uses it |
| Promised but absent `apps/api/tests/full_stack/test_planning_v2.py` | Task 12 creates it and uses it |
| Promised but absent `apps/web/tests/full-stack/planning-v2.spec.ts` | Task 12 creates it and runs it |

These four files are explicit deliverables, not optional follow-ups. A final
close that leaves any of them absent is not a complete qualification.

## 9. Coordinator close and execution handoff

- [ ] Re-read the spec and verify P01-P28 at their named levels; record any
  absent leg as OPEN/BLOCKED, not qualified.
- [ ] Obtain whole-range review after Tasks 0-12. Critical/Important findings
  block qualification; preserve all previous RED/failure evidence.
- [ ] Re-measure the final committed code head: API, WEB, PG7, new PG
  replay/lifetime, broker, actual sandbox/browser; record counts, versions,
  exact commands, selection state and owned cleanup, with zero live model calls.
- [ ] Confirm one Alembic head 048 unless an approved amendment changed it,
  applied revisions unchanged, old records/files unchanged, rollout gate off,
  no v5 fallback or runtime adapter and no unreviewed test retirement.
- [ ] Confirm the connected gate (`cg`) is green at G1a and G1, the ability
  matrix at G2, every implemented PG/service-adjacent case at G3 and the real
  sandbox/browser gates at G4.
- [ ] Confirm the four promised Task 19 files exist and their selected lanes ran.
- [ ] Land one separate documentation close updating this plan, spec status,
  parent/master ledger, operations runbook and validations. Preserve the
  distinction between implementation, continuity qualification and live
  acceptance.
- [ ] If every mandatory gate passed, report **v6 continuity qualified for new
  conversations**. Otherwise report the exact incomplete properties and owners.
  Do not call the graph complete at a reduced scope.
- [ ] Stop for explicit authorization before live-provider qualification, dev
  migration/activation, cleanup, push or merge. Existing pre-push blockers
  remain required; this plan does not waive them.

## 10. Plan self-review

- Spec §§2-4 are mapped to the reuse map, the bridge removal and the single
  graph/contract/context/dispatch invariants.
- Spec §5 is mapped to Task 4's model-selectable/operator-manual split and the
  capability matrix.
- Spec §§6-8 are mapped to Tasks 2, 3, 5, 6, 7 and 8.
- Spec §9 is mapped to the gate ladder, P01-P28 and the coordinator close.
- All P01-P28 rows have implementation and final evidence owners above.
- The plan establishes a connected walking skeleton before broad capability work,
  reruns every existing connected case after each task, and forbids seeded
  task/plan/verdict success. `G1a` is named so the first planned execution is
  proved without pretending the follow-up journey is built; it never substitutes
  for full `G1`.
- Shared types/signatures are defined once and referenced consistently. The
  topology has one factory; no later task reintroduces `task_turn`.
- Planning checked current LangGraph documentation for
  [thread continuation and sync durability](https://docs.langchain.com/oss/python/langgraph/checkpointers)
  and [interrupt/resume](https://docs.langchain.com/oss/python/langgraph/interrupts).
  Execution tests must still verify these behaviors against the locked versions
  above; documentation does not replace process/ledger evidence.
- The plan specifies decisions, tests, interfaces and commands rather than
  product function bodies. No implementation or service run occurred during
  plan preparation.

**Next gate:** user review and execution confirmation. The earlier selected
sequential subagent workflow is preserved; do not start Task 0 until the user
confirms this plan captures the intended wiring and connected qualification.
