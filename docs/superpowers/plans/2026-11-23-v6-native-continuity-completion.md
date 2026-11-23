# V6-Native Continuity Completion Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the split agent implementation with one v6-native durable graph and prove complete continuity on newly created conversations.

**Architecture:** One persistent conversation graph directly owns interpretation, planning, execution, verification, repair and waits. Typed stage context supplies both the prompt and its evidence catalog; one executable plan contract connects model drafts to approved work and backend verification. Keep existing queue, model runner, gateway, artifact and accounting infrastructure; retire superseded agent execution paths without converting or modifying old conversations.

**Tech Stack:** Existing Python, FastAPI, SQLAlchemy/Alembic, LangGraph, PostgreSQL, JetStream, OpenSandbox, Vue/Pinia, Vitest and Playwright. Keep locked dependencies: LangGraph `1.2.12`, checkpoint `4.2.0`, PostgreSQL saver `3.1.2`; no upgrade is required.

**Spec:** [V6-native graph and complete conversation continuity](../specs/2026-11-23-v6-native-continuity-completion-design.md), approved for planning. Read the spec and this plan together.

**Status:** DRAFT — awaiting plan review and execution confirmation. Baseline code/docs head `caefffe`; preparing this plan changes no product code, database, test selection or running service. No unit below has started.

## Global Constraints

- V6 only for the new agent runtime: no v5 fallback, hidden run-local task graph, checkpoint conversion or compatibility adapter.
- Initial qualification uses **new conversations only**; preserve old conversations, jobs, checkpoints and artifact bytes unchanged. No bootstrap, purge or dev database mutation.
- Runtime generation is `v6-native-1`, graph version `6`, state version `2`; older graph-6 state is not compatible.
- Keep `planning_v2_enabled=False` in source and ordinary deployment defaults. Disabled admission blocks; it never chooses an older graph.
- Reuse maintained model runner, gateway, queue, outbox, artifact and authority ledgers. No second scheduler, gateway or tool-outcome store.
- Full admitted history, normalized tool exchanges and provenance; no last-N window, summary, silent clipping or provider fallback on context overflow.
- Current context/evidence is not an execution grant. Recheck scope, readiness, digest and current policy at reads/dispatch; missing bytes stay missing.
- One canonical plan writer/reader/verifier; backend-assigned task IDs, exact revision/digest approvals and immutable historical revisions.
- Three total attempts per repair cycle by default; preserve existing independent task/episode ceilings and active-time accounting. No hidden fixture widening.
- Preserve base task allowances of 32 steps, 64 tool calls, 128 model turns and
  256 generation attempts. Repair dispatch count, episode generation budget and
  per-turn provider retry count are different dimensions, never substitutes.
- No automatic replay of uncertain work, inferred consent, terminal-run reopening, duplicate grants or paid escalation after exhausted work.
- Test model responses are static, with live SDK construction poisoned. No service start, live call, dev migration or activation is authorized by plan approval alone.
- PostgreSQL tests use process-env `TEST_POSTGRES_URL`, existing `openship_test`, and owned `planning_v2_test_<32 hex>` schemas via `tests/fixtures/planning_v2/pg_scope.py`; never CREATE/DROP databases or target manual-QA `openship`.
- Every pytest invocation inherits `PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py'`; ordinary lane discovery must not touch services.
- Never run two full API lane sweeps concurrently; allow at least 600000 ms for a sweep. Web measurements use `pnpm test:run`, never watch mode.
- New migrations only; applied revision bytes remain unchanged. Task B alone owns the initial schema revision; later schema needs require a recorded plan amendment.
- Explicit-path staging and fresh scanned message files; natural hooks and staged secret scan must pass. Do not bypass a broken test gate or suppress an observed failure.
- Preserve historical results, including the PG `plan_invalid` failure and the exit-5 hook exception, until their owning units produce replacement evidence.
- Old test counts are baselines, not excuses to retain v5. Reviewed replacement coverage is required before any compatibility-test retirement.
- Update this plan with each unit's commit, RED/GREEN evidence, review verdict, observed blockers and remaining criteria. Partial progress never closes C01-C20.
- No push, merge, unrelated work deletion or cleanup of the user's old conversations.

## Review Focus

1. A file is visible but only metadata was inspected: allow citing existence, not invented axis labels/rankings; Task D pins evidence level and Task F pins actual reads.
2. A queued old/experimental-v6 job survives deployment: worker, relay and retention must leave it untouched rather than claim/finalize/purge it; Tasks B/J/L pin zero mutations.
3. A valid-looking response belongs to an earlier stage/evidence/model binding: reject reuse before dispatch; Tasks D/I pin exact stage keys and barriers.
4. An output does not yet have an artifact UUID during planning: use declared producer-step aliases and resolve actual committed outputs during verification; Tasks C/F pin it.
5. A lost acknowledgement or overlapping read occurs while the browser is closed/reloaded: preserve evidence and command identity, settle once, expose usable bounded refresh recovery; Tasks H/K/N pin it.

---

## 1. File and responsibility map

Paths below are repository-relative. In the compact responsibility table,
`runs/` abbreviates `apps/api/src/openship/runs/` and `tests/` abbreviates
`apps/api/tests/`. Task Files lists spell out test paths; grouped product paths
explicitly name their `apps/api/src/openship` base. These are responsibilities,
not permission to rewrite unrelated contents of the listed files.

| Owner | Create/replace | Responsibility and existing integration points |
| --- | --- | --- |
| A | `docs/testing/v6-native-test-transition.md` | Reviewed old-test replacement inventory; repair `apps/api/scripts/run_selected_tests.py` and `testselect.py`, not hook bypasses. |
| B | `apps/api/src/openship/runs/sessions/eligibility.py` | New-generation boundary; `chat/models.py`, `chat/routes.py`, inbox/queue, relay and retention predicates; migration 048. |
| C | Replace executable models in `runs/tasks/v6_contracts.py` | Canonical plan/draft/output selectors; update state, verification, input, decision and projection consumers. |
| C/D | `runs/sessions/evidence.py` | C defines citation contract types used by plan validation; D implements the scoped catalog/context builder and indexed history. |
| E | `runs/nodes/{__init__,interpretation,publication}.py` | Direct graph/worker ordinary-answer path; strict interpretation and truthful no-dispatch failure. |
| F | `runs/nodes/{planning,execution}.py` | Canonical planning, exact inputs, dispatch, output verification and satisfied completion. |
| G | `runs/nodes/repair.py` | Evidence-bound diagnosis, corrected source and bounded same-step repair. |
| H | `runs/nodes/waits.py` | Side-effect-free interrupt, authenticated resume, successors and cumulative accounting. |
| I | Extend `sessions/{stages,reconcile,checkpointer}.py` | Crash reconciliation and process-verified saver ownership; not a second persistence layer. |
| J | Existing retention/archive/restore modules | New-session lifetime and old-data exclusion; failure-path secrecy. |
| K | Existing web types/store/cards | Canonical current projections and honest, operable refresh recovery. |
| L | Remove superseded agent factories/bridge | Current-only dispatch and reviewed test retirement; leave manual tool APIs intact. |
| M | `tests/fixtures/planning_v2/native_stack.py`, `tests/full_stack/v6_native_process.py` | Isolated real-service process harness and actual-worker broker qualification. |
| N | `tests/full_stack/test_v6_native_continuity.py`, `apps/web/tests/full-stack/v6-native-continuity.spec.ts` | Mandatory connected OpenSandbox/browser journey and final acceptance ledger. |

`runs/nodes/` is a small package, not a plugin registry. `conversation_graph.py`
has fixed named edges and imports its node factories directly. Preserve
`build_conversation_graph(checkpointer, *, runtime_factory)` as the sole current
agent factory. The actual worker never constructs `InMemorySaver`.

### Shared interfaces locked by this plan

- B: `RUNTIME_GENERATION = "v6-native-1"`; `STATE_VERSION = 2`.
- B: `require_native_conversation(db: Session, *, conversation_id: UUID) -> Conversation`;
  `native_conversation_predicate() -> ColumnElement[bool]`. Both live in
  `sessions/eligibility.py`; the former is a read/validate operation, never an import.
- C: `TaskPlanV2`, `TaskStepV2`, `PlanDraft`, `StepDraft`, `StepOutputRef` in
  `tasks/v6_contracts.py`; `validate_plan_draft(draft: PlanDraft, *, task_id: UUID, revision: int, execution: ExecutionConfigV6, catalog: EvidenceCatalog) -> TaskPlanV2`
  in `tasks/inference.py`.
- C: `EvidenceRef`, `EvidenceCatalog` and `EvidenceReferenceError` are defined
  in `sessions/evidence.py`; D builds populated catalogs from authorized records.
  `EvidenceCatalog.refs` is `tuple[EvidenceRef, ...]`, with unique token identity.
- D: `StagePurpose = Literal["interpret","answer","plan","execute","verify","diagnose"]`;
  `StageContext` and `build_stage_context(db: Session, *, state: ConversationState, runtime: SessionRuntime, purpose: StagePurpose, input_ref: str | None = None) -> StageContext`
  in `sessions/context.py`.
- D: `StageContext` is frozen and contains `request: ModelRequest`,
  `catalog: EvidenceCatalog`, `input_digest: str`, `evidence_digest: str`,
  `model_binding: str`, `entry_ids: tuple[UUID, ...]`, `input_frontier: int`.
  Its request already passed context-size admission.
- D: `commit_stage_input(db: Session, *, key: StageKey, context: StageContext) -> str`
  in `sessions/stages.py` appends an immutable input receipt to the existing
  stage-record ledger. It records entry/evidence references, digests, frontier,
  plan identity and model binding, not credentials or a second transcript.
  The receipt has a separate input-purpose identity and is not a completed
  generation result. `build_stage_context(..., input_ref=...)` reconstructs
  exactly that admitted snapshot and checks its digests before reuse.
- D: `EvidenceCatalog.require(token: str, *, inspected: bool = False) -> EvidenceRef`.
  Unknown/stale/foreign tokens raise a typed `EvidenceReferenceError`, without raw
  provider/credential details.
- E: `Interpretation` in `nodes/interpretation.py` has classification
  `informational|clarification|task|blocked`, explanation, citation tokens and
  missing-information fields. Invalid envelopes are not `Interpretation("task")`.
- E: Each node module exports
  `build_nodes(*, runtime_factory: Callable[[], SessionRuntime]) -> dict[str, Callable[[ConversationGraphState], dict]]`.
  They perform owned ledger transitions, then return serializable graph deltas.
- E: `SessionRuntime` exposes the existing claim, execution, model config,
  session factory and scoped clients, plus `run_stage(context: StageContext, *, key: StageKey) -> StageResult`.
  E initially wires this to existing stage storage; I qualifies every crash boundary.
- F/G/H: Cursor vocabulary in `sessions/state.py` names `run_id`, optional
  `task_id`, `plan_revision`, `step_id`, `attempt`, `stage_key`, `decision_id`,
  `stage`, `stage_input_ref`; no permission grants or database/client objects.
- M: `NativeStack` exposes `api_url`, `web_url`, `scope`, `broker`, `artifact_root`,
  `call_log`; methods `start()`, `restart_worker()`, `run_browser() -> CompletedProcess`,
  `stop()`. Only lane-owned resources are affected.

Types omitted from signature annotations above are the existing `UUID`,
`Session`, `ExecutionConfigV6`, `ConversationState`, `SessionRuntime` and
`StageKey` types, not new interchangeable dictionaries.

## 2. Execution, review and evidence protocol

Use the previously selected sequential subagent method if confirmed at plan
review: exactly one implementer or reviewer in flight. Preserve the recorded
implementer `strata/qwen3.8-flash-next-coder-iq1_m` and reviewer
`openai/gpt-6.1-terra` choices unless the user changes them. Check availability
at execution time; stop rather than silently substitute a model. Do not launch
agents while preparing/reviewing this plan.

Each unit below is a review boundary. Its implementer reads the spec, Global
Constraints, shared interfaces, predecessors' verified evidence and its own
task. A fresh reviewer checks spec scope, test reach/non-vacuity, replacement
coverage and credential/resource safety before the next dependent unit starts.
Controller measurements are distinct from implementer claims. Final review
covers the entire range, not a stack of inferred unit approvals.

For every unit, record three different states: implemented, locally verified,
and required service evidence. A blocked service gate can leave a commit
landed but the unit/property OPEN. Do not exhaust a fix budget and relabel a
missing acceptance leg as optional.

Every commit step below means: update this plan's verified evidence; stage only
the task's explicit paths; scan staged changes; write a fresh message file in
`/tmp/opencode`; scan that exact file immediately before `git commit --file`.
Hooks run normally. Never use `git add -A`, amend or `--no-verify`.

### Verification commands

Run API commands from `apps/api`. Define these shell helpers in the execution
shell; every direct/subprocess pytest also inherits the same ignore option:

```bash
export PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py'
cf() {
  env -u TEST_POSTGRES_URL uv run pytest -q \
    -m 'not postgres and not provider_live and not full_stack and not jetstream' "$@"
}
pg() {
  OPENSHIP_TEST_PLANNING_V2_POSTGRES=1 uv run pytest -q -m postgres "$@"
}
```

- `CF`: `cf <the unit's listed credential-free modules>`; zero failures.
- `API`: `env -u TEST_POSTGRES_URL uv run python scripts/run_selected_tests.py --full-lane`;
  zero failures, nonzero executed tests, counts reconciled through the A inventory.
- `LINT`: `uv run ruff check .` from `apps/api`; keep root's seven pre-existing
  findings separately attributed, never call root lint clean.
- `WEB`, from `apps/web`: `pnpm test:run`, `pnpm typecheck`, `pnpm build`;
  zero failures and no watch process left behind.
- `PG7`: `pg` followed by these exact modules, preserving their identity:
  `tests/integration/test_session_checkpoints_postgres.py`,
  `test_session_ownership_postgres.py`, `test_task_continuation_postgres.py`,
  `test_task_continuation_decisions_postgres.py`,
  `test_planning_v2_migration_postgres.py`, `test_session_restore_postgres.py`,
  `test_v6_composed_worker_postgres.py` (all under the same integration directory).
  Baseline is 1 failed/52 passed. C/F/H/I must make the real composed path pass;
  do not xfail, deselect or silently replace that test.
- New PG modules use `pg <module>` only after service permission and safe
  process-env `TEST_POSTGRES_URL` preflight.
- Broker: `OPENSHIP_TEST_PLANNING_V2_POSTGRES=1 OPENSHIP_TEST_V6_NATIVE_JETSTREAM=1
  uv run pytest -q -m jetstream tests/integration/test_v6_native_jetstream.py`;
  M defines/preflights the new `OPENSHIP_TEST_V6_NATIVE_JETSTREAM=1` selector explicitly.
- Full stack: `OPENSHIP_FULL_STACK_PLANNING_V2=1 uv run pytest -q -m full_stack
  tests/full_stack/test_v6_native_continuity.py`. The process harness launches
  the dedicated web full-stack command, never the manual dev UI.
- Schema: from `apps/api`, `uv run alembic --config alembic.ini heads`.
  After B expect exactly `planning048 (head)` and 48 revision files.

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

Test assertions below use test-local observations or the unit's declared
fixture/interfaces; they are required invariants, not product implementation
bodies. Each unit supplies the surrounding setup in its own test module.

## 3. Dependency order and progress

This is one connected replacement, not parallel independent subsystems.

| Unit | Deliverable | Depends on | Status |
| --- | --- | --- | --- |
| A | Truthful test gate and retirement inventory | approved plan | not started |
| B | New-generation/data-isolation boundary | A | not started |
| C | Canonical executable plan and verifier agreement | B | not started |
| D | Complete context, indexed exchanges and citation catalog | C | not started |
| E | Durable native ordinary-chat graph/worker | D | not started |
| F | Native task planning, exact inputs and verified END | E | not started |
| G | Bounded evidence-backed repair | F | not started |
| H | Durable waits, grants and successors | G | not started |
| I | Crash replay and PG ownership proof | H | not started |
| J | Lifetime, restore and secrecy qualification | I | not started |
| K | Current API/browser parity and refresh recovery | J | not started |
| L | Remove obsolete agent paths and retire mapped tests | K | not started |
| M | Owned real-service harness and broker recovery | L | not started |
| N | Connected actual-sandbox/browser acceptance | M | not started |

### Task A: Make test selection a real gate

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
  credential-free guard module when known, otherwise the full credential-free lane.
- An entire selected/sharded run with no executed tests fails. Empty individual
  shards are harmless only when another shard executed tests and all real exits
  succeeded.

- [ ] **1. RED:** add `test_service_only_selection_runs_credential_free_guard`,
  `test_all_empty_shards_fail`, `test_one_empty_shard_with_real_passing_tests_succeeds`,
  `test_markdown_only_skip_is_explicit`, and `test_native_nodes_map_to_their_tests`.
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
  retire-compatibility-only; each proposed retirement names a replacement
  node ID, owning unit and retained safety assertion. Review inventory before
  any removal. Never retire the real composed-worker `plan_invalid` regression.
- [ ] **4. GREEN:** CF modules, LINT, and one API sweep; reproduce the hook on
  a service-only staged change in a disposable test repository using the real
  launcher entry point. The launcher deliberately resolves its own index, so
  do not assume an inherited temporary GIT_INDEX_FILE overrides that behavior.
  Prove the ordinary index is unchanged. Record real gate success as the
  resolution of the old governance exception, preserving its history.
- [ ] **5. Commit/review:** `fix: make native agent test gates execute real checks`.
  Accept only if no production behavior changed and the selection guard is real.

### Task B: Enforce the new-conversation boundary before mutation

**Files**
- Create `apps/api/alembic/versions/048_v6_native_runtime_generation.py`.
- Modify `apps/api/src/openship/chat/{models,routes,schemas}.py`.
- Create `apps/api/src/openship/runs/sessions/eligibility.py`.
- Modify `runs/sessions/{models,admission,ownership,checkpointer}.py`,
  `runs/inbox/{admission,promotion}.py`,
  `runs/{routes,service,queue,worker}.py`, `execution/admission.py`,
  `messaging/relay.py`, `events/retention.py`
  under `apps/api/src/openship`.
- Modify `apps/api/src/openship/runs/tasks/v6_contracts.py` for the admitted
  runtime-generation field.
- Create `apps/api/tests/test_v6_native_eligibility.py`,
  `apps/api/tests/integration/test_v6_native_generation_postgres.py`; adapt only the
  current-admission test families listed in A.
- Extend `apps/api/tests/conftest.py` so new PG modules own their schema and do
  not trigger the global SQLite Alembic subprocess.
- Register `owned_planning_v2_scope` in `apps/api/pyproject.toml`; mark native
  service modules with it. `conftest.py` skips its global SQLite setup only
  for that explicit owned-scope marker, not for an unchecked naming convention.

**Interfaces**
- Migration `revision="planning048"`, `down_revision="planning047"`:
  nullable `conversations.agent_runtime: String(32)`, **no server default or
  UPDATE/backfill**; widen the session state-version CHECK to allow 1 and 2
  without changing old values. ORM matches. New native sessions use 2 only.
- Server-created new conversations receive `agent_runtime="v6-native-1"`;
  never accept that marker as an unchecked client update. Creating a conversation
  while execution is disabled remains allowed; agent submission then blocks.
- `require_native_conversation` raises HTTP 409 code `conversation_runtime_unavailable`
  for null/unknown generation. With the rollout gate off, new agent submission
  returns HTTP 503 code `planning_v2_disabled`. Both precede Message/inbox writes.
- ExecutionConfigV6 gains required `runtime_generation: Literal["v6-native-1"]`;
  a session must have graph 6/state 2 and match its eligible conversation.
- Pin episode limits from the current native deployment/LoopLimits resolution,
  lowering only; do not use legacy TaskLimits upper bounds or a repair-cycle
  attempt count to manufacture that snapshot. Without operator episode sizing,
  preserve LoopLimits defaults (2 tools, 3 model turns, 3 generations, 4000
  per-request output tokens, 12000 total output tokens). Longer work must use
  H's bound episode continuation, not a test-only increase.

- [ ] **1. RED:** `test_new_conversation_gets_server_generation`,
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

- [ ] **2. Verify RED:** CF eligibility module; selected owned-schema PG module
  for CHECK/migration behavior. Missing service leaves this gate OPEN.
- [ ] **3. Implement:** enforce generation at public submission before persistence,
  inbox promotion, exact claims, worker, relay selection and background recovery/
  retention, with matching native state-version guards. Do not create a session
  merely because none exists. Keep manual non-agent tool APIs functional on
  eligible new conversations; requests/jobs targeting old conversations must
  still refuse without writes, not become a back door to modifying them.
  Derive execution configuration directly as v6, not via an ExecutionConfigV5
  temporary object. Until E installs the new worker graph, native execution
  must block explicitly rather than call the old bridge.
- [ ] **4. GREEN:** CF, PG generation module, LINT, API; verify one head 048 and
  byte-identical applied revisions 001-047. Run a populated owned-schema upgrade
  from 047, without mutating old row values. Never migrate the dev DB.
- [ ] **5. Commit/review:** `feat: isolate native v6 admission to new conversations`.
  C18 is only provisionally covered until J/L/M exercise all background paths.

### Task C: Make the executable plan one current contract

**Files**
- Modify `apps/api/src/openship/runs/tasks/{v6_contracts,contracts,inference,state,v6_state,v6_verification,verification,inputs,v6_decisions,v6_projections}.py`.
- Modify `apps/api/src/openship/runs/tasks/task_context.py` for current plan
  identity, and `apps/api/src/openship/sandboxes/source_versions.py` only for canonical plan reads.
- Create contract types in `apps/api/src/openship/runs/sessions/evidence.py`;
  C uses synthetic catalog entries for unit validation; D supplies real scoped
  record population. This avoids a dependency on D's not-yet-written builder.
- Modify `apps/api/src/openship/runs/tasks/clock.py` and
  `apps/api/src/openship/runs/budget.py` only to bind existing current budgets
  to their proper independent dimensions, not to change default allowances.
- Create `apps/api/tests/test_v6_native_plan.py`,
  `apps/api/tests/test_v6_native_plan_verification.py`.
- Adapt `apps/api/tests/test_task_v6_contracts.py`, `apps/api/tests/test_task_verification_v6.py` and
  current schema-2 fixture constructors through A's map; no seeded fixtures
  count as C06.

**Interfaces**
- Extend the current `TaskPlanV2` in place; do not add `TaskPlanV3` or a v1→v2
  runtime adapter. Fields: `schema_version=2`, `task_id`, `revision`, `goal`,
  `summary`, `constraints`, `steps`; canonical digest is SHA-256 of canonical
  JSON excluding any computed digest field. Status lives in the ledger.
- `TaskStepV2`: `id`, `title`, `intent`, `dependencies`, `capability: CapabilityRef`,
  optional `profile_id`, `input_bindings`, `output_aliases`, `completion_criteria`.
  `PlannedInput` has backend-derived `binding_id`, artifact citation token and
  nonempty reason. Derive binding ID from task/revision/step/artifact/digest;
  materialize authority through the existing binding door before dispatch.
- `StepOutputRef(step_id: str, alias: str)` is a tagged selector, not an artifact
  UUID. Criterion evidence accepts existing `EvidenceBinding` or a StepOutputRef.
  Verifier resolves selectors to actual committed outputs of the named step.
- `PlanDraft`/`StepDraft` mirror model-controlled fields but exclude task IDs,
  digests, ledger status and binding IDs; capability selection is an admitted ID.
  Reject unknown fields, unordered/cyclic dependencies, duplicate IDs/aliases,
  foreign inputs and unsupported criterion kinds.
- `validate_plan_draft(...)` resolves references from execution/catalog, derives
  binding IDs and returns TaskPlanV2. State writer/reader accept this type only
  for native tasks; update every current consumer in this same unit.
- `canonical_plan_bytes(plan: TaskPlanV2) -> bytes` in `v6_contracts.py` supplies
  the one canonical JSON encoding. Store exactly those bytes as plan JSON and
  hash those bytes for approvals, reads and verification; do not mix raw JSON
  hashing with a different model-dump ordering. Draft criteria use catalog
  tokens or StepOutputRef; backend constructs final EvidenceBinding values.
- Do not clamp episode/lifetime generations to the repair-cycle size or
  `RunLimits.max_attempts`: that field bounds retries within a model turn.
  Every physical call still charges the admitted episode and task allowance;
  expiry and hard caps remain independent. Preserve all numeric defaults.

- [ ] **1. RED:** `test_draft_roundtrips_through_writer_executor_verifier`,
  `test_output_alias_requires_no_future_uuid`, `test_approval_digest_matches_execution`,
  `test_referenced_step_cannot_disappear`, `test_unsupported_check_cannot_pass`,
  `test_empty_required_checks_do_not_verify_output`,
  `test_repair_provider_retry_and_episode_limits_are_independent`.
  Assert stored `schema_version == 2`, loaded plan equals validated plan and
  exact digest equality through approval/verification; tamper bytes and expect
  the specific integrity refusal.

  ```python
  assert json.loads(stored_plan_json)["schema_version"] == 2
  assert loaded_plan == validated_plan
  assert approved_digest == executed_digest == verified_digest
  assert output_selector.alias == "chart"
  ```

- [ ] **2. Verify RED:** CF new modules plus the two adapted contract/verifier
  modules; demonstrate the current writer/verifier incompatibility, not an
  unrelated missing import.
- [ ] **3. Implement:** rebuild capability/profile refs and reserve exact input
  identities server-side. Preserve the existing deterministic/semantic verifier
  algorithms over backend-resolved bytes. Do not require a new universal
  validation framework or change source replay authority.
- [ ] **4. GREEN:** CF, LINT, API and PG7 measurement. Record any remaining
  composed-worker failure as F-owned; C cannot claim C06 until the actual graph
  writes and executes this plan in F.
- [ ] **5. Commit/review:** `refactor: unify native executable plan contracts`.
  No new schema revision; data is stored in existing immutable plan JSON rows.

### Task D: Build complete, coherent stage context and evidence

**Files**
- Extend `apps/api/src/openship/runs/sessions/evidence.py` with scoped record
  resolution; its strict types were introduced in C.
- Modify `runs/sessions/{state,context,history,stages}.py`, `runs/transcript.py`,
  `execution/{publication,python_publication}.py` under `apps/api/src/openship`.
- Create `apps/api/tests/test_v6_native_context.py`,
  `apps/api/tests/test_v6_native_evidence.py`, `apps/api/tests/test_v6_native_history.py`.
- Adapt `apps/api/tests/test_session_context.py` and current session-history tests through A.

**Interfaces**
- `EvidenceRef` fields: token, kind `artifact|operation|message|report`, record
  UUID, optional digest, availability `metadata|inspected|missing`, producer
  run/operation IDs. Tokens are typed and origin-bound: artifact/report tokens
  include immutable digest; operations include result digest; message tokens
  include message UUID. Byte inspection changes evidence availability/digest.
- `build_stage_context(...)` returns the shared StageContext; stable canonical
  sorting determines its input/evidence digests and exact model binding.
- Transcript/operation commits index normalized messages into SessionEntry
  in the same owned transaction, with replay-safe IDs. Extend the existing
  append/read functions rather than create another writable transcript.
- `ConversationState` uses state version 2, retains task/artifact/stage refs and
  admitted frontier, and has one current ExecutionCursor. Projection must not
  strip tool calls/results to a role/content history string.
- Keep inbox `input_frontier` distinct from `applied_entry_sequence` (initially
  -1). A tool result committed after a later user message was queued is still
  included for the active admitted episode; that later user message is not.
  Never compare these two sequence spaces as though they were one timestamp.
- Commit a stage-input receipt before a paid stage. Reconstructing from that
  receipt excludes the stage's own subsequently appended response; otherwise
  a checkpoint-lag replay would change its own input digest and pay again.

- [ ] **1. RED:** `test_prior_artifact_prompt_token_validates_in_same_catalog`,
  `test_metadata_is_not_inspection`, `test_capability_name_is_not_evidence`,
  `test_foreign_or_changed_digest_token_is_refused`,
  `test_complete_tool_pairs_survive_end_and_provider_change`,
  `test_replayed_entry_is_noop_conflict_is_integrity_error`,
  `test_later_queued_input_is_excluded`, `test_tool_result_after_queued_input_is_included`,
  `test_stage_input_receipt_excludes_its_own_later_response`,
  `test_overflow_has_zero_model_calls`.
  A metadata-only chart can satisfy `require(token)` but must fail
  `require(token, inspected=True)`; full request exceeds a deliberately tiny
  limit without dropping the first message.

  ```python
  assert rendered_tokens == frozenset(ref.token for ref in context.catalog.refs)
  with pytest.raises(EvidenceReferenceError):
      metadata_catalog.require(chart_token, inspected=True)
  assert overflow_model_calls == 0
  assert normalized_call_ids == normalized_result_ids
  ```

- [ ] **2. Verify RED:** CF new modules plus `tests/test_session_context.py`.
  Pin the observed fresh-task/artifact citation mismatch with synthetic IDs,
  not private payloads copied from the dev conversation.
- [ ] **3. Implement:** assemble stage-specific instructions over one full
  normalized context/evidence projection. Preserve origin-qualified tool-call
  pairing, private continuation binding and unavailable byte markers. Short
  ownership transactions must not span artifact/model I/O.
- [ ] **4. GREEN:** CF, LINT, API; assert identical catalog tokens in rendered
  requests and validators, no bare-UUID acceptance, and no SDK/client creation
  on overflow.
- [ ] **5. Commit/review:** `feat: share native context and evidence across stages`.
  C02/C03/C17 remain open at process/browser levels until I/N.

### Task E: Replace the ordinary-chat graph and worker path

**Files**
- Create `apps/api/src/openship/runs/nodes/{__init__,interpretation,publication}.py`.
- Rewrite `runs/conversation_graph.py`; modify `runs/sessions/runtime.py`,
  `runs/{worker,dispatch}.py`, `providers/errors.py` under `apps/api/src/openship`.
- Create `apps/api/tests/fixtures/planning_v2/native_journey.py`,
  `apps/api/tests/test_v6_native_graph.py`, `apps/api/tests/test_v6_native_worker.py`.
- Adapt `apps/api/tests/test_conversation_graph.py` and existing worker current-generation
  constructors using A's reviewed mapping.

**Interfaces**
- Factory nodes: `entry_reconcile`, `prepare_stage`, `interpret`, `answer`,
  `publish_final`, `finish`; fixed routes, one durable root graph. F/G/H add the declared task
  nodes, not another graph invocation.
- `prepare_stage` commits D's input receipt and returns cursor stage key/input
  ref, then sync durability checkpoints that cursor **before** the paid node.
  Every model-assisted node uses this fixed preparation boundary. Recovery
  consumes the saved receipt/key, not a fresh snapshot containing its own result.
- `run_stage` uses exact StageKey plus D's digests/model binding to load a
  committed result before the maintained model runner; appends normalized
  transcript and stage result before checkpoint publication.
- Interpretation gets one correction, i.e. at most two physical generations for
  that stage, each charged. Exhaustion code `interpretation_invalid` or
  `evidence_reference_invalid` is a no-dispatch response, never task fallback.
- `NativeJourney` fixture authenticates through existing test auth, creates a
  project/conversation via application HTTP, submits messages through real
  inbox admission and runs `Worker.process_job` over the resulting command.
  It may replace SDK/external-data transport only. No seeded task/plan/verdict.
  Expose `submit(text)`, `drain()`, `snapshot()`, `restart_worker()`,
  `requests`, `live_factory_calls`, and `ledger()` for read-only assertions.
- `NativeJourney` defaults to unmodified admitted deployment limits. For F/G
  mechanics only, `scenario="operator-sized"` explicitly supplies an admitted
  operator episode with 8 tools, 16 model turns, 16 generation attempts,
  4000 per-request/48000 total output tokens. Assert those exact pinned values;
  never change repair-cycle total 3 or task-base allowance. These tests are
  labeled non-default-episode evidence. H/N also prove untouched episode
  defaults pause and continue correctly.

- [ ] **1. RED:** `test_worker_ordinary_followup_uses_same_session_thread`,
  `test_invalid_interpretation_never_mints_task_or_dispatch`,
  `test_native_worker_never_builds_inmemory_saver`,
  `test_new_episode_clears_transients_not_entries`,
  `test_gate_off_never_calls_legacy_factory`.
  Drive two HTTP turns and assert first answer occurs in the second model
  request; `task_rows == operations == 0` for informational replies.

  ```python
  assert first_thread_id == second_thread_id == str(session_id)
  assert first_public_answer in second_request_text
  assert invalid_interpretation_task_count == invalid_interpretation_dispatches == 0
  assert live_factory_calls == []
  ```

- [ ] **2. Verify RED:** CF native graph/worker modules; test the real worker
  branch, not FakeClients with `task_turn` removed.
- [ ] **3. Implement:** remove `Clients.task_turn` and
  `invoke_task_lifecycle` runtime bridge now. Worker invokes the single graph
  with its guarded saver, root session thread, new-input delta and sync
  durability. Reuse public-response identity/outbox publication. Until F/H
  wire their routes, explicit unsupported task/wait outcomes must be truthful,
  gated and marked incomplete; never fall back to v5.
- [ ] **4. GREEN:** CF, LINT, API and the B old-row exclusion cases. Inspection-
  supported ordinary answers require no dummy plan; missing evidence stays
  explicit. Record unfinished task paths as F/G/H-owned, not whole-graph success.
- [ ] **5. Commit/review:** `feat: run native conversation nodes on the durable worker`.

### Task F: Execute a native plan to verified END and reuse exact inputs

**Files**
- Create `apps/api/src/openship/runs/nodes/{planning,execution}.py`.
- Modify `runs/{conversation_graph,worker}.py`, `runs/tasks/{inference,state,inputs,v6_verification,v6_projections}.py`,
  `execution/admission.py`, `sandboxes/tool.py::prepare_execution` under `apps/api/src/openship`.
- Extend `apps/api/tests/fixtures/planning_v2/native_journey.py`.
- Create `apps/api/tests/test_v6_native_tasks.py`, `apps/api/tests/test_v6_native_artifact_followup.py`,
  `apps/api/tests/fixtures/planning_v2/data/wages.csv`,
  `apps/api/tests/fixtures/planning_v2/responses/native-wages.json`.
- Update `apps/api/tests/integration/test_v6_composed_worker_postgres.py` only to use the
  current contract/runtime fixture; preserve its tested production-worker door
  and strengthen its original assertions rather than deleting the failing leg.

**Interfaces**
- Nodes: `draft_plan`, `publish_plan`, `select_step`, `prepare_attempt`,
  `dispatch`, `inspect_result`, `verify`, `finish_task`.
- A new task gets server candidate identity
  `uuid5(session_id, "task:" + str(admitted_message_id))`. Replaying that input
  reuses the identity; only publication of a validated canonical plan creates
  its TaskRecord/membership through the maintained writer. Informational or
  invalid-interpretation turns create no task. Existing-task continuation is
  selected solely by H's validated command, not a model-supplied task UUID.
- `planning.py` uses C's draft validator and same StageContext/citation catalog;
  `execution.py` uses current TaskExecutionContext and maintained
  `bind_workspace_reads_for_step`, gateway dispatch/publication and verifier.
- Add `resolve_step_outputs(db, *, task_id: UUID, plan_revision: int, step_id: str) -> dict[str, EvidenceBinding]`
  in `tasks/v6_verification.py`; only committed owned outputs resolve aliases.
- `wages.csv` columns `city,wage`; rows Alder/10, Birch/20, Cedar/30, Dogwood/40,
  Elm/50, Fir/60. Expected descending top five: Fir, Elm, Dogwood, Cedar, Birch.
  Test parses the stored CSV independently, not a scripted model assertion.
- A later different deliverable gets a fresh task via the product; never clone
  an earlier task's grants/usage. Earlier artifact use creates exact current
  task/step/plan bindings through the maintained doors.

- [ ] **1. RED:** `test_planner_worker_verifier_reach_verified_end`,
  `test_top_five_reads_exact_prior_csv_without_upload_or_download`,
  `test_axis_answer_uses_inspected_evidence_without_plan`,
  `test_missing_axis_evidence_is_read_or_reported_missing`,
  `test_new_task_shares_context_not_authority`,
  `test_changed_bytes_between_plan_and_dispatch_refuse`.
  Assert real plan rows originate in model draft publication, zero task/plan
  fixture seeding, exact artifact/digest and upload bytes, independently
  computed ranking, and graph's own verified END.
  Use the explicit operator-sized scenario for this multi-stage mechanism
  proof. Add `test_default_episode_stops_before_its_fourth_model_call` using
  untouched deployment defaults. Completion of that default-sized ranking
  via authenticated continuation remains H/N-owned; F alone cannot close C05.

  ```python
  assert stored_plan.schema_version == 2
  assert task_status == "completed" and required_verdicts == {"passed"}
  assert actual_top_five == ["Fir", "Elm", "Dogwood", "Cedar", "Birch"]
  assert staged_input_sha256 == producer_csv_sha256
  assert followup_download_requests == 0
  ```

- [ ] **2. Verify RED:** CF task/follow-up modules and authorized PG composed
  worker module; capture the original `plan_invalid` before replacing the
  incompatible product path.
- [ ] **3. Implement:** canonical capability/profile resolution and typed output
  checks, exact committed workspace read→binding→staging path, final satisfaction
  assessment and immutable verified output refs. A zero exit or chart alone
  cannot complete a goal. Standard auto mode proceeds within scope; copilot
  approval uses H's bound wait path before its own acceptance closes.
- [ ] **4. GREEN:** CF, LINT, API, PG7. Required PG composed-worker test now
  passes through the real new writer/verifier with zero bypasses; if not, leave
  F/C06 OPEN. Keep successor/repair waits explicitly H/G-owned.
- [ ] **5. Commit/review:** `feat: complete native plans with exact artifact continuity`.

### Task G: Diagnose and repair through the maintained evidence path

**Files**
- Create `apps/api/src/openship/runs/nodes/repair.py`; wire it in `conversation_graph.py`.
- Modify `runs/tasks/{repair,v6_clock,clock}.py`, `sandboxes/{source_versions,reports}.py`,
  `execution/python_publication.py` under `apps/api/src/openship`.
- Create `apps/api/tests/test_v6_native_repair.py`; extend `native_journey.py`
  and static response/source fixtures only as needed for reached error paths.
- Adapt current `apps/api/tests/test_python_repair_loop_v6.py` and
  `apps/api/tests/test_planning_v2_exhaustion.py` through the reviewed test map.

**Interfaces**
- Nodes: `diagnose_failure`, `prepare_repair`, `repair_stop`.
- Preserve the source-aware `failure_fingerprint`, `RepairAssessmentKey` and
  `assessment_is_current_for_claim` as freshness/integrity checks, adapting them
  to canonical current plan identity and D's evidence digest.
- Add `no_progress_signature(report: PythonExecutionReportV1, *, input_digests: tuple[str, ...]) -> str | None`
  in `tasks/repair.py`. For a settled Python exception with available parsed
  diagnostics, hash task/step, input digests, outcome, exit code, exception type
  and sanitized exception message. Exclude source/version IDs, filenames,
  line numbers and per-attempt identities. Missing diagnostic facts return None,
  not a matching generic failure. Use it only to stop repeated known failure,
  never to reuse an assessment, authorize replay or mark outputs verified.
- Use two distinct source byte strings with the same normalized KeyError for
  the two-failure early-stop proof. No new identical-source replay mechanism.
- A repair stop publishes retained structured diagnostics and its exact limiting
  dimension without another model call to ask for guidance.

- [ ] **1. RED:** `test_keyerror_fresh_diagnosis_corrected_source_same_step`,
  `test_zero_exit_wrong_mean_stays_unverified`,
  `test_default_three_attempts_no_fourth_generation_dispatch_or_source`,
  `test_second_matching_failure_stops_before_exhaustion_event`,
  `test_no_inference_budget_uses_retained_report_without_model_call`,
  `test_uncertain_dispatch_never_enters_automatic_repair`.
  Assert default pinned total equals 3, source ancestry/digests, fresh stage
  evidence key, exact counts, and no broad alternative refusal accepted.
  Assert changed-source evidence fingerprints differ while equal known
  no-progress signatures match; changed input or exception message does not
  match, and unavailable diagnostics cannot manufacture a match.
  The default **repair-cycle** total remains 3. Multi-generation repair
  mechanics use E's explicitly pinned operator-sized episode, not a hidden
  replacement of the default episode. H/N prove the same repair state and
  counters survive any required default-sized episode continuation.

  ```python
  assert default_cycle_attempts == 3
  assert exhausted_dispatches == 3 and fourth_source_count == 0
  assert evidence_fingerprint_v1 != evidence_fingerprint_v2
  assert no_progress_signature_v1 == no_progress_signature_v2
  assert early_stop_dispatches == 2 and exhaustion_events_after_early_stop == 0
  ```

- [ ] **2. Verify RED:** CF new repair and existing repair/exhaustion modules.
- [ ] **3. Implement:** diagnose published failed report bytes through the shared
  catalog; version corrected source and retry same logical step inside existing
  reservations/clock limits. Supported verification gates dependencies. Preserve
  redaction and honest unavailable diagnostics without altering known exit facts.
- [ ] **4. GREEN:** CF, LINT, API, PG7. Count attempts, paid calls, source versions
  and exhaustion events from their own ledgers; reached early stop closes the
  earlier no-progress evidence gap rather than citing a different refusal.
- [ ] **5. Commit/review:** `feat: repair native task failures with bounded evidence`.

### Task H: Persist waits and consume continuation authority exactly once

**Files**
- Create `apps/api/src/openship/runs/nodes/waits.py`; wire fixed wait edges.
- Modify `runs/tasks/{v6_decisions,decisions,clarification,continuation,allowances,v6_clock,routes}.py`,
  `runs/{worker,queue}.py`, `runs/sessions/{runtime,admission}.py` under `apps/api/src/openship`.
- Create `apps/api/tests/test_v6_native_waits.py`,
  `apps/api/tests/test_v6_native_continuation.py`.
- Extend current PG continuation/decision modules from PG7 without changing
  their ownership boundaries.

**Interfaces**
- Nodes: `prepare_wait`, `wait`, `resume_decision`; prepare allocates durable
  request identity before wait. `wait` calls `interrupt({"request_id": ...})`
  only; no inference, ID allocation, publication or execution before interrupt.
- Public commands retain existing authenticated `TaskDecisionRequestV2` binding
  and actions. Resume supplies only the validated committed decision identity.
- Keep `admit_task_successor`, `reconcile_session_resume`,
  `reconcile_wait_to_end`; adapt current runtime generation and plan digest
  without reopening an origin or resetting allowance/cycle usage.

- [ ] **1. RED:** `test_copilot_plan_approval_executes_exact_reviewed_digest`,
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
- [ ] **4. GREEN:** CF, LINT, API, PG7; assert request-before-interrupt durability,
  nonterminal parked runs release workers, stop preserves partial output, and
  a browser-independent duplicate command cannot add work.
- [ ] **5. Commit/review:** `feat: resume native waits with task-owned authority`.

### Task I: Prove crash reconciliation and actual PG ownership

**Files**
- Modify `apps/api/src/openship/runs/sessions/{stages,reconcile,checkpointer}.py`,
  `apps/api/src/openship/runs/{worker,transcript,checkpoints}.py` only at current runtime boundaries.
- Create `apps/api/tests/test_v6_native_replay.py`,
  `apps/api/tests/integration/test_v6_native_replay_postgres.py`.
- Extend `apps/api/tests/integration/test_session_checkpoints_postgres.py` and
  `apps/api/tests/integration/test_session_ownership_postgres.py`; reuse owned-schema/per-child
  attestation and barrier helpers from `apps/api/tests/fixtures/planning_v2/`.

**Interfaces**
- Existing StageKey fields remain exact replay identity; canonical input and
  evidence digests originate in D, never a second handwritten digest function.
- Retain `load_committed_stage`/`commit_stage_result` and public response
  identity/outbox intent. Every side-effect boundary commits evidence before
  checkpoint references it. Lost uncommitted output remains a charged explicit
  disposition, not a fabricated recoverable result.
- Recovery validates accepted checkpoint/head/receipt and current claim/epoch
  before loading cursor or pending writes.

- [ ] **1. RED:** parameterize
  `test_kill_after_commit_before_checkpoint_does_not_repeat_effect`
  over model stage, tool publication, wait record and final response/outbox;
  `test_changed_evidence_or_model_binding_cannot_reuse_stage`;
  `test_stale_put_and_put_writes_after_lease_expiry_have_zero_effect`;
  `test_unsettled_dispatch_remains_uncertain_without_replay`.
  Two real child processes attest their own DB/schema connections and reach
  barriers; identify the losing writer and inspect pending writes as well as
  final rows. Thread-only competition does not close C13.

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
- [ ] **4. GREEN:** CF, LINT, API, PG replay module and PG7. Demonstrate one
  accepted lineage, exactly one committed effect per identity, unchanged
  uncertain dispatch count and no fresh model call for an already committed stage.
- [ ] **5. Commit/review:** `fix: reconcile native stages under fenced ownership`.

### Task J: Preserve new-session lifetime and prove secrecy on failure

**Files**
- Modify `apps/api/src/openship/events/retention.py`,
  `apps/api/src/openship/workspace/maintenance.py`, `apps/api/src/openship/chat/lifecycle.py`,
  `apps/api/src/openship/runs/sessions/{restore,admission}.py`.
- Create `apps/api/tests/test_v6_native_lifetime.py`,
  `apps/api/tests/test_v6_native_secrecy.py`,
  `apps/api/tests/integration/test_v6_native_lifetime_postgres.py`.
- Extend existing restore PG module with the new-generation case.

**Interfaces**
- Retain `validate_restored_session(...) -> SessionConsistencyReport`,
  `ensure_execution_allowed(...)` and maintained admission suspension.
- Use B's native predicates consistently in cleanup/recovery. Unknown/old
  conversations are excluded; new native sessions protect full referenced
  checkpoint/transcript/evidence/artifact lifetime after terminal runs.
- Credential/privacy inventory explicitly covers config-text locals, connection
  maps, auth parse/exception rendering, child environments and public responses.
  Keep only named credential bindings, never credential values in durable state.

- [ ] **1. RED:** `test_terminal_run_retention_preserves_native_context_and_bytes`,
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
- [ ] **4. GREEN:** CF, LINT, API, PG lifetime/restore and PG7. Preserve the old
  governance/evidence ledger while recording exactly which hygiene/lifecycle
  residues are now demonstrated.
- [ ] **5. Commit/review:** `fix: retain native continuity through lifecycle boundaries`.

### Task K: Expose coherent current projections and usable browser recovery

**Files**
- Modify `apps/api/src/openship/runs/tasks/{v6_projections,routes}.py`,
  `runs/sessions/projections.py`, `events/schemas.py`, `execution/projections.py`.
- Modify `apps/web/src/{types/index.ts,services/api.ts,stores/chat.ts}`,
  `components/chat/{TaskDecision,PythonOperation}.vue`, `views/ChatView.vue`.
- Extend `apps/web/tests/{ChatStore,PlanningV2Mount}.test.ts`;
  create `apps/api/tests/test_v6_native_public_projection.py`.

**Interfaces**
- Native public plan/step fields are projections of C's actual canonical plan;
  no fixture-only command fields or legacy plan adapter.
- Preserve authenticated decision snapshot bindings and idempotent request IDs.
- Expose `retryLaneRefresh(taskId: string): Promise<void>` or adapt the current
  implementation to this signature; it re-arms only that task's linked retained
  lane work through an authenticated read, never authorizes task continuation.
  Show an explicit task-scoped refresh control when retained debt exists even
  without an open task decision. Keep decision retry and lane-refresh semantics
  separate; no silent automatic convergence promise.

- [ ] **1. RED:** `test_event_snapshot_canonical_plan_parity` at API level;
  web cases `retained debt after reload has a working refresh control`,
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
  expect(reloadedTask).toEqual(streamedTask)
  ```

- [ ] **2. Verify RED:** CF projection; from `apps/web`,
  `pnpm test:run tests/ChatStore.test.ts tests/PlanningV2Mount.test.ts`.
- [ ] **3. Implement:** fold one current projection for streaming/reload, retain
  task/run/operation linkage, bounded refresh recovery and honest status/copy.
  Distinguish delivered run, partial task and verified task; no UI consent inference.
- [ ] **4. GREEN:** CF, LINT, API and WEB. Record new web test counts against
  46/506; mounted component proof does not yet close browser C15.
- [ ] **5. Commit/review:** `feat: present native continuity and recover retained refreshes`.

### Task L: Remove obsolete agent execution paths without losing safety tests

**Files**
- Modify `apps/api/src/openship/runs/{dispatch,service,worker}.py`,
  `runs/tasks/{contracts,inference,state,routing,clock,projections}.py` and
  current native consumers identified by import search.
- Delete `apps/api/src/openship/runs/task_graph.py` after its algorithms are
  covered in E-H. Remove superseded chat-agent factories/modules only when an
  import/caller inventory proves they serve agent execution alone.
- Remove automatic legacy bootstrap callers, not existing data or migration
  files. Preserve manual tool/analysis modules used by maintained tool APIs.
- Update `docs/testing/v6-native-test-transition.md` and exact test files
  approved there; create `apps/api/tests/test_v6_native_dispatch_removal.py`.

**Interfaces**
- Agent dispatch accepts only chat graph 6 plus matching runtime generation/
  state schema. Old persisted agent runs receive a non-mutating unavailable
  disposition **before claim**; they are not failed/finalized by a v6 worker.
- Generic historical message/artifact reads need no execution compatibility.
- No `ExecutionConfigV5` object is constructed by current agent admission,
  planning, execution, verification or recovery. Shared non-agent contracts
  remain only where actual manual-tool callers require them.

- [ ] **1. RED:** `test_native_dispatch_imports_no_legacy_agent_factory`,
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

- [ ] **2. Verify RED:** CF removal module plus B/J exclusion suites; take a
  collected node-ID snapshot and compare it to A's retirement map before deletion.
- [ ] **3. Implement:** remove obsolete routing and compatibility-only branches,
  simplifying current consumers directly. For each retired test, record the
  exact replacement node ID and observed assertion evidence in the same change.
  Missing replacement coverage blocks removal; preserving a broken v5 test just
  to hold a pass count is not the solution.
- [ ] **4. GREEN:** CF, LINT, API, WEB and PG7. All retained current safety tests
  pass; no unexpected collection drop or service deselection. Update reconciled
  count floors and measured code head without rewriting historical counts.
- [ ] **5. Commit/review:** `refactor: remove superseded agent execution paths`.
  C19 closes only with the reviewed map, imports and actual dispatch proof.

### Task M: Build owned process lanes and qualify actual broker recovery

**Files**
- Create `apps/api/tests/fixtures/planning_v2/native_stack.py`,
  `apps/api/tests/full_stack/v6_native_process.py`,
  `apps/api/tests/integration/test_v6_native_jetstream.py`.
- Extend `apps/api/tests/fixtures/planning_v2/{pg_scope,broker,model_transport}.py`,
  `apps/api/tests/test_planning_v2_lane_selection.py`, `apps/api/tests/conftest.py`.
- Modify `apps/api/src/openship/{messaging/relay.py,runs/worker.py}` only if a
  reached current-path recovery defect needs correction; keep its test first.
- Add `apps/api/tests/test_v6_native_stack_preflight.py`.

**Interfaces**
- NativeStack consumes the existing owned PG scope and construction-bound
  broker provisioner. Its worker/relay/API children use real entry points,
  native generation and static SDK transport. It must never import the old
  full-stack helpers that CREATE/DROP databases.
- `v6_native_process.py --role api|worker|relay` parses only the declared role;
  constructs the lane's known environment before startup. No ambient database
  URL, model key/profile, fixed port or dev account is inherited.
- `OPENSHIP_TEST_V6_NATIVE_JETSTREAM=1` explicitly selects the new broker file; additionally
  require the PG selector and process-env test URL. Selection preflight fails
  closed; absence of selection skips without connection.
- Use maintained `Worker.process_job`, relay failure-handoff publication and
  fetched-message delivery/ACK preparation. Fixture workers/manual ACK do not
  satisfy the qualification.

- [ ] **1. RED:** `test_child_env_cannot_inherit_manual_db_or_live_model`,
  `test_selected_missing_sandbox_profile_fails_before_launch`,
  `test_unselected_service_discovery_never_connects`,
  `test_failed_connect_releases_claim_and_cleans_only_recorded_resources`,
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
- [ ] **4. GREEN:** CF, LINT, API and selected real broker command. Assert no
  leaked lane process/broker resource; foreign resources/dev services unchanged.
  Record all credential surfaces actually exercised on failure.
- [ ] **5. Commit/review:** `test: qualify native workers on owned service lanes`.
  C14 is OPEN until actual worker, relay, successor ACK and lease-expiry legs pass.

### Task N: Prove the full new-conversation journey in sandbox and browser

**Files**
- Create `apps/api/tests/full_stack/test_v6_native_continuity.py`,
  `apps/web/tests/full-stack/v6-native-continuity.spec.ts`.
- Extend M's native stack and static fixtures; use the actual OpenSandbox
  client/gateway and qualified managed image, not prewritten image/results.
- Update `docs/operations/planning-v2.md` and `docs/validations.md` with
  executable current commands and measured boundaries.

**Interfaces**
- `NativeStack.run_browser()` calls
  `OPENSHIP_FULL_STACK_PLANNING_V2=1 pnpm test:e2e:full-stack --
  tests/full-stack/v6-native-continuity.spec.ts` from `apps/web`.
  Harness injects lane URLs/account/conversation; never manual dev credentials.
- Browser owns creation of its fresh conversation and uses actual authenticated
  UI/HTTP submission. Static responses may bind runtime-generated citation/record
  IDs through the transport fixture, never seed task/plan/operation/verdict rows.
- Fixture expected top-five rows come from F's six-row CSV; numeric checks and
  decoded image content are independently inspected. Axis answer must cite
  retained inspection, not merely say a plausible label.

- [ ] **1. RED:** `test_actual_chart_end_restart_ranking_axis_and_style_followup`,
  `test_actual_keyerror_repair_wrong_result_and_exhaustion`,
  `test_actual_uncertain_dispatch_has_no_automatic_replay`.
  Browser journeys: `same conversation survives END restart and reload`,
  `lost decision acknowledgement yields one successor`,
  `lane debt recovery and hostile diagnostics stay honest`.
  Assert stable root thread across runs, correct different-task membership,
  actual old artifact staging bytes, graph's own verified END, exact command/
  operation counts, and normalized stream==reload snapshots.

  ```python
  assert current_thread_id == initial_thread_id
  assert top_five == ["Fir", "Elm", "Dogwood", "Cedar", "Birch"]
  assert live_model_requests == 0
  assert uncertain_automatic_replays == 0
  assert actual_sandbox_output_inspections > 0
  ```

- [ ] **2. Verify RED:** selected full-stack command with explicit service
  permission; missing selected prerequisite fails. Do not use the existing
  user's conversation as setup, and do not mark component-only evidence C20.
- [ ] **3. Implement:** complete the static scripts and orchestration fixtures.
  If a product defect is reached, add the narrow regression and fix in its
  owning product module, with scope recorded and reviewed; do not patch around
  it in the fixture. Keep default ceilings visible. Split the connected base
  journey into bounded tasks/episodes rather than widen limits to fit a script.
  When an admitted episode expires mid-deliverable, the actual authenticated
  UI confirms the bound episode continuation; do not silently renew work.
- [ ] **4. GREEN:** CF changed fixtures, LINT, API, WEB, PG7, I/J PG modules,
  M real broker and full-stack/browser, sequentially. Capture actual package/
  image identities, counts, live factory count zero and owned teardown proofs.
- [ ] **5. Commit/review:** `test: prove native v6 continuity across sandbox and browser`.
  No narrowed-scope close if any mandatory service/browser leg is unrun.

## 4. Acceptance-to-task and command map

Every property has a primary implementation owner and a final evidence owner.
The reviewer for each named unit checks the row's level and actual assertions.

| Property | Implementation owner | Required evidence / final owner |
| --- | --- | --- |
| C01 | B/E/L | CF eligibility/worker/removal; real HTTP→worker new-session path in N |
| C02 | D/E/I | CF history/worker, I PG restart/barriers, N browser restart |
| C03 | C/D/F | CF evidence/task/follow-up; actual request tokens in N |
| C04 | D/E/F | CF invalid-interpretation/axis tests; N inspected-evidence answer |
| C05 | F | CF exact CSV ranking; N actual sandbox read/compute |
| C06 | C/F/H | canonical writer/approval/verify tests and PG7 real worker, N |
| C07 | F/I | product's own verified END and restart, N full stack/browser |
| C08 | G | client/gateway CF chain and N actual KeyError/corrected output |
| C09 | G/H | exact default/count early-stop CF tests and N actual exhausted variant |
| C10 | H/I | typed wait tests, PG decision/restart and N browser-absent resume |
| C11 | H | CF/PG successor identity/accounting and M/N real delivery |
| C12 | I | actual reached-barrier PG kills, M broker and N uncertain no-replay |
| C13 | I | PG process competition, both saver paths, stale pending writes |
| C14 | M | selected real JetStream worker/relay/ACK/lease-expiry command |
| C15 | K/N | mounted web tests plus selected real browser journeys in N |
| C16 | J | CF and PG lifetime/restore with real bytes and admission refusal |
| C17 | D/J/M | CF context/secrecy plus child-env/error-render probes and N static poison |
| C18 | B/J/L/M | old-row/file fingerprints across migration, submission and every scan |
| C19 | A/L | reviewed node-ID replacement map, current import/dispatch proof and full suites |
| C20 | M/N | selected actual OpenSandbox/browser command, preflight and owned teardown |

No row is checked off while only its CF or mounted-component half passes.

## 5. Test transition, schema and historical-blocker ledger

### Test transition rules

A records exact node IDs before changes. Per-unit retirement updates include
old node, reason it was compatibility-only, replacement node(s), retained
assertions, observed RED/GREEN and reviewer verdict. Rewrites that preserve a
security assertion are not classified as optional deletion.

B-K adapt their affected current-contract test constructors in the same change.
If a compatibility-only test must retire before L to keep that unit executable,
its A-map replacement must already pass and its reviewer must explicitly accept
the retirement. L is the final removal/import audit, not permission to leave
earlier commits with failing or silently deselected suites.

Keep current semantic/authority tests even if their setup constructs the
obsolete plan shape: rewrite their setup to the canonical contract. Retire
only tests whose requirement was to execute/read v5 as an agent.

The original API 2890/29 and web 46/506 measurements remain historical.
For each new head record added/replaced/retired counts and unexpected differences.
The active gate is zero unexplained regression, nonempty execution and
replacement safety coverage—not an artificial promise that removal adds tests.

### Schema boundary

Only B introduces revision 048. The existing JSON plan rows support the new
current contract, and old generations are excluded, so do not rewrite old
plan payloads. If a later task proves a schema change is required, stop and
amend its explicit file/DDL/data-preservation scope before coding.

Old stored values and applied migration bytes stay intact. A populated owned
schema can contain old records purely to prove they remain untouched; it is
not compatibility qualification. No development migration command appears
in this plan.

### Previous Task 19 residues

| Previous gap | Required owner/result here |
| --- | --- |
| `plan_invalid`, PG gate `6b` | C/F: real canonical write→execute→verify passes; PG7 identity retained |
| Exit-5 `api-tests` governance exception | A: natural hook selects/executed tests and reports genuine empty runs |
| Lost/inconsistent prior evidence/context | D/E/F: same catalog, complete normalized history, actual follow-ups |
| No-progress `1b` evidence | G: two distinct source versions/same normalized failure reach early stop; no new identical-source reuse authority |
| 19F lifecycle and hygiene | J/I/M: reached lifecycle/error-render/child-env cases, remaining inventory explicit |
| 19G worker/relay/ACK/lease-expiry/cleanup | M: real maintained doors and recorded-owned cleanup, not fixture-worker substitutions |
| 19D/19H browser/debt/order halves | K/N: usable authenticated refresh plus real browser interleavings |
| Actual sandbox/child harness unbuilt | M/N: owned processes, preflight, actual sandbox outputs/restart |

This plan does not claim unrelated older roadmap residuals are resolved. Any
such work discovered to block C01-C20 needs an explicit scoped amendment, not
silent absorption or a cosmetic follow-up.

## 6. Coordinator close and execution handoff

- [ ] Re-read the spec and verify C01-C20 against actual evidence at each
  required level; record any absent leg as OPEN/BLOCKED, not qualified.
- [ ] Obtain whole-range review after A-N. Critical/Important findings block
  qualification; preserve all previous RED/failure evidence.
- [ ] Re-measure the final committed code head: API, WEB, PG7, new PG
  replay/lifetime, broker, actual sandbox/browser; record counts, versions,
  exact commands, selection state and owned cleanup, with zero live model calls.
- [ ] Confirm one Alembic head 048 unless an approved amendment changed it,
  applied revisions unchanged, old records/files unchanged, rollout gate off,
  no v5 fallback or runtime adapter and no unreviewed test retirement.
- [ ] Land one separate documentation close updating this plan, spec status,
  parent/master ledger, operations runbook and validations. Preserve the
  distinction between implementation, continuity qualification and live acceptance.
- [ ] If every mandatory gate passed, report **v6 continuity qualified for new
  conversations**. Otherwise report the exact incomplete properties and owners.
  Do not call the graph complete at a reduced scope.
- [ ] Stop for explicit authorization before live-provider qualification,
  dev migration/activation, cleanup, push or merge. Existing pre-push blockers
  remain required; this plan does not waive them.

### Plan self-review record

- Spec sections 1/3/9 map to B/L/M; topology/state to D/E/F/G/H/I; context to D/E;
  canonical plan/input/verification to C/F/G; decisions/accounting/replay to H/I/M;
  API/browser/lifecycle to J/K/N; acceptance and safety to A/M/N/coordinator.
- All C01-C20 rows have implementation and final evidence owners above.
- Review Focus items have named negative tests in D/F, B/J/L, D/I, C/F and H/K/N.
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
sequential subagent workflow is preserved; do not start A until the user
confirms this plan captures the intended rewrite.
