# Task 19 — Integrated Continuity and Recovery Qualification Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Qualify one persistent planning/repair conversation through bounded runs, exact artifact reuse, PostgreSQL ownership, JetStream recovery and mounted browser reload, using static model responses only.

**Architecture:** Reuse the application inbox, worker, compiled graphs, gateway, publication, guarded saver, outbox and web client. Add isolated test scopes in the configured server's `openship_test` database and strict fixture-backed model transport; land the approved public-outcome and exhaustion fixes before composing the service journeys. Test-owned processes and broker resources never use the manual-QA database or infer authority from fixture state.

**Tech Stack:** Python/pytest, SQLAlchemy, Alembic, psycopg/PostgresSaver, authenticated NATS JetStream, existing OpenSandbox client, Vue/TypeScript/Vitest/Playwright.

**Spec:** [Task 19 integrated qualification design](../specs/2026-11-21-task-19-integrated-qualification-design.md), approved with the user's `openship_test` amendment. Read it with [parent Task 19](2026-11-13-planning-v2-conversation-continuity-and-python-repair.md) and the scope addendum linked from the spec.

**Status:** APPROVED — implementation authorized; Task 19A fixture foundation ACCEPTED after three fix rounds (its PG-regression qualification step stays OPEN for the 19E/19F owners), Task 19B in progress. Execution baseline `77ae128`; Task 18 code baseline `4a4e3d1`. The approved 19D scope includes the necessary public decision-binding read projection: the current UI has the pending request ID but cannot yet obtain every command binding through public reads. No unit is complete until its acceptance evidence and independent review are recorded.

## Global Constraints

- **No real models in Task 19.** Every lane uses static pre-generated responses at the external model transport boundary. No remote fixture generation, credential-bearing model profiles, real-provider fallback or contact with the user-owned model server at `127.0.0.1:1212`. Task 20 owns real-model interaction and human acceptance.
- **Database target:** derive local/process `TEST_POSTGRES_URL` from the PostgreSQL server configured in the main worktree's ignored `.env`, explicitly targeting **`openship_test`**. Do not modify the main worktree's `DATABASE_URL`. Reject automated connections targeting **`openship`** before connecting. Never create/drop a database, migrate/seed/truncate manual-QA tables, or use `public` as a fallback schema.
- **Schema ownership:** use `planning_v2_test_<32 lowercase hex>` inside `openship_test`. Each fixture records only the schema it successfully created. All SQLAlchemy, Alembic, worker, relay and psycopg/saver connections use that same schema; teardown stops owned processes, closes connections and drops only that owned schema.
- **Real service boundaries:** PostgreSQL/JetStream assertions use those actual services; full-stack uses the actual sandbox. Markers classify service tests and explicit selectors authorize them. Unselected skips/deselections occur before service access; selected missing prerequisites fail, never skip.
- **API baseline:** at least **2,844 passed / 2 skipped / 0 failed**, eight successful shards; new credential-free tests raise the floor. Every pytest invocation includes `--ignore=tests/integration/test_tool_admission_postgres.py`. Never run two full sweeps concurrently.
- **Web baseline:** at least **45 files / 466 tests**, typecheck and build green; do not preserve counts by weakening or deleting assertions. Source production gate `planning_v2_enabled = False` remains unchanged; test processes enable only their own v6 configuration.
- **Clock hygiene:** reuse `tests/conftest.py::pin_lane_clock` for expiry-sensitive credential-free fixtures. PG ownership tests control lease timestamps/barriers in the database; never turn request expiry into a live-date-dependent fixture or replace the DB ownership clock with a fake Python clock.
- **Schema head:** start at `planning046` / 46 revisions. Unit 19B adds exactly `planning047`, with zero edits to applied revisions. Current-head tests move with the new revision; historical Task 18 evidence remains 046-qualified.
- **Secrets/resources:** only ignored local configuration and process environment carry credentials. No URLs/passwords in tracked files, command arguments, evidence or messages. Use the existing stack wrapper; detect fixed `openship-dev` project ownership before startup. Never recreate QA resources or rotate shared credentials implicitly.
- **Execution:** preserve the already selected sequential subagent-driven method and locally recorded dispatch policy. Implementer → independent reviewer → fix/re-review on Critical/Important → next unit. Whole-subplan review after 19H. Keep execution assignments/progress in the ignored ledger, not this document.
- **Commits:** one coherent commit per unit, additional commits for required fix rounds; explicit `git add`/commit paths, fresh scanned message files under `/tmp/opencode`, staged Rayloc pass. No amend, broad staging, push or merge. Parent final-code subject on 19H: `test: qualify persistent planning and repair journeys`; coordinator docs close separately.
- Record the command, test head, lane counts, synthetic boundaries and remaining gates under each unit. A selected failure, fabricated prerequisite or required unrun lane prevents full qualification.

## Review Focus

1. A misconfigured URL/schema or old fixture sends migrations/deletion to manual-QA data. Refuse before connecting and prove application, saver and migration connections resolve only owned `openship_test` objects — 19A tests.
2. A copied `.env`, unexpected stage or exhausted response script activates remote inference. Fail locally on every route, including restarted child processes; do not repeat the last response — 19E tests.
3. Two Python operations in one run collide under run-scoped dedup, or a failed projection quietly drops an event. Operation identity, cause-preserving faults and narrow exhaustion uniqueness must hold under real contention — 19B/19C tests.
4. A subject prefix looks isolated but fixed JetStream stream names still target QA streams. An account/server ownership preflight must refuse mutation, and cleanup must leave foreign resources intact — 19G tests.
5. A restore audit becomes advisory or artifact reconciliation hides missing bytes before audit; browser retry/reload fabricates consent or grants. Exercise the maintained restore CLI and real bound decision paths — 19F/19H tests.

---

## File structure and unit dependencies

Paths prefixed `api/` below mean `apps/api/`; `web/` means `apps/web/`. Unit file lists use full repository paths.

| Unit | Responsibility | New focused files | Depends on |
| --- | --- | --- | --- |
| 19A | Selected-lane gating and owned-schema PG fixture; adapt required PG regressions | `api/tests/fixtures/planning_v2/pg_scope.py`; `api/tests/test_planning_v2_lane_selection.py` | Baseline |
| 19B | Exhaustion cause handling, zero-event tests and narrow 047 index | `api/alembic/versions/047_repair_exhausted_event_uniqueness.py`; `api/tests/test_planning_v2_exhaustion.py` | 19A |
| 19C | One current Python report V2 and atomic operation outcome event | `api/tests/test_planning_v2_operation_outcomes.py` | 19A/19B |
| 19D | Contract mirror, truthful labels and mounted v6 presentation | `web/tests/PlanningV2Mount.test.ts` | 19C |
| 19E | Strict static SDK transport and connected credential-free journeys | `api/tests/fixtures/planning_v2/model_transport.py`, `journey.py`; `api/tests/test_planning_v2_journeys.py` | 19C |
| 19F | Real PG crash/ownership/restore workflow and shared operation-race evidence | `api/tests/integration/test_planning_v2_qualification_postgres.py`; `api/tests/fixtures/planning_v2/faults.py` | 19A–19E |
| 19G | Actual broker recovery with owned topology | `api/tests/fixtures/planning_v2/broker.py`; `api/tests/integration/test_planning_v2_jetstream.py` | 19E/19F |
| 19H | Actual-sandbox process harness, browser restart/continuation and final code qualification | `api/tests/full_stack/planning_v2_harness.py`, `planning_v2_process.py`, `test_planning_v2.py`; `web/tests/full-stack/planning-v2.spec.ts` | 19D/19G |

Do not create all files as empty scaffolding first. Each helper is introduced with its first executable test. New fixture modules contain no top-level configuration/connection side effects. A unit's source edits stay at the named integration points; discoveries outside them are reproduced and reviewed before ownership expands.

### Common verification commands

All API commands run from `apps/api`. A unit cites these labels rather than changing the canonical selectors.

**API-LANE** — required once per final unit head, never overlapping another sweep:

```bash
env -u TEST_POSTGRES_URL \
  PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' \
  uv run python scripts/run_selected_tests.py --full-lane
```

**API-LINT:** `uv run ruff check .`

**WEB-GATE**, separate commands from `apps/web`:

```bash
pnpm typecheck
pnpm test:run
pnpm build
```

**PG-REGRESSION**, after 19A has removed database-creation/unsafe schema behavior from these exact selected fixtures:

```bash
OPENSHIP_TEST_PLANNING_V2_POSTGRES=1 uv run pytest -q -m postgres \
  --ignore=tests/integration/test_tool_admission_postgres.py \
  tests/integration/test_session_checkpoints_postgres.py \
  tests/integration/test_session_ownership_postgres.py \
  tests/integration/test_task_continuation_postgres.py \
  tests/integration/test_task_continuation_decisions_postgres.py \
  tests/integration/test_planning_v2_migration_postgres.py \
  tests/integration/test_session_restore_postgres.py \
  tests/integration/test_v6_composed_worker_postgres.py
```

Provision credentials privately; the commands must not embed them. Do not run these legacy fixtures before the safety retrofit. Any exposed stale-head assertion is reproduced and corrected to the actual current revision, not suppressed.

## Task 19A — Lane selection and owned test schemas

**Files**
- Create `apps/api/tests/fixtures/planning_v2/pg_scope.py`.
- Create `apps/api/tests/test_planning_v2_lane_selection.py`.
- Modify fixture/connection hunks in the seven PG-REGRESSION modules above.
- Modify only necessary schema-managed-module entries in `apps/api/tests/conftest.py`.
- Read `tests/integration/postgres.py`, `runs/checkpoints.py`, `alembic/env.py`, `scripts/openship-stack`; do not edit applied migrations or the shared database settings.

**Interfaces**
- `require_lane(environ: Mapping[str, str], selector: str) -> bool`: absent/non-`"1"` means unselected; no service access. Required inputs are checked only after selection.
- `test_database_url(raw_url: str) -> str`: validate database is exactly `openship_test`; reject database-routing query overrides and unsafe connection options; preserve necessary SSL/driver options and bounded waits. Never include the input URL in exceptions.
- `PgTestScope`: context-managed fixture value with `schema: str`, `database_url: str` (hidden from repr), `engine: Engine`, `sessions: sessionmaker`; stores creation ownership privately.
- `open_pg_scope(raw_url: str, *, workdir: Path, revision: str = "head") -> ContextManager[PgTestScope]`: validate before connection; create unique owned schema, construct in-memory scoped migration config in the migration child, migrate and verify actual database/schema. Omit `public` from search path; do not explicitly put a writable system schema first.
- `migrate_scope(scoped_url: str, *, revision: str, workdir: Path, command: Literal["upgrade", "downgrade"] = "upgrade") -> subprocess.CompletedProcess[str]`: child receives the secret URL only in process environment, builds Alembic `Config` in memory and calls the maintained migration command; return code and sanitized output remain available for refusal tests. No URL in argv, generated ini files or failure output. Old fixture adapters use this instead of credential-writing ini helpers.
- `PgTestScope.verify_connections() -> None` and `close() -> None`: verify SQLAlchemy/psycopg schema identity and dispose/drop only its own schema. Use `CREATE SCHEMA` without `IF NOT EXISTS`; a name collision or rolled-back create never gives this context cleanup ownership. `get_checkpointer` and `setup_checkpointer` consume the same scoped URL unchanged.
- Each old `pg_lane` fixture keeps its existing yield shape, using this helper underneath. Explicit historical revision tests pass `revision=`; tests that request `head` assert the current head.

Core assertions for the negative and real-isolation tests:
```python
assert connector_calls == []  # rejected openship target, before any connection
assert actual_database == "openship_test"
assert actual_schema == scope.schema
assert "public" not in effective_search_path
assert survivor_sentinel == original_sentinel  # after closing the other scope
```

- [x] **1. RED:** add `test_pg_scope_rejects_manual_qa_database_before_connect`, `test_pg_scope_rejects_public_or_foreign_schema_cleanup`, and `test_unselected_lanes_have_no_service_side_effects`. Use connector/process spies; bad target `"openship"` must produce zero connects, DDL or process calls. Assert credential sentinels absent from error text/repr.
  - Reopened 2026-11-21 (review finding 8): the original guard tests only expected bare `ValueError`, so incidental mapping errors faked green; cleanup ownership was forgeable via public `created=True`.
  - Fix round 1 evidence: eight credential-free focused cases now assert exact refusal messages, positive option preservation (`connect_timeout`/`sslmode`/`sslrootcert` survive `test_database_url`), credential sentinel absent from `str(exc)` and `repr(PgTestScope)`, unforgeable private ownership (`PgTestScope(schema).created` attribute absent; cleanup keyed to recorded identifier), create-failure owns nothing, setup-failure drops the own schema and disposes the engine. Credential-free run: `8 passed, 1 skipped`.
- [x] **2. Run RED:** `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_planning_v2_lane_selection.py`. Missing helper/guards must fail for the intended reason.
  - Reopened 2026-11-21 (review finding 8): withholding the helper proved only the helper was missing, not each guard.
  - Fix round 1 behavioral RED: the committed `PgTestScope` (constructed with `created=...`, mapping-iteration bug, `%%(name)s` DDL) fails the focused behavioral tests with `too many values to unpack`, missing `sslmode` preservation, and forgeable `created` ownership. Credential-free focused file passes only against the fixed helper.
- [x] **3. Implement selection and URL/ownership guards** in `pg_scope.py`. Derive `TEST_POSTGRES_URL` privately at execution time from the main-worktree configuration, changing only the database component to `openship_test` in ignored/process configuration; leave the source `.env` and its `DATABASE_URL` untouched. A supplied unsafe test URL is rejected, not silently retargeted.
  - Reopened 2026-11-21 (review findings 1, 2, 7): committed DDL used `%%(name)s` (invalid identifier composition), query iteration yielded keys (rejecting legitimate options), cleanup used the mutable public `schema` with a public `created` flag, and teardown marked `_dropped` before success.
  - Fix round 1: `psycopg.sql.Identifier` composition for CREATE/DROP, `.items()` iteration with `sslmode`/`sslrootcert` allowed, private `_owned_schema` recorded only after a successful CREATE, `_dropped` set only after a successful DROP, engine disposed on failed setup. Credential-free focused cases green; live PG isolation case passes against the authorized instance.
- [x] **4. RED real isolation:** add a `postgres`-marked case in the selection-test file, `test_application_migration_and_saver_share_owned_test_schema`. Create two owned scopes; assert `current_database() == "openship_test"` and `current_schema() == scope.schema` for application and saver connections; `alembic_version`, checkpoint tables and session tables reside in that schema. Close one scope; assert the other scope and its sentinel survive. No canary is written to QA/public tables.
  - Defects fixed 2026-11-21 (review finding 4): workdirs created before the Alembic child (`migrate_scope` also mkdirs), psycopg array normalized via `list(...)`, table presence asserted through SQLAlchemy inspection (`sa_inspect(engine).get_table_names()` on the scoped engine), `with first.sessions() as db` (the factory CALL, not `Session(first.sessions)`), and the bogus empty-public-schema assertion removed (the contract bans a search-path fallback, not shared tables).
  - Live PG 2026-11-21: `1 passed, 8 deselected` against the authorized dev instance (database `openship_test`, owned `planning_v2_test_<hex>` schemas, schema-scoped URLs).
- [x] **5. Implement scoped migration/saver setup**, before application transactions. Keep `search_path` and timeout options when converting driver URLs. Assertions inspect `current_schemas(false)` as well as database identity, and missing owned schema is a failure, not a fallback.
  - Reopened 2026-11-21 (review finding 2): SQLAlchemy's query mapping iteration yields keys, so the committed code raised `too many values to unpack` on any query-bearing URL; psycopg also rejects SQLAlchemy's `+`-encoded spaces in the options string (`unrecognized configuration parameter "+search_path"`).
  - Fix round 1: `.items()` everywhere, `_render_psycopg_url` re-encodes spaces as `%20`, `_admin_url` drops only the options key, and the checkpoint fixture's inline sub-schema DDL/options use the same composed helpers. Live proof: migration child reaches the schema (head stamp `planning046` asserted), saver and application connections both report `current_database() == openship_test` and `current_schemas(false) == [owned schema]`.
- [x] **6. Retrofit the seven selected PG fixtures**, preserving seeds/assertions/yield signatures. Remove their CREATE/DROP DATABASE paths, fixed global database names, stripped URL queries and `public` fallbacks; add the real selector behavior. Migration fresh/populated cases use separate schemas; restore helpers use the same scope URL. Tests that select head currently but assert an older head must get an explicit current-head pin with the observed mismatch recorded.
  - Retrofit updated 2026-11-21 (fix round 1): all seven use `open_pg_scope`; the historical/fresh chains (`test_task_continuation_postgres.py`, `test_task_continuation_decisions_postgres.py`, fresh/populated legs of `test_planning_v2_migration_postgres.py`) pass `revision=None` so they replay their own upgrade sequences on an owned-but-unmigrated schema; `test_session_checkpoints_postgres.py` now migrates to current head and asserts the observed stamp `planning046` (recorded mismatch: it historically selected `head` while asserting `planning040`), and its inline readiness sub-schema uses composed `sql.Identifier` DDL plus `scoped_search_path`.
  - Live PG 2026-11-21 (`-m postgres`, authorized instance): 42 passed / 1 failed — every module passes except the pre-existing `test_v6_composed_worker_postgres.py::test_v6_inbox_admission_pins_worker_execution`, whose `verify_step_v6` refusal (`plan_invalid: the stored plan is not a valid v6 plan`, `apps/api/src/openship/runs/tasks/v6_verification.py:163`) reproduces byte-identically with the pre-retrofit `6301fe8` fixture copy against the same instance. Root cause is product-side: production `publish` stores v1 `TaskPlan` JSON (`state.py:908`) while `verify_step_v6`, `v6_state.py:99`, `v6_projections.py:103` and `v6_decisions.py:426` require `TaskPlanV2` documents; other v6 tests seed v2 rows directly (`test_planning_v2_migration_postgres.py:221`). No fixture-side change makes this pass; it is reported, not papered over.
- [ ] **7. GREEN:** run the selection file credential-free and its marked case with `OPENSHIP_TEST_PLANNING_V2_POSTGRES=1 ... -m postgres`; run PG-REGRESSION, API-LINT and API-LANE. All selected prerequisites must pass or be reported as blockers—do not execute unsafe fallbacks.
  - Credential-free GREEN 2026-11-21 (fix round 1): selection file `8 passed, 1 skipped` — includes the audit case that runs the seven PG modules in a nested credential-free pytest spying on the helper's `connect`/`create_engine` and the Alembic child entry.
  - Fix round 2 (re-review finding 6/8 + new Important): the audit now (a) strips `OPENSHIP_TEST_PLANNING_V2_POSTGRES` and `TEST_POSTGRES_URL` from the nested environment so it stays unselected even with credentials in the outer environment (exercised: selected outer env, no `-m postgres` → `9 passed`), (b) wraps `subprocess.run` on the shared module BEFORE importing the helper, recognizing the forbidden autouse `setup_db` subprocess by its `ALEMBIC_CONFIG` environment versus intentionally requested SQLite chain legs and PG-carrying children, and (c) carries the mandatory `--ignore=tests/integration/test_tool_admission_postgres.py`. Behavioral RED with the old guard: `1 failed, 8 deselected` with seven `autouse-setup` lines recorded (log `/tmp/opencode/task-19a-audit-red.log:86-92`); credential-free GREEN `8 passed, 1 skipped`.
  - PG-REGRESSION remains OPEN (fixture foundation vs product fixes): single selected run `1 failed, 42 passed` — `test_v6_inbox_admission_pins_worker_execution` `plan_invalid` (v1 `TaskPlan` stored vs `TaskPlanV2` required) is pre-existing and owned by the already-approved Task 19E current-planner/runtime integration; the intermittent pending-write/accepted-checkpoint `OwnershipError` in `test_actual_graph_pending_write_ordering` (seen once in six runs, `2 failed, 41 passed`) is owned by Task 19F. Neither was weakened/xfailed/deselected; both remain recorded and block 19A's final PG qualification until the owning product fixes land.
  - Credential-free API-LANE: `2852 passed, 2 skipped, 0 failed` across 8 shards, exit 0 in both runs — final run 217.4 s (log `/tmp/opencode/task-19a-api-lane-final2.log`), earlier run 216.8 s (log `/tmp/opencode/task-19a-api-lane-round2.log`) — above the 2,844/2/0 floor; per-shard warnings (up to 44, e.g. the `MovedIn20Warning` for `declarative_base()`) are pre-existing and were not suppressed or claimed pristine.
- [x] **8. Commit:** `test: isolate planning qualification in openship_test schemas`, using explicit touched paths and scanned message file. Update unit evidence locally; no `.env` or private generated configuration is staged.
  - Staged exactly: the two new paths, the seven retrofit modules, and this plan document; no `.env`, no generated ini, no credentials in the message or staged diffs. Independently reviewed across fix rounds 1-3 (`11e4a8a..d704187`, `d704187..2fd1a14`, `2fd1a14..80d2bb5`): fixture foundation ACCEPTED, PG-regression step still OPEN for the 19E/19F owners.

### Task 19A gate split (2026-11-21, controller ruling; fix round 3 accepted)
- FIXTURE FOUNDATION (this unit's scope): ACCEPTED after the third fix round. Credential-free guards/focused cases, the marked real-PG isolation proof, the seven-module retrofit mechanics, Ruff and the credential-free API-LANE are green and independently reviewed; scoped fix-round re-reviews covered `11e4a8a..d704187`, `d704187..2fd1a14` and `2fd1a14..80d2bb5`. Unit items 1-6 and 8 are closed; the audit RED evidence is seven `autouse-setup` lines (`/tmp/opencode/task-19a-audit-red.log:86-92`) inside `1 failed, 8 deselected`. One residual is recorded honestly: the helper's cleanup-failure `RuntimeWarning` branch (`apps/api/tests/fixtures/planning_v2/pg_scope.py:364-368`) is implemented but has no focused test.
- PG-REGRESSION QUALIFICATION remains OPEN for 19A overall (unit item 7 stays unchecked): the selected seven-module run keeps reporting the pre-existing product failures — `plan_invalid` in `test_v6_inbox_admission_pins_worker_execution` (owned by the already-approved Task 19E current-planner/runtime integration) and the intermittent pending-write `OwnershipError` in `test_actual_graph_pending_write_ordering` (owned by Task 19F). Product code was not patched, the cases were not weakened/xfailed/deselected, and the runs were not repeated to call a flake resolved. 19A is accepted for the fixture foundation only; its PG regression step stays OPEN until those owners land, and later units may build on the reviewed schema foundation without claiming that gate green.

## Task 19B — Exhaustion event correctness and planning047

**Files**
- Create `apps/api/alembic/versions/047_repair_exhausted_event_uniqueness.py`.
- Create `apps/api/tests/test_planning_v2_exhaustion.py`.
- Modify `apps/api/src/openship/runs/task_graph.py::_emit_repair_exhausted`.
- Modify `apps/api/src/openship/runs/models.py::Event.__table_args__`.
- Extend `apps/api/tests/integration/test_planning_v2_migration_postgres.py`.
- Update current-head pins in the 19A-adapted modules and current runbook head references in `docs/operations/planning-v2.md`; historical records/revisions remain unchanged.

**Interfaces**
- Keep `_emit_repair_exhausted(invocation, task_id: UUID) -> None`.
- Revision ID `planning047`, parent `planning046`; index name `uq_events_repair_exhausted_run`, key `(conversation_id, run_id, type)`, predicate `type = 'task.repair_exhausted' AND run_id IS NOT NULL` for SQLite/PG.
- Upgrade duplicates refuse with stable reason `planning047_duplicate_repair_exhausted_events`; no row deletion/merge and no advanced stamp.
- Genuine malformed v6 projections propagate a bounded projection-fault reason through the maintained task stop/error path; expected explicitly foreign/unprojectable plan shape alone can omit a payload. Do not catch all ledger `ValueError` as a foreign plan.

Core assertions, with counts measured through the maintained event/outbox reads:
```python
assert (exhaustion_events, exhaustion_notices) == (1, 1)  # concurrent replay
assert zero_mint_counts_after == zero_mint_counts_before
assert duplicate_upgrade_stamp == "planning046"  # failed preflight
assert duplicate_rows_after == duplicate_rows_before
```

- [x] **1a. RED tests for the FOUR reached properties:** `test_exhaustion_rejects_corrupt_v6_carrier_without_silent_success`, `test_exhaustion_rejects_invalid_v6_plan`, `test_foreign_plan_does_not_invent_public_payload`, `test_stale_assessment_mints_no_exhaustion_event`. Assert reached branch, event/outbox counts and unchanged dispatch/charges, not merely any early refusal. Reuse maintained capture/evidence fixtures; a new source-reuse authority is outside scope.
  Evidence: these four tests exist in `apps/api/tests/test_planning_v2_exhaustion.py`, lint-clean; each branch is REACHED through the maintained `_settled_failure_repair` doors. The (event, notice) pair is read through the maintained `Event`/`Outbox` rows via `_exhaustion_mint` and snapshotted BEFORE the routed decision and re-read AFTER it in all four legs - fix round 3 review Minor 1 added the missing before-snapshots to the invalid-plan, foreign-plan and stale-assessment legs (the corrupt-carrier leg already had them) and pinned the deltas explicitly: `mint_after == mint_before == (0, 0)` on each zero-mint leg and `mint_after == (mint_before[0] + 1, mint_before[1] + 1)` on the minted contrast lane. Charge/dispatch readings use the maintained `_v6_ledger`/`_dispatch_consumed` readers before AND after each branch, so item 1a's before-and-after claim is now exactly what the code asserts. Counts: `5 passed` credential-free at fix round 2 (`/tmp/opencode/task-19b-fix2-unit-exhaustion.log`) and at fix round 3 (`/tmp/opencode/task-19b-fix3-unit-exhaustion.log`).
- [ ] **1b. Repeated-fingerprint ZERO-MINT property (was the fifth named test): OPEN sub-item, not delivered — this unit's exhaustion gates are NOT fully accepted while it stays open.** The named test `test_repeated_fingerprint_stop_mints_no_exhaustion_event` no longer exists as such; the property it named is no longer claimed. What the file has instead is `test_repeated_fingerprint_second_failure_records_the_reuse_blocker`, which records the blocker precisely: the pair's second settled failure cannot be produced by this lane, because re-dispatching one identical program raises the gateway `ProviderError` (its own
    execution-interrupted code) whose `cause` is `ValueError("identical source requires
    explicit authorized reuse")` at `apps/api/src/openship/sandboxes/source_versions.py:358-362`
    (a new operation with the same task, step and source digest is refused). The missing authority is an AUTHORIZED IDENTICAL-SOURCE REUSE ROUTE for the maintained source-capture door, owned by Task 19E's current-planner/runtime integration (`failure_fingerprint` itself pins the source digest at `runs/tasks/repair.py:92-100`, so a same-fingerprint pair needs one identical source twice). Reproducer: `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_planning_v2_exhaustion.py`. Never xfailed/skipped, never claimed green, no fixture-only reuse authority invented.
  - Baseline (unit commit `fbe027c`) note, superseded by 1b: the leg then staged real diagnostic bytes via the maintained `LocalArtifactStore` path; fix round 1 (review Important 2) deleted the fabricated second outcome and adopted the option-(b) blocker record described above.
- [x] **2. Run RED:** `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_planning_v2_exhaustion.py`. If a named branch cannot be reached through existing authority, retain the reproducible blocker; do not fake a second outcome or claim that property passes.
  Evidence: observed RED before touching source: `2 failed` (corrupt carrier `assert ... DID NOT RAISE`, invalid v6 plan `DID NOT RAISE VerificationError`), `3 passed` - the emitter had no cause classification yet; logs `/tmp/opencode/task-19b-red-exhaustion.log` … `/tmp/opencode/task-19b-red-final.log`. Correction recorded in fix round 1/fix round 2: the repeated-fingerprint branch DID turn out to need authority this lane lacks (see 1b), so its blocker is retained there; the other four branches are reachable and have no blocker.
- [x] **3. Implement cause classification and locking** at the emitter: read validated plan version/identity, distinguish genuine v6 faults, hold the maintained conversation lock before rechecking the landed event and minting its event/outbox transaction. Keep authority/stop ordering; do not broaden automatic repair.
  Evidence: `_emit_repair_exhausted` keeps its interface, opens its own transaction, reads the current-revision `TaskPlanRecord` row, holds `_lock_active_conversation_scope` BEFORE the landed-dedup recheck, then classifies: a row validating as `TaskPlanV2` projects via `project_task_summary_v2` OUTSIDE any except so genuine ledger faults (corrupt hard-cap `ValueError`, `TaskDecisionError`) keep their own identity; an explicitly foreign `TaskPlan` row omits the payload honestly; a row neither contract reads raises `VerificationError("plan_invalid", ...)` from None - the bounded projection-fault reason via the maintained stop path, never a swallowed foreign label.
- [x] **4. RED migration/race tests:** `test_planning047_fresh_and_populated_upgrade` on SQLite and PG; `test_planning047_duplicate_preflight_preserves_rows_and_stamp`; `test_planning047_index_is_narrow`; `test_two_emitter_processes_land_one_event_lock_boundary_gate_open` (fix round 2 renamed it from `test_concurrent_exhaustion_determinations_land_one_event` to what it actually establishes). Seed duplicates at 046, then upgrade; assert refusal, exact row preservation and unchanged stamp. Unrelated `session.updated` and two Python operations are not constrained by this index.
  Evidence: in `test_planning_v2_migration_postgres.py`, per the host's per-dialect naming: `test_planning047_upgrade_single_on_sqlite`/`_on_postgres` (fresh single step lands the index), `test_planning047_upgrade_single_over_populated_on_sqlite` (single step over a seeded population incl. one exhaustion moment, counts identical), `test_planning047_duplicate_preflight_preserves_rows_and_stamp_on_sqlite/_on_postgres` (two moments for one pair seeded at 046; upgrade refuses with `planning047_duplicate_repair_exhausted_events`, stamp stays 046, no row lost), `test_planning047_index_is_narrow_on_sqlite/_on_postgres` (two `session.updated` + two `python.operation_completed` rows for one pair and a NULL-run exhaustion row all land; the second same-pair exhaustion row is refused - PG's violation names `uq_events_repair_exhausted_run`, proving the durable backstop), and `test_two_emitter_processes_land_one_event_lock_boundary_gate_open` spawns TWO real emitter subprocesses (maintained `_emit_repair_exhausted` over independent engines/sessions, no fixture-authored rows) against the seeded PG population and reads back `(exhaustion_events, exhaustion_notices) == (1, 1)`.
  - Fix round 1 (review Important 3, superseded by fix round 2 for the claims): each child wrote an arrival marker and waited for the sibling's before the door call, and both children reported only DB-side observations (maintained landed counts before/after plus the single landed event id and server-clock `created_at`). Fix round 1 OVERSTATED that barrier as "proving the overlap"; fix round 2 review Important 1 corrected it - see the fix-round-2 note below.
  - Fix round 2 (review Important 1, narrowed leg; fix round 3 re-aligned its wording): the leg is renamed to `test_two_emitter_processes_land_one_event_lock_boundary_gate_open` and narrowed to what it actually demonstrates. PROVED: two real processes each drive the maintained emitter door for one (conversation, run) pair, the pair resolves to exactly one moment and one notice - per-child after-door `(1, 1)`, one shared event id, one shared DB-clock `created_at`, final `(1, 1)` through maintained Event/Outbox reads (`/tmp/opencode/task-19b-fix2-pg-migration.log`) - and the durable `uq_events_repair_exhausted_run` index refuses a violating second row for the constrained pair (narrow-index test). NOT CLAIMED, stays an OPEN qualification gate OWNED BY TASK 19F: overlap of the two door transactions AT the emitter's maintained `for_update` lock / landed-recheck boundary. That observation is **NOT IMPLEMENTED IN THIS UNIT** - fix round 3 review Important 2 removed the "not implementable" wording, which was never established. The deferred candidate design is recorded instead: a SEPARATE real transaction that takes the same maintained conversation-scope lock while the emitter's door runs, with observable PostgreSQL waiters / blocking before that lock is released - plausible, its suitability unverified here, and no such harness exists in this unit; Task 19F is its approved owner - Task 19F item 3, whose test is
  `test_concurrent_exhaustion_mints_one_notice`. What this unit records is only that the emitter itself exposes no hook to extend, and that the arrival barrier sits before either transaction opens, so a sequential schedule yields the same readings and the leg must not be read as contention evidence.
  - Fix round 2 (Minor 1): the preservation snapshots now read EVERY column of every guarded event/outbox row (`_guarded_row_contents` selects `model.__table__.columns` from the maintained `Event`/`Outbox` models, `actor_id`/`created_at`/`run_id`/`subject` and timestamps included), so the "row content unchanged" claim is exactly what the snapshot supports.
  - Fix round 2 (Minor 2): the name-set check accepts BOTH porcelain shapes for the new 047 addition - `?? ` (untracked, pre-commit) and `A `/`AM` (staged for the very commit this test guards) - while the union with the tracked `git diff --name-only 596296c -- apps/api/alembic` names must still equal exactly `{047 file}`; no other status shape under that tree is tolerated, and no count-only assertion is used.
  - Fix round 4 (re-review 3, both Minor only, documentation accuracy): (a) the migration module summary and this leg's docstring now keep the two observation kinds apart - each CHILD reports only its own `Event`-side readings (landed Event count before and after its door, so each child's own after-door count is 1, hence `(first.after, second.after) == (1, 1)`, plus the landed Event ids and DB-clock `created_at`), while ONLY the PARENT reads the final `(exhaustion_events, exhaustion_notices) == (1, 1)` through the maintained Event/Outbox rows (no child reads Outbox); (b) every stale "plan line 336" pointer for Task 19F's concurrent-exhaustion evidence was replaced with the stable citation "Task 19F item 3 names `test_concurrent_exhaustion_mints_one_notice`" - verified by `grep -n`: it is now plan line 338 under item 3, so line numbers are not cited. No assertion or gate wording changed.
- [x] **5. Implement revision + ORM index** and current-head assertions together. Test successful 047→046 downgrade separately (index removed, all rows preserved), then refused 046→045 downgrade with v6 rows (stamp remains 046). Do not assume an entire multi-revision downgrade is atomic on SQLite. Extend the existing migration byte check to require the original 46 files byte-identical plus exactly the new 047 file, not replace it with a count-only assertion.
  Evidence: `047_repair_exhausted_event_uniqueness.py` (parent `planning046`) lands the unique conditional index `uq_events_repair_exhausted_run` on `(conversation_id, run_id, type)` with the pinned predicate on SQLite/PG and refuses duplicates with the pinned reason BEFORE creating the index; downgrade drops only the index. `Event.__table_args__` carries the same narrow index so current-head reads see it. `test_planning047_downgrade_drops_index_only_on_sqlite/_on_postgres`: single-revision 047→046 lands GREEN, index gone, every row intact, stamp 046; the following 045 attempt then refuses through 046's coded preflight with the stamp staying 046. The whole-walk refusal keeps its own dialect truth: PostgreSQL's one-transaction walk unwinds atomically (stamp stays at head `planning047`), SQLite lands 046 first then refuses (stamp 046) - both asserted per dialect, matching "do not assume an entire multi-revision downgrade is atomic on SQLite". The migration byte check now proves the 46 BASE files byte-identical AND the on-disk delta exactly `{047 file}` (set diff, not a count-only pin), with heads `planning047 (head)` and a 47-line history. Current-head pins moved together to planning047 in `test_task_continuation_postgres`, `test_task_continuation_decisions_postgres` (docstring notes the refusal walk; its post-refusal stamp assertion now pins the PG-observed `planning047` - whole-walk rollback), `test_session_restore_postgres`, `test_session_checkpoints_postgres`, `test_planning_v2_lane_selection.py:384` (47 revisions applied), `test_task_state.py:1183`, and the runbook head/chain wording in `docs/operations/planning-v2.md` (historical planning046 evidence left untouched).
  - Fix round 1 (review Important 1): the byte check's second proof no longer scans `git diff --stat` lines (real stat output shortens paths and adds a summary line); it now compares NAME SETS - the `git diff --name-only 596296c -- apps/api/alembic` tracked names UNION the `git status --porcelain` additions must equal exactly `{047 file}` - while the byte-identical BASE hash check and the alembic.ini hash stay. Fix round 2 (Minor 2) widened the accepted addition shapes to `?? `/`A `/`AM` (staged-new-file state included) without touching the set equality. The PG upgrade leg of 047 has NO table lock (the revision's upgrade preflight is plain counts; only the DOWNGRADE uses PG `LOCK TABLE`, and the SQLite legs use the no-op-write reserved lock).
  - Fix round 2 (out-of-scope observation): the claim that Alembic "excludes PostgreSQL writers on a not-yet-live schema" was DROPPED. What is actually stated here: the narrow index is created inside the migration step and the step's own duplicate preflight refuses an already-populated collision; nothing in this unit demonstrates writer exclusion for a database that is being mutated concurrently during migration, so the preflight-to-`create_index` window stays an OPEN migration-time consideration (no evidence claimed either way).
- [x] **6. GREEN (credential-free unit, migration host, API-LINT/API-LANE, Alembic):** run the exhaustion file; the selected migration module; API-LINT and API-LANE; verify one Alembic head `planning047`, 47 revisions, zero applied-revision diffs. PG-REGRESSION is NOT claimed here - see item 6b, which stays OPEN.
  Evidence (baseline, unit commit `fbe027c`): exhaustion file `5 passed` (logs `/tmp/opencode/task-19b-green-exhaustion.log` + rerun `/tmp/opencode/task-19b-unit-exhaustion.log`); migration module with the lane selector `20 passed, 0 skipped` (`/tmp/opencode/task-19b-pg-migration-2.log`); API-LINT `uv run ruff check .` clean; API-LANE full sweep `2857 passed / 2 skipped / 0 failed` across 8 shards (`/tmp/opencode/task-19b-lane-sweep.log`) - at or above the credential-free floor 2,852/2/0, same 2 skips, no re-run-to-green. Alembic verified: heads stdout `planning047 (head)`, 47 revision files on disk, 47 history lines; the applied-revision diff claim is dialectic about the git state - BEFORE the unit commit `git diff --name-only 596296c -- apps/api/alembic/versions` was empty with `git status` listing only the new 047 file (the only delta was the untracked addition), and AT the committed head that same diff lists exactly the new 047 file (zero OTHER applied-revision diffs).
  Evidence (fix round 1, base `fbe027c`): exhaustion file credential-free `5 passed` (`/tmp/opencode/task-19b-fix1-unit-exhaustion.log`); migration module with the lane selector `20 passed, 0 skipped` (`/tmp/opencode/task-19b-fix1-pg-migration.log`); API-LINT clean; API-LANE full sweep `2857 passed / 2 skipped / 0 failed` across 8 shards (`/tmp/opencode/task-19b-fix1-lane-sweep.log`) - floor 2,852/2/0 held, same 2 skips.
  Evidence (fix round 2, base `e706170`): exhaustion file credential-free `5 passed` (`/tmp/opencode/task-19b-fix2-unit-exhaustion.log`); migration module with the lane selector `20 passed, 0 skipped` (`/tmp/opencode/task-19b-fix2-pg-migration.log`); API-LINT clean; API-LANE full sweep `2857 passed / 2 skipped / 0 failed` across 8 shards (`/tmp/opencode/task-19b-fix2-lane-sweep.log`) - floor 2,852/2/0 held, same 2 skips. The gates named 1a/4/5 above are green for the assertions those items now make; the unit's exhaustion gates are NOT fully accepted while item 1b and the lock-boundary gate stay open.
  Evidence (fix round 3, base `546babf`): exhaustion file credential-free `5 passed` (`/tmp/opencode/task-19b-fix3-unit-exhaustion.log`, rerun on the final tree `5 passed` in `/tmp/opencode/task-19b-fix3b-unit-exhaustion.log`); migration module with the lane selector `20 passed, 0 skipped` (`/tmp/opencode/task-19b-fix3-pg-migration.log`, rerun `20 passed, 0 skipped` in `/tmp/opencode/task-19b-fix3b-pg-migration.log`); API-LINT `uv run ruff check .` clean; API-LANE full sweep `2857 passed / 2 skipped / 0 failed` across 8 shards (`/tmp/opencode/task-19b-fix3-lane-sweep.log`, rerun identically on the final tree in `/tmp/opencode/task-19b-fix3b-lane-sweep.log`) - floor 2,852/2/0 held, same 2 skips; Alembic `planning047 (head)`, 47 revision files. Those checks are BUILT-ON material only: the unit's exhaustion/047 gates stay NOT complete while `1b`, the lock-boundary contention gate and `6b` are open.
- [ ] **6b. PG-REGRESSION QUALIFICATION remains OPEN for 19B overall (this item stays unchecked):** the selected seven-host run keeps reporting the pre-existing product failures - `plan_invalid` in `test_v6_inbox_admission_pins_worker_execution` (owned by the already-approved Task 19E current-planner/runtime integration) and the intermittent pending-write `OwnershipError` in `test_actual_graph_pending_write_ordering` (owned by Task 19F). Recorded runs, one per round, never re-run to call a flake resolved: baseline `52 passed, 1 failed` (`/tmp/opencode/task-19b-pg-regression-2.log`, the 19F case not reproducing that run) and fix round 1 `52 passed, 1 failed` (`/tmp/opencode/task-19b-fix1-pg-regression.log`, same single 19E failure). Product code was not patched, the cases were not weakened/xfailed/deselected. What this item means for 19B: its narrowly described checks may be BUILT ON, but 19B's unit/exhaustion gates are NOT accepted as complete while item `1b`, the lock-boundary contention gate (owned by Task 19F) and this item `6b` stay open; the PG regression step stays OPEN until those owners land, mirroring the 19A gate split.
- [x] **7. Commit:** `fix: enforce repair exhaustion event identity and fault causes`.
  Evidence: one coherent commit with exactly this subject; staged set = the two emitter/model sources, the new revision, the new exhaustion test file, the seven current-head test pins + runbook doc, and the plan.

### Task 19B gate state (2026-11-22, fix round 4/5 in progress; fix base `0adc537`)
- BUILT-ON CHECKS (this unit's demonstrated evidence, fix round 3): credential-free exhaustion unit `5 passed`, migration host in both dialects with the lane selector `20 passed, 0 skipped`, API-LINT clean, credential-free API-LANE `2857 passed / 2 skipped / 0 failed` over 8 shards, Alembic `planning047 (head)` / 47 revisions, all recorded under `/tmp/opencode/task-19b-fix3-*.log`. The door-level dedup check is green for exactly what it now claims: two separate processes calling the maintained emitter door land one exhaustion event and one notice (per-child DB-side readings, shared event id, one DB-clock `created_at`) and the durable `uq_events_repair_exhausted_run` index refuses a violating row.
- UNIT GATES ARE NOT COMPLETE for 19B: those checks may be built on, but the unit's exhaustion/047 gates stay NOT accepted while (a) item `1b` repeated-fingerprint zero-mint stays open (missing authority: an authorized identical-source reuse route for the maintained source-capture door, `sandboxes/source_versions.py:358-362`; owned by Task 19E), (b) two-process contention AT the emitter's `for_update` lock / landed-recheck boundary stays open - NOT IMPLEMENTED IN THIS UNIT, deferred with its candidate design (a separate real transaction holding the same maintained conversation-scope lock plus observable PG waiter/blocking observations) to Task 19F, the approved owner of its item 3, whose test is
  `test_concurrent_exhaustion_mints_one_notice`, and (c) item `6b` PG-REGRESSION stays open. None of the three, and P16 as a whole, may be labelled green in this plan, the migration host, or the report.
- Fix round 3 implementation: the migration module summary names the door-level property plus the OPEN 19F gate; the renamed test's docstring says NOT IMPLEMENTED IN THIS UNIT with the deferred candidate design instead of any infeasibility claim; the plan's item-6b acceptance sentence and this paragraph are consistent; the invalid-plan, foreign-plan and stale-assessment legs gained before-count snapshots via the maintained `_exhaustion_mint` reader, so item 1a's before-and-after claim is true. Fix-round commit subject: `fix: align exhaustion evidence claims with its open gates`.
- Fix round 4 (re-review 3: 0 Critical / 0 Important / 2 Minor; scoped fixes accepted subject to both documentation corrections): only two documentation changes - (a) the migration module summary and this leg's docstring now separate the observation kinds, each CHILD reporting only its own `Event` readings (landed Event count before and after its door, so each child's own after-door count is 1, plus the landed Event ids and DB-clock `created_at`) while ONLY the PARENT reads the final `(exhaustion_events, exhaustion_notices) == (1, 1)` through the maintained Event/Outbox rows; and (b) every stale "plan line 336" pointer for Task 19F's concurrent-exhaustion evidence replaced with the stable citation "Task 19F item 3 names `test_concurrent_exhaustion_mints_one_notice`" (grep-verified: the item is now plan line 338, so line numbers are no longer cited). No assertion, gate wording or scope changed. Verification this round is only what these edits can affect - credential-free exhaustion file `5 passed`, selected migration host both dialects `20 passed, 0 skipped`, `uv run ruff check .` clean; NO API-LANE sweep was run this round because no test behavior changed, and the fix-round-3 lane logs remain the recorded lane truth. Gates stay open exactly as worded: `1b` (Task 19E), lock-boundary contention (Task 19F), `6b` PG-REGRESSION. Fix-round commit subject: `docs: state exhaustion evidence observations precisely`.


## Task 19C — Shared Python outcome projection and atomic event

**Files**
- Create `apps/api/tests/test_planning_v2_operation_outcomes.py`.
- Modify `apps/api/src/openship/execution/projections.py`, `reads.py`, `publication.py`, `python_publication.py`.
- Modify `apps/api/src/openship/events/schemas.py`, `service.py`.
- Extend only Python-report contract assertions in `apps/api/tests/test_planning_v2_public_api.py` and `test_python_failed_publication.py`.

**Interfaces**
- Replace the current public Python report type with strict/frozen `PythonReportSummaryV2`: existing fields/semantics plus `schema_version: Literal[2]`, `completion_observed: bool`, `exit_code: int | None`; boolean certainty equals exit-known. Keep `project_python_report(db: Session, operation) -> PythonReportSummaryV2 | None`.
- `PythonOperationOutcomeEvent(schema_version: Literal[2], operation: PythonReportSummaryV2)` registered as `"python.operation_outcome"`.
- A focused private helper in `execution/projections.py`, `append_python_operation_outcome(db: Session, *, operation) -> None`, uses the single shared projection and typed `append_schema2_event`; caller must already own the operation publication locks. Import event service locally to avoid a projection/service import cycle.
- Call from both existing terminal publication paths: success `publish_python_result` and typed failure `publish_python_report`, after durable state is flushable and before the caller transaction commits. Existing terminal replay returns must not re-emit. Generic failures without valid typed evidence retain honest unknown/read behavior; no invented completion.

Core assertions:
```python
assert event_payload["operation"] == operation_read["python_report"]
assert operation_event_ids == {first_operation_id, second_operation_id}
assert replay_event_count == initial_event_count
assert rolled_back_event_count == 0
```

- [x] **1. RED:** `test_failed_and_successful_reports_retain_observed_exit_on_reload`, `test_operation_event_matches_shared_projection`, `test_two_operations_in_one_run_emit_two_outcomes`, `test_replay_and_rollback_do_not_duplicate_outcomes`, `test_outcome_payload_excludes_private_state`. Use observed typed envelopes/results, not run status as proof of exit; test null/unknown completion and malformed report fail-closed behavior.
  Evidence: file created; RED captured at `/tmp/opencode/task-19c-red.log` — a MISSING-SYMBOL RED (collection ImportError: no `PythonReportSummaryV2` at all, so the V2/event surface did not exist before the source change). Stated as missing-symbol RED only: it is NOT evidence of per-property behavioral RED, and no behavioral RED was claimed per property.
- [x] **2. Run RED:** `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_planning_v2_operation_outcomes.py`.
  Evidence: `1 error during collection / 1 warning` at `/tmp/opencode/task-19c-red.log` — the same missing-symbol RED.
- [x] **3. Implement V2 projection and current reader annotations**; decode maintained success/failure result contracts, no independent field assembler. Replace current V1 report usages together; do not rewrite durable event history or add a legacy adapter solely for compatibility.
  Evidence (base unit `fbe2a67`): `PythonReportSummaryV1` removed with no alias; `PythonReportSummaryV2` frozen/extra-forbidding with `schema_version: Literal[2]`, `completion_observed`, `exit_code` and a model validator binding certainty == exit-known; `project_python_report` re-reads the failed lane's words from the decoded `FailedPythonReportV1` envelope and the succeeded lane's from maintained `PythonResult` bytes (undecodable -> honest `completion False / exit None`, corrupt failed envelopes still project NULL); `OperationSummary.python_report` annotation and the public-API test docstring wording updated in the same change.
- [x] **3b. STRICT contract + corrupt-success fail-closed (fix round 1, Important 2 + Important 3):** strict validation rejects coercions before the certainty/exit validator, and present-but-contract-invalid success bytes demote `verified`.
  Evidence (fix round 1, focused GREEN `/tmp/opencode/task-19c-fix1-focused-2.log`): `model_config = ConfigDict(extra="forbid", frozen=True, strict=True)`; pinned rejected coercions (string booleans, float exit) raise `ValidationError` BEFORE the validator can be satisfied, and both certainty/exit mismatches refuse outright (`test_planning_v2_public_api.py`). `project_python_report` now splits the two evidence kinds: `success_bytes_valid` from decoding maintained `PythonResult`; a succeeded operation whose result bytes are PRESENT but contract-invalid projects honest unknown (`completion_observed=False`/`exit_code=None`) AND `verified=False` (never a verified public report from corrupt typed results); a lane with NO result bytes keeps the ledger claim — the explicit choice, documented in the projection docstring, because honest absence contradicts nothing. `test_planning_v2_public_api.py` pins both sides (valid-verified lane with typed bytes + ledger record; corrupt-bytes lane demoted) and its absent-bytes `verified is True` pin is reworded to the documented choice; `test_planning_v2_operation_outcomes.py` pins the same corrupt-success and valid-verified lanes on the v6 lane.
- [x] **4. Register and emit the typed event** in each locked publication transaction. Keep event, operation, required artifact transitions and outbox atomic. Existing `tool.failed` already carries an exit code; do not mistake that for reload parity or remove its maintained delivery behavior incidentally.
  Evidence: `PythonOperationOutcomeEvent` in `events/schemas.py` registered under `V6_EVENT_SCHEMAS["python.operation_outcome"]`; private `append_python_operation_outcome(db, *, operation)` in `execution/projections.py` with local event-service import (documented projection/service cycle) and NULL-projection no-emit; called after the durable writes and schema-1 event in `publish_python_result` and `publish_python_report`, inside each caller transaction. `tool.failed` delivery untouched; its existing exit pins still pass.
- [x] **4b. v6-only emission boundary (fix round 1, Important 1):** the single door gates on the durable per-run version, never the production planning flag.
  Evidence (fix round 1): `append_python_operation_outcome` reads the current-revision `Run` row for `operation.run_id` (`runs/models.py`, `server_default="1"`) and returns ZERO events when its maintained `graph_version` is not the v6 Planning value 6 (the authority the maintained v6 gates already check, e.g. `runs/worker.py`); the NULL-projection no-emit stays. `test_legacy_python_publication_mints_no_schema2_outcome` drives a legacy `graph_version=1` python_execute lane on BOTH terminal paths — the gateway success door (`publish_tool_result` → `publish_python_result`) and the typed-failure door (`publish_python_report`, whose legacy source capture has no v6 source version so the typed carrier finishes as the maintained availability failure) plus a manual door leg on a running op — and pins zero `python.operation_outcome` events while `tool.failed` (2) and `tool.completed` (1) schema-1 deliveries, exit words and the durable envelopes/reads stay intact (`Run.graph_version == 1` asserted; the reload read still names the lane, so the gate never hides durable evidence). The production `planning_v2_enabled` flag is untouched (`False`) and never consulted at the door.
- [x] **5. Pin error boundaries:** stale claim/refused/rolled-back publication produces zero new outcome events; no owner/fence/receipt digests/private provider content or unsanitized diagnostics. Corrupt envelope must not become "exit 0" or a verified result.
  Evidence (base unit): `test_replay_and_rollback_do_not_duplicate_outcomes` - terminal replay of the failed call mints zero outcome events and never re-dispatches (`provider.commands` stays 2), a stale-claim publication raises before any durable write, and a rolled-back publication transaction leaves `+0` durable outcome events and the operation `running` while the committed leg lands event + operation transition + one `Outbox(destination="event")` notice atomically (`tool.failed` count 2). `test_failed_and_successful_reports_retain_observed_exit_on_reload` - a hand-built envelope violating the typed contract (exception outcome claiming exit 0) and a non-JSON envelope both project NULL, yield no read `result`, and never surface as exit 0 or a verified lane.
- [x] **5b. Privacy fixtures AT EMISSION + success-path replay/rollback (fix round 1, Minor 1 + Minor 2).**
  Evidence (fix round 1): `test_outcome_payload_excludes_private_state` now seeds the checkpoint session row and the checkpoint receipt row via `_drive_v6_lane`'s `pre_publish` hook BEFORE either terminal publication transaction runs (the diagnostic stderr marker already rode the first consumed stream), so the pinned event payloads are runtime products produced with the private state already durable at emission time; all three markers stay absent from the payload while the ledger keeps them (the seeded session/receipt rows are re-read by PK and keep their marker identities); payload keys are exactly the ten shared-contract keys. `test_replay_and_rollback_do_not_duplicate_outcomes` additionally drives the SUCCESS path symmetric to the failure path: a replayed succeeded call returns the published result (`exit_code 0`) with zero new outcome events and zero new dispatch (`provider.commands` stays 2), and a success emission door run inside a rolled-back transaction shows in-flight `initial + 1` but durable `rolled_back == 0` after rollback.
- [x] **6. GREEN:** run the new file, affected public API/failed-publication tests, API-LINT/API-LANE. Real PG publication contention is added in 19F; do not claim SQLite locks prove it.
  Evidence: the three affected files GREEN together `63 passed, 0 failed` at `/tmp/opencode/task-19c-green2.log` (29.15s); API-LINT `uv run ruff check .` clean; ONE credential-free full API-LANE sweep at `/tmp/opencode/task-19c-lane.log`: `lane total: 2 skipped, 2862 passed` over 8 shards (floor 2,857/2/0 held, +5 = the new file's tests). No live model traffic: static pre-generated mock-transport responses only. PG publication contention remains owned by 19F item 3 - nothing here claims SQLite proves it; carried-open gates stay open as recorded (19E `plan_invalid`, 19F pending-write OwnershipError, 19B item `1b` zero-mint).
  Evidence (fix round 1): focused credential-free run of the five touched/named files `85 passed, 0 failed` at `/tmp/opencode/task-19c-fix1-focused-2.log` (37.32s); the first fix-round focused run `84 passed, 1 failed` at `/tmp/opencode/task-19c-fix1-focused.log` recorded honestly — the one failure was the privacy fixture reading the lane's own session row instead of the seeded marker row, fixed by pinning the seeded row by PK (no assertion weakened). API-LINT `uv run ruff check .` clean; ONE credential-free API-LANE sweep at `/tmp/opencode/task-19c-fix1-lane-sweep.log`: `lane total: 2 skipped, 2863 passed` over 8 shards, 0 failed (credential-free floor 2,862/2/0 held honestly higher, +1 = the new legacy zero-schema2 test, same 2 skips). No live model traffic (static pre-generated mock-transport responses).
- [x] **7. Commit:** `feat: project and publish consistent Python operation outcomes`.
  Evidence (base unit): one coherent commit `fbe2a67` with exactly this subject; staged set = the projection/event/publication sources, the new outcome test file, the extended public-API pins and the plan.

### Task 19C gate state (2026-11-22, fix round 1/5; fix base `fbe2a67`)

- BUILT-ON CHECKS (fix round 1): focused credential-free run of the five touched/named test files `85 passed, 0 failed` (`/tmp/opencode/task-19c-fix1-focused-2.log`, after honestly recording the first run `84 passed, 1 failed` in `/tmp/opencode/task-19c-fix1-focused.log` and fixing the fixture, not the assertion); API-LINT `uv run ruff check .` clean; ONE credential-free API-LANE sweep `lane total: 2 skipped, 2863 passed` over 8 shards, 0 failed (`/tmp/opencode/task-19c-fix1-lane-sweep.log`) — credential-free floor `2,862 / 2 / 0` held honestly higher (+1 = the new legacy zero-schema2 test), same 2 skips. Alembic untouched: no new revision/column (the v6 gate is runtime-only), head stays `planning047`; production `planning_v2_enabled` stays `False`; `apps/web/` untouched; no live model traffic (static pre-generated mock-transport responses, server never contacted); no PG work this unit.
- Fix round 1 implementation: the single emission door `append_python_operation_outcome` gained the durable per-run gate (`Run.graph_version != 6` → ZERO events, NULL-projection no-emit kept), the V2 model is now `strict=True`, and the projection splits honest-unknown from corrupt success evidence (present-but-contract-invalid result bytes → honest unknown + `verified=False`; absent bytes keep the ledger claim, the choice documented in the projection docstring). New/extended pins: legacy zero-schema2 on both terminal paths with schema-1 deliveries and exit words intact, strict coercion/mismatch refusals, corrupt-vs-valid success lanes, privacy fixtures seeded BEFORE publication, success-path replay zero-re-emit and success rollback zero-mint. `test_python_failed_publication.py` stays codec-only (no lane machinery added there). Fix-round commit subject: `fix: enforce v6-only strict outcome publication boundaries`.
- GATES THAT STAY OPEN (carried as recorded, not papered over): 19B item `1b` repeated-fingerprint zero-mint (Task 19E authority), 19B lock-boundary contention at the emitter's `for_update` lock / landed-recheck boundary (Task 19F item 3, `test_concurrent_exhaustion_mints_one_notice`), and 19B item `6b` PG-REGRESSION (owners: 19E `plan_invalid` in `test_v6_inbox_admission_pins_worker_execution`, 19F intermittent pending-write `OwnershipError`). P15 real-PG competing publication stays with Task 19F: the SQLite replay/rollback evidence here does not qualify it. This fix round's acceptance awaits the next scoped review; no gate above is labelled green here.

## Task 19D — Mounted v6 cards and truthful presentation

**Files**
- Create `apps/web/tests/PlanningV2Mount.test.ts`.
- Modify `apps/api/src/openship/runs/tasks/{v6_contracts,v6_projections}.py` and `apps/api/src/openship/events/{schemas,service}.py` only for the authenticated snapshot decision-binding projection described below.
- Extend `apps/api/tests/test_planning_v2_public_api.py` for its read-scope/private-field tests.
- Modify `apps/web/src/types/index.ts`, `stores/chat.ts`, `stores/taskProgress.ts`.
- Modify `apps/web/src/views/ChatView.vue`, `components/chat/ChatStream.vue`, `RunCard.vue`, `TaskTimelineEntry.vue`, `TaskDecision.vue`, `PythonOperation.vue`.
- Modify `components/chat/SessionStatus.vue` only if prop wiring requires it.
- Extend `apps/web/tests/{TaskDecision,TaskProgressStore,PythonOperation,PlanningV2Reload,ChatView}.test.ts`.

**Interfaces**
- TS `PythonReportSummaryV2` mirrors 19C field-for-field; `ToolOperationSummary.python_report` uses that type.
- **Proposed prerequisite scope clarification:** `TaskDecisionBindingV2(FrozenModel)` wraps the existing `request: TaskDecisionRequestV2` plus `session_id: UUID`, `epoch: int`, `allowance_revision: int`. `project_task_decision_binding_v2(db: Session, *, task_id: UUID) -> TaskDecisionBindingV2 | None` reads only the persisted request's validated allowlist (`request_json.session_id`, `session_epoch`, `allowance_revision`); no fresh allocation or authority recomputation on read. Add `task_decisions: dict[UUID, TaskDecisionBindingV2]` to the existing authenticated conversation snapshot, scoped by its already-authorized task rows. No new decision-write API or raw request JSON is exposed. The request's public `expected_digest` is a command binding, never a checkpoint/receipt digest.
- TS mirrors that binding. `TaskCardStateV2` gains `decisionBinding?: TaskDecisionBindingV2 | null` and `lastResult?: TaskDecisionResultV2 | null`; read hydration populates bindings and actual response consumption populates results, never infers a grant. Relevant task events trigger authenticated rehydration so an event-only pending ID does not strand the UI.
- `ChatStream` accepts `tasksV2: TaskCardStateV2[]` and emits `respond-v6: [taskId: string, action: TaskDecisionCommandV2['action'], answer: string | null]`; v6 cards key by durable task ID, not a guessed run.
- `TaskTimelineEntry` accepts a v6 card without requiring a fabricated schema-1 `TaskCardState`; make its existing `card` optional only when a real `v6` is supplied. Pass v6 data and result to `TaskDecision`, preserving current schema-1 behavior where still used.
- `RunCard` accepts `cardV2?: TaskCardStateV2 | null`, derives `lastResult` from that card and passes `laneTaskId` from the store's named linkage. `ChatView` mounts `SessionStatus` from `sessionCards` and routes `respond-v6` to the existing `submitTaskDecisionV2(taskId, command): Promise<void>` store action.
- `v6CommandFor(taskId: string, action: TaskDecisionCommandV2['action'], answer: string | null): TaskDecisionCommandV2 | null` builds only from the hydrated binding, mapping `request.origin_run_id` to command `originating_run_id`, and caching one client request ID per logical request/action for network retries. Missing/stale bindings disable submission; never guess `expected_digest`, session epoch or allowance revision.

Core assertions:
```typescript
expect(wrapper.find('[data-testid="session-status"]').exists()).toBe(true)
expect(retriedCommand).toEqual(firstCommand)
expect(commandWithoutBinding).toBeNull()
expect(reloadedOutcome).toEqual(hydratedOutcome)
```

- [ ] **1. RED read/mount tests:** `test_pending_decision_binding_is_scoped_and_allowlisted` pins owner-visible binding, foreign-task absence and zero raw request JSON/owner/fence leakage in the real snapshot. Web tests require session visible in actual `ChatView` tree; v6 decision reachable from actual stream/run-card child call sites; origin/successor share one task group without changing audit run identity; new outcome event hydration and reload show equal completion/exit/error/source/report fields. Missing binding cannot submit.
- [ ] **2. Run RED:** from `apps/web`, `pnpm test:run -- tests/PlanningV2Mount.test.ts tests/TaskDecision.test.ts tests/PythonOperation.test.ts tests/PlanningV2Reload.test.ts`.
- [ ] **3. Implement the allowlisted read, current type mirrors and mounted prop/event chain**; fold/refresh shared operation and decision reads rather than caching independent authority. A historical event may precede a later verification verdict; never overwrite a newer snapshot with old event state. Obtain all browser command fields through the authenticated snapshot, not full-stack fixture injection.
- [ ] **4. Replace fictional dimension pins:** test fixtures use only the public six dimensions. Display `attempt N` without a denominator when no truthful public cycle total exists, show cycle count separately, and label allowance capacity neutrally. A result's `grant_id` confirms only its actual result, not an inferred repair authorization. No new public denominator/grant field is authorized here.
- [ ] **5. Pin hostile diagnostics and authority:** display bounded sanitized diagnostic text and authorized evidence links; unverified evidence is not a verified deliverable. No generated HTML, automatic downloads or grant inference from headroom; request IDs survive retry and a typed “yes” does not consume a bound continuation.
- [ ] **6. GREEN:** targeted web tests and WEB-GATE; API public-read tests, API-LINT and API-LANE without overlap. Existing API types keep their current authoritative field meanings; the new binding projection contains exactly the reviewed fields needed by the maintained decision command.
- [ ] **7. Commit:** `feat: mount persistent planning cards with truthful outcome labels`.

## Task 19E — Strict model transport and connected credential-free journeys

**Files**
- Create `apps/api/tests/fixtures/planning_v2/model_transport.py`, `journey.py`.
- Extend existing `apps/api/tests/fixtures/planning_v2/{sources,stages}.py`; add scenario response JSON under `responses/`.
- Create `apps/api/tests/test_planning_v2_journeys.py`.
- Extend `apps/api/tests/test_planning_v2_lane_selection.py`.
- Product integration hunks only if a RED composed test exposes an actual missing connection: `runs/{worker,conversation_graph,task_graph}.py`, `runs/sessions/runtime.py`, existing `runs/tasks/{inference,state,v6_state}.py`. No new planner/validator or fabricated validated plan row.

**Interfaces**
- `StrictScriptTransport(responses: tuple[dict, ...], *, record_path: Path | None = None)` exposes `async create(**kwargs) -> object` for the existing provider SDK-shaped fixture clients, plus read-only `requests: int` and `seen: list[dict]`. Return SDK-shaped stream chunks via existing fixture builders; inspect expected stage/message/tool facts before consuming a response.
- `load_script(scenario: str) -> tuple[dict, ...]` reads only local response files; missing/extra/wrong-stage requests raise bounded `AssertionError`. Unlike existing `SequenceTransport`, exhaustion NEVER repeats the last response.
- `install_static_model(monkeypatch, transport: StrictScriptTransport) -> None` supplies the real maintained adapter with a synthetic SDK client factory using `tests/providers/conftest.py::make_adapter`; do not replace model runner or graph nodes.
- `PlanningJourney` in `journey.py` holds the test session factory, artifact store, static transport and real worker/client entry points. Methods `submit(text: str) -> UUID`, `answer(command: dict) -> dict`, `run_until_parked() -> None`, `restart_worker() -> None`, `effect_counts() -> dict[str, int]`. Setup creates accounts/input bytes only; methods call maintained submission/decision/worker doors.

Core assertions:
```python
assert real_provider_calls == 0
assert followup_input_ref == original_output_ref  # exact identity and digest
assert new_task_id != original_task_id
assert followup_thread_id == original_thread_id
assert wrong_mean_verification.status != "passed"
```

- [ ] **1. RED transport tests:** `test_static_transport_refuses_unexpected_or_exhausted_script`, `test_selected_service_model_cannot_fall_back_to_real_provider`. Inject a real-looking credential/endpoint sentinel but a poison real SDK factory; assert zero real-factory calls on normal, missing-response, retry and restart paths.
- [ ] **2. Run RED:** `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_planning_v2_lane_selection.py tests/test_planning_v2_journeys.py`.
- [ ] **3. Implement strict static transport and pure response data**, preserving real adapters and model-runner limits/accounting. Correlation substitutions may bind actual request IDs/refs, never materialize the success or verdict being asserted. Append bounded call/effect metadata to test logs; no raw private request dumps.
- [ ] **4. RED main journey:** `test_discuss_repair_restart_and_exact_artifact_followup`. Submit discussion, clarify in FIFO order, review/confirm the exact plan, observe a real maintained KeyError publication, fresh diagnosis and immutable corrected source, independent output verification/satisfaction, END, new worker, and blue-bars follow-up with the exact old artifact ID/digest. Assert two tasks, one session/thread, no authority transfer and no stale cursor reopening.
- [ ] **5. RED refusal/recovery matrix:** `test_two_tasks_share_context_not_authority`, `test_wrong_mean_is_not_verified`, `test_context_overflow_preserves_input_without_dispatch`, `test_typed_yes_cannot_authorize_bound_continuation`, `test_manual_tool_import_serializes_once`, `test_no_inference_escalation_after_bounded_repair`, `test_task_usage_and_grants_survive_two_episodes`, `test_default_loop_ceiling_is_reported_honestly`. Assert model/tool counts, exact refused dimensions and preserved usage, not just messages.
- [ ] **6. Connect only demonstrated missing runtime edges** and keep the existing planner/executor/backend verifier. Default attempts 1–3, no automatic fourth; do not widen `LoopLimits` silently. Any source-reuse/no-progress prerequisite that cannot be reached safely is recorded as a blocking parent requirement, not “covered” by a different early refusal.
- [ ] **7. GREEN:** selection/journey files, relevant existing integration-journey and repair-loop tests, API-LINT/API-LANE. Confirm fixtures never write operation results, checkpoint receipts, grants or verified statuses as setup. In-memory checkpoints do not claim PG evidence.
- [ ] **8. Commit:** `test: compose persistent planning journeys with strict static models`.

## Task 19F — PostgreSQL faults, publication races and enforced restore

**Files**
- Create `apps/api/tests/integration/test_planning_v2_qualification_postgres.py`.
- Create `apps/api/tests/fixtures/planning_v2/faults.py`.
- Modify `apps/api/src/openship/artifacts/maintenance.py` at the existing `verify-restored` command.
- Extend `apps/api/src/openship/runs/sessions/restore.py` with the audit composition below; existing validators remain read-only.
- Extend `apps/api/tests/test_session_bootstrap_retention.py`, `apps/api/tests/artifacts/test_maintenance_cli.py` and `apps/api/tests/artifacts/test_workspace_maintenance.py` at the existing restore/CLI assertions.
- Add the new integration module's schema-managed entry to `tests/conftest.py`.

**Interfaces**
- `FaultBarrier`: test-only process barrier identified by a named boundary, exposes `reached: multiprocessing.Event`, `release: multiprocessing.Event`. Hooks pause just before/after a real durable commit; the parent kills only the child it started. No new production fault API.
- `audit_restored_sessions(db: Session, *, artifact_store, checkpointer) -> tuple[SessionConsistencyReport, ...]` in `sessions/restore.py`: enumerate existing v6 sessions, invoke `validate_restored_session`, persist `block_inconsistent_session` for inconsistent reports and commit the suspensions before returning. Do not fabricate or automatically rebuild missing state.
- Existing CLI `python -m src.openship.artifacts.maintenance verify-restored` calls that function with maintained `get_checkpointer(settings.database_url)` BEFORE artifact reconciliation can change `ready` rows. Add a frozen dataclass aggregate with `report` (existing artifact `RestoreReport`), `sessions` (JSON-safe public report dumps), `blocked_sessions: int`; `_run_database_command` can keep its dataclass-to-dict behavior. CLI exits 2 for blocked sessions as well as existing artifact failure conditions; public IDs serialize as strings, not raw UUID objects.
- Test schema URLs and scoped artifact roots come from 19A/19E; no source config flips. Ordinary archive/unhide is not redefined as a disaster-recovery audit.

Core assertions:
```python
assert maintenance_exit_code == 2  # inconsistent coordinated restore
assert "missing_artifact_refs" in persisted_report.report_classes
assert blocked_session.status == "blocked"
assert dispatch_count_after_refused_resume == dispatch_count_before_resume
assert process_database == "openship_test"
```

- [ ] **1. RED real PG tests:** `test_two_process_owners_accept_one_lineage`, parametrized `test_expiry_cancellation_and_archive_fence_both_saver_paths` (`put`, `put_writes`), `test_process_death_preserves_commit_boundary` (checkpoint, pending write, accepted head, publication, outbox, decision; before/after). Use scoped real savers and independent processes; barriers prove the intended boundary was reached.
- [ ] **2. Run RED:** `OPENSHIP_TEST_PLANNING_V2_POSTGRES=1 uv run pytest -q -m postgres --ignore=tests/integration/test_tool_admission_postgres.py tests/integration/test_planning_v2_qualification_postgres.py`.
- [ ] **3. Add publication race evidence:** `test_concurrent_python_publication_mints_one_outcome_per_operation` and `test_concurrent_exhaustion_mints_one_notice`. Assert terminal operations, events, outbox counts, charge settlement and accepted checkpoint lineage after recovery. Two distinct operations in one run remain distinct.
- [ ] **4. RED operational restore:** invoke the actual maintenance command in a child configured for the owned schema after coordinated restore. Missing artifact/checkpoint/head/frontier must exit 2, name the exact public ref/class, persist an audit/block, and cause subsequent real admission/worker execution to refuse with zero dispatch. A consistent restore retains exact identity and remains runnable.
- [ ] **5. Implement the maintained CLI composition** and its aggregate result; audit sessions before mutable artifact reconciliation. Test partial failure commits blocks already discovered and never reports a successful audit of an unavailable checkpointer. Maintenance is run with test writers stopped; do not create a globally callable unprotected restore endpoint.
- [ ] **6. Add workload lifecycle cases:** `test_retention_and_archive_preserve_running_session_evidence`, `test_long_wait_and_expiry_preserve_context_without_active_charge`, `test_restart_bound_continuation_preserves_authority`. Exercise actual retained bytes, session head and both saver paths; preserve explicit-delete FK behavior.
- [ ] **7. GREEN:** selected qualification file + PG-REGRESSION, targeted CLI tests, API-LINT/API-LANE. Observe `current_database()=="openship_test"` in each child and no shared-schema fallback; selected privilege/service failures are blockers, never SQLite substitutes.
- [ ] **8. Commit:** `test: qualify PostgreSQL recovery and enforce restored session audits`.

## Task 19G — Authenticated JetStream recovery without QA interference

**Files**
- Create `apps/api/tests/fixtures/planning_v2/broker.py`.
- Create `apps/api/tests/integration/test_planning_v2_jetstream.py`.
- Extend `apps/api/tests/test_planning_v2_lane_selection.py` for broker preflight/ownership tests.
- Read and use `messaging/{topology,consumer,relay,command}.py` and `runs/worker.py`; source edits only for a reproduced integration defect, reviewed before expanding the unit.
- Add the integration module's schema-managed entry to `tests/conftest.py`.

**Interfaces**
- `BrokerScope`: context-managed test value with the actual client/JetStream handle, lane installation UUID, role credential paths (hidden repr) and a list of resources successfully created by this context.
- `open_broker_scope(*, server_url: str, auth_file: Path, installation_id: UUID) -> AsyncContextManager[BrokerScope]`: validate mode 0600 and account/server isolation BEFORE topology mutation. Use `stream_configs`, `consumer_configs`, `ensure_topology` unchanged.
- Stream names `OS_RUNS`, `OS_EVENTS`, etc. are fixed within an account. Different installation subjects are NOT enough. A test-only broker/account with no foreign resources is required; a dev broker can be reused only if this is positively established. If QA streams already occupy that account, fail and request a separately supplied test broker/account—never update/delete them or invent production stream-name prefixes.
- `BrokerScope.close()` deletes only recorded owned resources and closes its connections. It never deletes an existing stream merely because a name matches.

Core assertions:
```python
assert foreign_topology_mutations == []
assert foreign_resources_after == foreign_resources_before
assert broker_delivery_count > committed_effect_count  # deliberate redelivery
assert committed_effect_count == expected_unique_effect_count
```

- [ ] **1. RED isolation tests:** `test_foreign_broker_topology_refuses_before_mutation`, `test_broker_cleanup_keeps_unowned_resources`, `test_selected_broker_missing_or_insecure_auth_fails`. Fake API call spies can prove the preflight refusals; actual broker effects remain real tests.
- [ ] **2. Implement safe broker scope** and run readiness through the maintained topology contract. Copy/extract only required role credentials into private lane files without logging values; do not overwrite dev credential files or alter shared broker accounts.
- [ ] **3. RED real transport cases:** `test_duplicate_and_out_of_order_delivery_do_not_duplicate_effects`, `test_stale_generation_cannot_claim_current_run`, `test_publish_commit_and_ack_crashes_converge`, `test_lost_final_answer_notice_is_recovered`, `test_wait_ack_and_successor_command_survive_restart`.
- [ ] **4. Run RED:** `OPENSHIP_TEST_PLANNING_V2_JETSTREAM=1 uv run pytest -q -m jetstream --ignore=tests/integration/test_tool_admission_postgres.py tests/integration/test_planning_v2_jetstream.py`.
- [ ] **5. Compose actual `RunConsumer`, worker and outbox relay** against 19A's PG schema and the real broker. Route model calls through 19E transport. Fault injection may lose an ack/kill an owned process at a barrier, but may not replace command claim, event publication or worker execution with successful fake results.
- [ ] **6. Assert durable and external effects:** broker redelivery is observed while committed model/tool effects remain unique; origin terminal status, bound successor/grant, task charges and final-answer identity remain correct. An unknown possibly dispatched sandbox action stays uncertain, with no automatic replay.
- [ ] **7. GREEN:** selected broker file, selection tests, applicable 19F tests, API-LINT/API-LANE. Check foreign broker state untouched and test schema cleanup repeatable. Unsupported broker version/topology remains an explicit selected failure.
- [ ] **8. Commit:** `test: qualify planning recovery over authenticated JetStream`.

## Task 19H — Actual sandbox, child processes and browser qualification

**Files**
- Create `apps/api/tests/full_stack/planning_v2_harness.py`, `planning_v2_process.py`, `test_planning_v2.py`.
- Create `apps/web/tests/full-stack/planning-v2.spec.ts`.
- Extend `apps/api/tests/test_planning_v2_lane_selection.py` for child-environment/browser prerequisites.
- Update `docs/operations/planning-v2.md` with executable setup/selection/cleanup commands and deterministic boundaries.
- Read/reuse safe process/port/profile helpers from existing full-stack harnesses; do not import their database CREATE/DROP helpers or scripts that replace the model runner.

**Interfaces**
- `PlanningStack`: context-managed process harness with `api_url: str`, `web_url: str`, `scope: PgTestScope`, `broker: BrokerScope`, `artifact_root: Path`, `call_log: Path`; `start()`, `restart_worker()`, `stop()` affect only its children.
- `planning_v2_process.py` has explicit `--role api|worker|relay` arguments. Builds a sanitized environment with scoped `DATABASE_URL`, test-only role auth, synthetic model profile/script, artifact root, selected immutable sandbox profile and v6 flag for this process only. It uses real API/worker/relay entry points; the only model replacement is the SDK transport.
- `PlanningStack.run_browser() -> CompletedProcess` invokes the existing dedicated Playwright full-stack command with ephemeral account/conversation/base-URL configuration. Missing selected configuration fails before browser actions, never quiet-skips.

Core browser/service assertions:
```typescript
expect(afterReload).toEqual(beforeReload) // compare normalized public state
expect(submittedRetry.client_request_id).toBe(submittedFirst.client_request_id)
expect(committedSuccessors).toHaveLength(1)
expect(committedGrants).toHaveLength(1) // single-grant action in this scenario
expect(remoteModelRequests).toBe(0)
```

- [ ] **1. Prepare infrastructure safely:** verify existing stack/project ownership; derive/update only ignored/process `TEST_POSTGRES_URL` to `openship_test`; confirm the manual-QA `DATABASE_URL` is unchanged. Use `scripts/openship-stack -e dev --sandbox start` only after preview confirms no conflicting recreation/migration. Reuse existing ready services; do not run reset/purge/credential rotation or a build implicitly.
- [ ] **2. RED child-preflight tests:** `test_full_stack_child_environment_cannot_use_manual_qa_or_real_model`, `test_selected_full_stack_missing_profile_or_image_fails`, `test_selected_browser_missing_configuration_fails`. Assert DB/schema/broker ownership and that no real provider factory or QA process is invoked.
- [ ] **3. Implement process harness**, initializing migrations and saver before workers. The actual OpenSandbox client/gateway and selected managed image stay real; static model/source transport is explicit. Stop/detach only children this harness owns and drop only its schema after pools/processes close.
- [ ] **4. RED full-stack scenario:** `test_actual_sandbox_repair_restart_and_exact_prior_artifact` enters application HTTP submission, confirms the exact plan, retains an actual KeyError traceback, obtains fixture-driven diagnosis/corrected source, executes it in the actual sandbox and independently verifies numeric output/image. Restart worker; follow-up stages the exact earlier artifact into a new task. No prewritten operation/verdict/image counts as this outcome.
- [ ] **5. RED browser scenarios:** `streaming and reload preserve session and Python evidence`, `a bound continuation after restart creates one successor`, `hostile diagnostic text stays inert and typed yes grants nothing`. Exercise the mounted UI from 19D, not a component fixture or API-only read. Capture request IDs across lost acknowledgement/retry and compare resulting durable successor/grant counts.
- [ ] **6. Run selected full-stack/browser:** `OPENSHIP_FULL_STACK_PLANNING_V2=1 uv run pytest -q -m full_stack --ignore=tests/integration/test_tool_admission_postgres.py tests/full_stack/test_planning_v2.py`; the harness invokes `OPENSHIP_FULL_STACK_PLANNING_V2=1 pnpm test:e2e:full-stack -- tests/full-stack/planning-v2.spec.ts` against its own processes. Do not point Playwright at manual-QA accounts/conversations.
- [ ] **7. Add exhausted/wrong-result full-stack variants**, preserving independent verification and no-inference escalation. Record actual loop/profile ceilings; if default settings stop before the claimed third attempt, fix the demonstrated current behavior or report the acceptance gap, never widen only the fixture.
- [ ] **8. GREEN final code gates:** run API-LINT, API-LANE, WEB-GATE, PG-REGRESSION, the new qualification PG file, JetStream selector and full-stack/browser selector sequentially. Record versions and synthetic boundaries for every lane; no provider-live command exists for Task 19.
- [ ] **9. Commit:** exactly `test: qualify persistent planning and repair journeys`, with explicit files and scanned message. Unit review then whole-subplan merge-grade review; Critical/Important findings require fix/re-review before docs close.

## Spec-to-unit acceptance map

| Spec property | Implemented/evidenced by | Evidence must not be replaced by |
| --- | --- | --- |
| P1 connected journey | 19E; actual sandbox/browser in 19H | Independent seeded success fragments |
| P2 exact input authority | 19E/19F | Filename inventory or context visibility |
| P3 guarded ownership | 19A/19F | In-memory saver or thread-only process claims |
| P4 commit-boundary recovery | 19F/19G | Sleeps without a reached barrier |
| P5 broker recovery | 19G | Fake broker or direct ledger insertion |
| P6 successor authority | 19E/19F/19H | Client-side grant state |
| P7 accounting/limits | 19E/19F | Reset usage or widened test-only limits |
| P8 verification/satisfaction | 19E/19H | Model claim, zero exit or image presence alone |
| P9 bounded/no-progress repair | 19B/19E/19H | An earlier unrelated refusal |
| P10 waits/manual/typed yes | 19E/19F/19H | Consent inferred from conversation text |
| P11 context/private state | 19C/19E/19F | Windowing/clipping or public private-continuation fields |
| P12 mounted public parity | 19C/19D/19H | Event-only exit fields or unmounted component tests |
| P13 enforced restore | 19F | Validator flag without operational suspension/refusal |
| P14 retention/lifecycle | 19F | Rows surviving without the checkpoint/artifact bytes |
| P15 operation event identity | 19C/19F | One event per run for multiple operations |
| P16 exhaustion/migration | 19B/19F | Broad swallowed exceptions or changed old revisions |
| P17 default-off/static isolation | 19A/19E/19G/19H | Existing credentials as permission or hidden live fallback |
| P18 QA/resource isolation | 19A/19G/19H | Database drops or fixed-name shared broker cleanup |

## Coordinator close and Task 20 handoff

- [ ] Review every property result and each authorization boundary. Any required missing no-progress, default-limit, service or browser proof remains a blocking open gate; document partial implementation separately instead of marking full Task 19 qualification.
- [ ] Re-measure final-head API/web/service gates and confirm one head `planning047`, 47 revisions, old revision bytes intact, source v6 gate disabled, no model-service access, no QA database connections and no foreign-resource cleanup.
- [ ] In one separate `docs:` commit, update this plan's checked status/evidence, parent §Task 19/database amendment, master ledger and `docs/validations.md`; retain explicit deferred alpha/source-reuse/cosmetic owners. Update runbook commands and the test-database/safe broker isolation requirements, not historical Task 18 claims.
- [ ] Handoff to Task 20: exact tested head, versions, static fixture boundaries, passed/blocked matrix and reusable actual-sandbox/browser harness. Task 20 owns real-provider/source qualification, human acceptance and any separately authorized live execution. No automatic production activation, roadmap unpause, push or merge.

## Plan self-review

Spec sections 1–3 map to constraints/dependencies; section 4 to 19A/19E/19H;
section 5 and the database amendment to 19A/19G/19H; section 6 to 19C/19D;
section 7 to 19B; P1–P18 are mapped above; sections 9–11 map to ownership,
verification and close/handoff. Five review-focus risks each have named tests.
Service adapters preserve original fixture return shapes; all new shared helper
interfaces are defined at their owning unit. No live-model lane is introduced.

The user approved execution of this plan using the selected subagent-driven
method. Preserve the per-unit review gates and record verified progress above.
