# Task 15 — Task-Owned Continuation and Repair Decisions — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan unit-by-unit. Steps use checkbox (`- [ ]`) syntax for tracking.

**STATUS 2026-11-20: CLOSED** — all four units accepted + one pre-close hygiene fix; whole-subplan merge-grade review **READY WITH MINORS** (0 Critical/Important outstanding). Chain: 15A `eea1ffd` · 15B `18af7b5` · 15C `b948720` + fix `e9347ab` (hard-cap effective-allowance rule, ruling R3) · 15D `5730502` + M1 hygiene fix `d9c9655` · this docs close. Credential-free lane at final head **2,760 / 2 / 0** (floor chain 2,740 → +3 → +2 → +11 → +4 → +0, every new test accounted). Alembic head now `046_task_continuation_decisions` (DECISION D1). Evidence entry: `docs/validations.md` (Task 15 section). Next work: parent **Task 16**.

**Goal:** Land parent Task 15: task-owned v6 continuation/repair decisions consumed atomically into explicit, independent, server-minted grants — closing the `cycle_grant_unavailable` seam blocker 5 pinned — plus the `046_task_continuation_decisions` durable records (user DECISION D1).

**Architecture:** Additive durable records (v6 `schema_version` discriminator on the two existing decision tables + a grant ledger + successor association) behind frozen contract types; one request per task allocated idempotently; `apply_task_decision_v2` consumes request → grants → allowance revision → task transition → command/result → successor intent in ONE transaction; `validate_attempt_cycle` stays the single cycle authority and is admitted-to only by an exact unconsumed grant.

**Tech Stack:** Python 3.13 / SQLAlchemy 1.4 + Alembic (apps/api), pydantic frozen contracts, pytest credential-free lane + postgres-marked PG modules, FastAPI routes.

**Spec:** [task-15 design spec](../specs/2026-11-20-task-15-task-owned-continuation-and-repair-decisions-design.md) (D1 + P1–P7 approved 2026-11-20). Executors read both documents.

## Global Constraints

- BASE is code head `2dbb3e7` (spec docs commit); tree clean; verify before each unit.
- Alembic: 046 lands at 15A ONLY — head becomes `046_task_continuation_decisions` (46 revisions); additive nullable/versioned fields only; legacy rows `schema_version` server_default `1`; downgrade refuses when it would discard v6 decision/grant data; no other unit may add a revision.
- Credential-free lane only for normal work: every pytest carries `--ignore=tests/integration/test_tool_admission_postgres.py`; canonical lane (`apps/api`: `env -u TEST_POSTGRES_URL PYTEST_ADDOPTS='--ignore=…' uv run python scripts/run_selected_tests.py --full-lane`) must never regress below **2,740/2/0**; new credential-free tests only move it up.
- PG evidence follows the 5B pattern exactly: `TEST_POSTGRES_URL` assembled into the PROCESS environment only (container `openship-sdd-pg` :55432, plain `docker start`; password via `docker exec openship-sdd-pg printenv POSTGRES_PASSWORD` read at runtime, never echoed/committed). NEVER touch the model server on 127.0.0.1:1212.
- `config.py:33 planning_v2_enabled = False` and `:34` field contract UNTOUCHED (monkeypatch at test level only). No new stop kinds; `RETRYABLE_ERROR_CODES` unchanged.
- v5 decision surface (`runs/tasks/decisions.py`, `POST /api/runs/{run_id}/task-decisions`, schema-1 responses) byte-for-byte untouched.
- `validate_attempt_cycle(*, attempt_ordinal, cycle_ordinal, total_attempts, grant_id)` keeps its exact signature; blocker-5 pin `validate_attempt_cycle(1, 2, 3, None)` → `cycle_grant_unavailable` and the initial-cycle `cycle_grant_invalid` refusal STAY green — grants only add an admitted path for cycle ≥ 2.
- Grants are server-minted from the task's pinned `TaskBaseAllowance` (`model_turns=128`, `generation_attempts=256`); no client field carries a numeric allowance. Grants never touch `usage`/`consumed`.
- Never weaken existing assertions; strengthen instead. One commit per unit, exact subject, fresh `/tmp/opencode` message file, explicit paths on add/commit (never `-A`/`-a`/amend), rayloc staged scan must pass; tree clean after each unit.
- Dispatch policy: exactly ONE subagent in flight; ALL agents (implementers + reviewers) on `strata/qwen3.8-flash-next-coder-iq1_m` (current user policy).
- Task 16/17/18/19/20 doors stay untouched: no graph-side resume, no public schema-2 payloads, no service activation, no Task 19 module.

## Review Focus

Input classes a user of this surface will hit that no task name directly — each pinned by a test in the owning unit:

1. Legacy v5 decision rows must gain zero v6 meaning — `schema_version=1` rows still serialize byte-identically and v6-only constraints must not bind them (→ 15A).
2. A consumed-and-expired request replayed by a NEW command must refuse 410 while the committed command still replays its result and cannot re-grant (→ 15C).
3. A hard cap narrowed between request creation and apply must disable the grant via the `allowance_revision` pin — no counter resets (→ 15C).
4. A client that fabricates `grant_id` for a cycle-1 attempt stays refused (`cycle_grant_invalid`) (→ 15C).
5. Archive/cancel/terminal task with an open grant request must dispatch nothing — no successor run, no outbox entry (→ 15D).
6. While one request is open, allocating a second (any kind) returns the existing one, never a second (→ 15B).

---

### Task 15A: Versioned durable records — migration 046, grant ledger, successor association

**Files:**
- Create: `apps/api/alembic/versions/046_task_continuation_decisions.py` (revision `planning046`, parent `planning045`)
- Modify: `apps/api/src/openship/runs/tasks/models.py` (after `TaskDecisionCommandRecord`: `schema_version` columns on `task_decisions` + `task_decision_commands`, `TaskGrantRecord`, v6 uniqueness/constraint table args)
- Test: `apps/api/tests/test_task_continuation_decisions_models_v6.py` (credential-free)
- Test: `apps/api/tests/integration/test_task_continuation_decisions_postgres.py` (postgres-marked, pattern of `test_task_input_authority_migration.py`)

**Interfaces (produces for 15B–15D):**
- `TaskGrantRecord(Base)`: `id` PK; `task_id` FK CASCADE; `origin_run_id` FK runs; `decision_id` FK `task_decisions` CASCADE; `kind` String(24) ∈ {`execution_continuation`,`repair_cycle`}; `cycle_ordinal` Int nullable (repair grants pin the cycle; continue grants NULL); `increments_json` (per-dimension pinned increments at minting — the ONLY numeric carrier); `allowance_revision` Int; `state` ∈ {`open`,`consumed`} default `open`; `created_at`, `consumed_at` nullable. Uniques: `("task_id","decision_id","kind")` (one grant per decision per kind; combined mints exactly two: continue + repair) + guarded unique index over `("task_id","cycle_ordinal")` where `kind='repair_cycle' AND cycle_ordinal IS NOT NULL` (one grant per task per future cycle) + CHECK on kind/state.
- `task_decisions` gains: nullable `schema_version` (server_default 1); nullable `resuming_run_id` FK runs (origin→successor association); `kind` CHECK widened ONLY for `schema_version=2` to admit `execution_continuation|repair_cycle|combined_continuation`; v6 open-request uniqueness `Index(..., "task_id", unique=True, postgresql_where/sqlite_where: state='open' AND schema_version=2)`; CHECK `resuming_run_id IS NULL OR schema_version = 2`.
- `task_decision_commands` gains nullable `schema_version` (server_default 1) and CHECK admits new v6 actions only when `schema_version=2`; legacy `ck_task_decision_commands_action` untouched.

- [ ] **1. RED** — `test_task_continuation_decisions_models_v6.py`: `test_grant_record_carries_pinned_increments_only` (`TaskGrantRecord` columns set equals the documented field set — the only numeric allowance carrier is `increments_json`); `test_v6_open_request_unique_per_task_legacy_untouched` (SQL compile of table args: legacy `uq_task_decisions_open_run` on `run_id` present unchanged; v6 unique index over `task_id` guarded `state='open' AND schema_version=2`; legacy kind CHECK unchanged); `test_legacy_decision_rows_default_to_schema_one` (freshly built base schema via `setup_db`-style helper used by existing model tests: legacy decision row serializes `schema_version == 1`).
- [ ] **2. Verify RED** credential-free: `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_task_continuation_decisions_models_v6.py` — expect import/column failures.
- [ ] **3. Implement** migration 046 + `models.py` additions per the interfaces block (additive only; `downgrade()` drops the v6-guarded indexes/columns/grant table and REFUSES (raises with message) when a query finds any `schema_version=2` decision, grant, or `resuming_run_id` row — mirror the 045 downgrade preflight wording).
- [ ] **4. Verify GREEN** credential-free (module above).
- [ ] **5. PG leg** — `tests/integration/test_task_continuation_decisions_postgres.py` (postgres-marked; `from tests.integration.postgres import bounded_postgres_url`): `test_fresh_schema_upgrades_to_planning045_then_046` (owned schema at head-045, `_run_alembic(... "upgrade","head")` returncode 0, 46 revisions, new table present); `test_populated_upgrade_from_inbox038_preserves_v5_decisions` (seed a v5 decision/command pair at inbox038 chain like the 045 module's one-sided-metadata seed; after upgrade assert `schema_version == 1` and untouched digests); `test_downgrade_refuses_when_v6_decisions_exist` (mint one v6 row via `TaskGrantRecord` insert, assert downgrade non-zero + message). Run BOTH credential-free-deselected and PG-enabled per 5B pattern; record counts (expect 3/0 on PG).
- [ ] **6. Commit** — subject exactly `feat: persist versioned task-owned decision and grant records`; files above.

### Task 15B: Contract shapes and the bound request allocation

**Files:**
- Modify: `apps/api/src/openship/runs/tasks/v6_contracts.py` (after the criterion arms: `TaskDecisionCommandV2`, `TaskDecisionRequestV2`, `TaskDecisionResultV2`, `TaskSummaryV2` imported from `v6_projections`)
- Create: `apps/api/src/openship/runs/tasks/v6_decisions.py` (module header + `prepare_continuation_request`; consumption arrives in 15C)
- Modify: `apps/api/tests/test_task_decisions_v6.py` (new; grows through 15C–15D)

**Interfaces (produces):**
- Contracts frozen per spec §3 verbatim (fields, `schema_version=2`, action Literal incl. the 5 new v6 actions, kind Literal for the 3 new request kinds, text bounds on `answer`/`provide_guidance`).
- `prepare_continuation_request(db: Session, *, task_id: UUID, originating_run_id: UUID, kind: Literal["execution_continuation","repair_cycle","combined_continuation"], now: datetime) -> TaskDecisionRequestV2` in `v6_decisions.py`: idempotent (an open v6 request for the task is returned as-is, ANY second allocation while open returns it), digest per spec (session/epoch/task/origin, revision, evidence refs, usage/reservations, limiting dimensions, exact proposed grants, hard caps, expiry), `expires_at = now + 24h` default, consumes no generation (no grant row, no allowance revision bump).

- [ ] **1. RED** — in `test_task_decisions_v6.py`: `test_prepare_continuation_request_allocates_one_open_request_per_task` (prepare twice, same kind → identical `request_id`; different kind while open → SAME open request returned, never a second row; assert exactly one `task_decisions` row with `state='open' AND schema_version=2`); `test_request_digest_covers_grants_and_hard_caps` (change usage/hard-cap fixture between two fresh preparations → different `expected_digest`; assert request carries it).
- [ ] **2. Verify RED** credential-free: `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_task_decisions_v6.py` (missing module → fail).
- [ ] **3. Implement** contracts (exact Literal sets from spec §3) + `prepare_continuation_request` (flush + durable `TaskDecisionRecord` row `schema_version=2`; return contract view).
- [ ] **4. Verify GREEN** credential-free (module above); contracts import-clean under `ruff check`.
- [ ] **5. Commit** — subject exactly `feat: allocate one bound v6 continuation request per task`.

### Task 15C: Atomic consumption — grants, linear growth, cycle unlock, idempotency, refusals

**Files:**
- Modify: `apps/api/src/openship/runs/tasks/v6_decisions.py` (add `apply_task_decision_v2` core: consume/mint request → grants → allowance revision → task transition → command/result records; successor/outbox DEFERRED to 15D — 15C records `resuming_run_id` as None)
- Modify: `apps/api/tests/test_task_decisions_v6.py`

**Interfaces (consumes/produces):**
- Consumes: 15A records, 15B contracts/`prepare_continuation_request`.
- Produces: `apply_task_decision_v2(db: Session, *, principal_id: UUID, task_id: UUID, command: TaskDecisionCommandV2, now: datetime) -> TaskDecisionResultV2` (caller commits; internal refusals are `ValueError`-family codes with stable names incl. `decision_uncertainty` (P4 placeholder for 15D), `grant_hard_cap`, `request_expired`, `command_conflict`, `scope_mismatch`, `revision_stale`, `stale_evidence`; 15D maps them to HTTP).
- Grant minting: one `TaskGrantRecord` per granted dimension-set, server-pinned increments `model_turns=+128`, `generation_attempts=+256` (one base unit each per spec §5); `allowance_revision` bumps on grant; `usage`/`consumed` untouched.
- Cycle unlock (P3): `validate_attempt_cycle` body extended ONLY to admit `cycle_ordinal ≥ 2` when `grant_id` names an unconsumed `TaskGrantRecord(kind="repair_cycle", cycle_ordinal=cycle_ordinal)` for the command's task; first attempt of that cycle marks it `consumed`; initial cycle never carries a grant (existing refusals first).

- [ ] **1. RED** — the four plan-mandated tests (exact names), credential-free, composed over the maintained lane helpers (seed a v6 task/allowance row like `test_task_allowances_v6.py` fixtures):
  - `test_continue_limits_grow_linearly`: apply `continue_execution` twice → effective allowances after each grant are `model_turns [128, 256, 384]`, `generation_attempts [256, 512, 768]`; `allowance_snapshot.consumed`/`usage` unchanged across grants.
  - `test_general_continue_does_not_grant_repairs`: continue grant only → `validate_attempt_cycle(4, 2, 3, None)` still raises `cycle_grant_unavailable`.
  - `test_combined_request_displays_and_grants_both`: `combined_continuation` request + `continue_and_repair` command → exactly two `TaskGrantRecord` rows (continue + repair for cycle 2), result `grant_id` names the continuation grant (P2 note), both readable from the task record.
  - `test_guidance_alone_creates_no_run_or_grant`: `provide_guidance` (text bounded, e.g. "warm the oven first") → grants 0, successor association NULL, task still has the request consumed; guidance text persisted in the command record.
- [ ] **2. Verify RED** credential-free (module above).
- [ ] **3. Implement** the consumption transaction (order per spec §4 minus successor/outbox), replay ledger (same `client_request_id` or same consumed `request_id`+payload → committed result; different payload → `command_conflict`), expiry rules (P7: `now > expires_at` on an OPEN request → `request_expired`; committed command replayable after expiry, cannot grant again), hard-cap rule (P6: grant refused when increment would cross a pinned hard cap; caps/usage never move), `allowance_revision`/`expected_digest`/`plan_revision` staleness refusals, and P3 cycle unlock inside `validate_attempt_cycle` (refusal order: initial-cycle fabrication first, then grant match).
- [ ] **4. GREEN extras** — pin Review Focus 2–4 in-module: replayed-consumed-expired legs; `grant_hard_cap` refusal (fixture with `hard_caps` narrowed via the existing `AllowanceSnapshot` fixture route — no config change); fabricated `grant_id` on cycle 1 stays `cycle_grant_invalid`; re-pin 5C's leg: `validate_attempt_cycle(1, 2, 3, None)` refusal still raised; and `test_command_binding_epoch_and_origin_must_match` (command `session_id`/`epoch`/`originating_run_id` diverging from the persisted session identity/request origin → refusal, no grant).
- [ ] **5. Verify GREEN** credential-free (module + guard run with `test_task_allowances_v6.py`, `test_task_verification_v6.py`, `test_python_repair_loop_v6.py`, `test_planning_v2_integration_journeys.py` all green — the J11 pin unchanged).
- [ ] **6. Commit** — subject exactly `feat: consume continuation requests into pinned explicit grants`.

### Task 15D: Successor intent, uncertainty ordering, route + HTTP mapping — full GREEN checklist

**Files:**
- Modify: `apps/api/src/openship/runs/tasks/v6_decisions.py` (successor Run + outbox intent + uncertainty guard)
- Modify: `apps/api/src/openship/runs/tasks/routes.py` (add `POST /api/tasks/{task_id}/decisions`; legacy route untouched)
- Modify: `apps/api/tests/test_task_decisions_v6.py`

**Interfaces (consumes/produces):**
- Consumes: 15C `apply_task_decision_v2` and its internal refusal codes.
- Produces: successor creation (P5) — grant-bearing actions create the resuming `Run` + dispatch/outbox intent through the maintained Task 12 lane machinery in the SAME transaction, record `resuming_run_id` on the decision, successor-intent uniqueness enforced by 15A's constraints; Task 16's `admit_task_successor` consumes this later (NOT implemented here). HTTP mapping per spec §3 (404/409/410/422) at the v6 route.

- [ ] **1. RED** — `test_grant_action_creates_exactly_one_successor_run` (continue grant → one new `Run` + one outbox intent + `resuming_run_id` set; replay of the same command creates NO second run — successor-intent uniqueness); `test_stale_evidence_changed_plan_archive_cancel_dispatch_nothing` (table-driven: each of archive, cancel, changed plan revision, stale evidence digest → `apply` refuses and NO run/outbox/grant rows exist); `test_uncertain_lane_blocks_grants` (unsettled 5A dispatch state → internal `decision_uncertainty` refusal before any grant — P4); `test_v6_decision_route_matches_schema_two_and_legacy_stays` (FastAPI test client: new route 422/409/410/404 legs per mapping; legacy v5 route response byte-identical to pre-change snapshot).
- [ ] **2. Verify RED** credential-free.
- [ ] **3. Implement** successor creation + uncertainty ordering (P4) + route registration (URL `task_id` and principal must match every persisted binding; UUIDs parsed explicitly at the boundary; internal contracts untouched).
- [ ] **4. Verify GREEN** credential-free: full `test_task_decisions_v6.py` + guard set above; then coordinator re-measure of the canonical lane — expect 2,740 + Σ(new credential-free tests) / 2 / 0 and record the new floor.
- [ ] **5. PG leg (optional if 15A's covers migration)** — skip unless the migration test misses a populated-046-with-grants seed; record why either way.
- [ ] **6. Commit** — subject exactly the parent-mandated `feat: authorize explicit task continuation grants`.

---

## Close-out (after all units accepted)

Per-unit reviews (same Qwen model, Acceptable gate) then a whole-subplan merge-grade review; docs close in one commit: sub-plan status block, parent plan §Task 15 strike-through with commit chain, master ledger lane floor + next-sequence (Task 16 next), and the `docs/validations.md` evidence entry (grant arithmetic observed, cycle unlock observation replacing the pinned refusal ONLY with grants, PG migration counts, carried OPEN: Task 16 handoff, 17A projections, park-path disposition).
