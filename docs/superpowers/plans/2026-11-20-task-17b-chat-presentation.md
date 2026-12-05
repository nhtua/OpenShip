# Task 17B — Chat Presentation — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan unit-by-unit. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Land parent Task 17B: the browser renders Task 17A's exact public payloads — live and reloaded task cards, session-status card, task-grouped timeline with constituent run audit cards — with bound continuation controls (attempt labels, both grant types, hard-cap refusals), failed evidence never an affordance, and hostile durable text inert.

**Architecture:** `src/types/index.ts` gains field-for-field TS mirrors of the maintained pydantic contracts (schema-2 `TaskSummaryV2`/`TaskDecisionCommandV2`/`TaskDecisionResultV2`, `SessionSummaryV1`, `PythonReportSummaryV1`, `AllowanceLine`, `SessionBlockerSummary`, `ArtifactRef`) alongside untouched legacy types. `services/api.ts` gains `taskDecisionV2Api` on the maintained route `POST /api/tasks/{task_id}/decisions` plus the parent-bound `submitTaskDecisionV2` wrapper that preserves retry request identity. `stores/taskProgress.ts` folds schema-2 events + snapshot into a new `TaskCardStateV2` (snapshot authoritative, reload without old SSE); `stores/chat.ts` groups the timeline by `task_id`. Presentation: new `SessionStatus.vue` + reworked `PythonOperation.vue`, `TaskDecision.vue`, `TaskPlan.vue`, `TaskTimelineEntry.vue`, `RunCard.vue`, all text-interpolation only (no `v-html` on projection paths).

**Tech Stack:** Vue 3 / Pinia / axios (`@/services/api` mocked in tests) / vitest + @vue/test-utils; web lane gates `pnpm test:run`, `pnpm typecheck`, `pnpm build`.

**Spec:** [task-17b design spec](../specs/2026-11-20-task-17b-chat-presentation-design.md) (D1–D6 **user-approved 2026-11-20**; P1–P9). Executors read both documents; the spec is the binding authority on any conflict.

**Parent:** [Task 17B §523](2026-11-13-planning-v2-conversation-continuity-and-python-repair.md:523) (binding files/tests/interfaces; parent commit subject `feat: present durable repairs and continuation controls` lands on 17B3). Closed sibling: [Task 17A sub-plan](2026-11-20-task-17a-public-projections.md) (CLOSED; payload authority `v6_projections.py` / `runs/sessions/projections.py` / `execution/projections.py` / `v6_contracts.py` — 17B mirrors, never redefines).

**Status:** **CLOSED 2026-11-20** — units 17B1 `27ea168`, 17B2 `0ad93bc`, 17B3 `4cc3d1a` (parent-mandated `feat: present durable repairs and continuation controls`), 17B4 `6adb3d8` (TEST-ONLY strengthening). Unit reviews all **Approved (with observations)** — 0 Critical/Important across units, 0 fix rounds. Whole-subplan merge grade **READY WITH MINORS** (0 Critical/Important; 4 Minors carried with owners: 17B-1 attempt/grant-label fixture dimensions → Task 18 carrier + spec re-pin, 17B-2 repair-grant headroom naming → Task 18, 17B-3 runtime wiring of folded v6 props into ChatStream/ChatView → integration follow-up (Task 19/activation), 17B-4 ledger accept-count accuracy → coordinator, corrected). api lane floor **2,799 / 2 / 0** held UNCHANGED (web-only: 0 `apps/api` files touched subplan-wide, re-measured at close head, credential grep 0). Web lane: BASE 43/443 → 44/452 (17B2) → 45/463 (17B3) → **45/466 at `6adb3d8`** + `pnpm typecheck` + `pnpm build` GREEN at close head. BASE was docs head `08a7fa2`. Spec + plan user-approved 2026-11-20.

## Global Constraints

- Dispatch policy: exactly ONE subagent in flight; implementers `strata/qwen3.8-flash-next-coder-iq1_m`; reviewers (unit + fix re-reviews + merge-grade) `opencode/hy4-flash-free`.
- Commit discipline: one commit per unit, fresh `/tmp/opencode` message file, explicit paths on add/commit (never `-A`/`-a`/amend), rayloc staged scan must pass (accept reviewed false positives into `.rayloc.yaml`, never weaken content), tree clean after each unit. No push, no merge without user consent.
- **Web-only.** No `apps/api/**` file touched; api lane (credential-free, `--ignore=tests/integration/test_tool_admission_postgres.py`) never regresses below **2,799 / 2 / 0**; Alembic head stays `planning046`; `config.py:33 planning_v2_enabled = False` untouched.
- Legacy preservation: every legacy web type (`TaskSummary` schema-1, `TaskCardState`, legacy `taskDecisionApi`) byte-untouched; legacy cards keep rendering from the OLD lane; composer FIFO submission mechanics untouched beyond the retry-identity pin.
- The mirror is TYPE-only: no client serializer, no client-side authority — the backend's route is the single door; no new HTTP surface (session card data arrives via the existing conversation snapshot response).
- No `v-html` on any projection path; every durable string (diagnostics, `error_code`, source/report labels, blocker reason, `goal`/`summary` plan prose) crosses through text interpolation.
- Status words are READ, never inferred: display never implies backend authority (run success ≠ verified task; idle ≠ completed conversation; unknown status words fail closed with no rendered guess).
- Task 18/19/20 doors untouched: no Playwright e2e work (MIN-4 stays Task 19's journey lane), no bootstrap/retain/restore, no new api modules.
- Per-unit gates run in `apps/web`: targeted `pnpm test:run -- tests/...`; RED first per the TDD cycle, then implement, then GREEN.

## Review Focus

Input classes this surface implies that no task names directly — each pinned by a test in the owning unit:

1. HOSTILE durable text: `<img onerror=alert(1) on src=x>`-shaped literals from diagnostics/blocker reasons render as literal text, ZERO generated elements (→ 17B2 store carries it, 17B3 renders inert).
2. AUTHORITY leakage onto the browser: checkpoint/owner/fence, grant-ledger internals, raw event envelopes absent from every card type (extends 17A P4 to the DOM).
3. RELOAD equality: snapshot-only fold equals live fold for task summary, pending decision, source/report state, session card (→ 17B2 `PlanningV2Reload.test.ts`).
4. BOUND controls: hard-capped dimension disables all three continuation actions with reason words; retry re-submission carries the SAME request identity (→ 17B2/17B3).
5. DISPLAY ≠ AUTHORITY: partial retained after successful successor delivery; failed report never gains a download affordance (→ 17B3).
6. LEGACY regression: whole web suite byte-green at every unit head; typecheck + build green (→ all units, 17B4 whole-lane).

---

### Task 17B1: Wire mirror — schema-2 contracts + v6 decision door

**Owns:** `apps/web/src/types/index.ts` (additive types ONLY — legacy types byte-untouched), `apps/web/src/services/api.ts` (`taskDecisionV2Api` + `submitTaskDecisionV2` wrapper; legacy `taskDecisionApi` byte-untouched).

**Tests:** no new test file here; gate = `pnpm typecheck` GREEN + whole web `pnpm test:run` stays GREEN (additive mirror must not move runtime behavior).

- [ ] **1. Implement:** mirror EXACTLY the spec D1 contracts (snake_case wire fields, `schema_version: 2`/`1` literals, UUIDs as `string`); `taskDecisionV2Api.submit(taskId, command)` posts `/api/tasks/${taskId}/decisions` with the `TaskDecisionCommandV2Body` shape (path param encoded), response typed `TaskDecisionResultV2`; `submitTaskDecisionV2(taskId, command): Promise<TaskDecisionResultV2>` preserves caller identity (same `client_request_id`/`request_id` on retry — it never mints ids).
- [ ] **2. Verify:** `pnpm typecheck` GREEN; `pnpm test:run` whole suite GREEN (BASE floor).
- [ ] **3. Commit:** `feat: mirror durable planning v2 wire contracts in web types` (own message, not the parent subject).

### Task 17B2: Store fold + task-grouped history

**Owns:** `apps/web/src/stores/taskProgress.ts`, `apps/web/src/stores/chat.ts`; tests `tests/TaskProgressStore.test.ts` (extend), `tests/PlanningV2Reload.test.ts` (new).

- [ ] **1. RED tests:** new schema-2 legs in `TaskProgressStore.test.ts` — a schema-2 event payload folds into `TaskCardStateV2.progress` field-for-field (attempt data for "attempt 2 of 3" P1); snapshot authoritative over fold incl. `partial` disposition after a SUCCESSFUL successor-delivery event (P5 store leg); retried submission of the same logical decision posts the SAME request ids and FIFO order (D2); hostile diagnostic literal carried into the card as text. `PlanningV2Reload.test.ts` — snapshot-only (zero events replayed) reconstructs task summary + pending decision + source/report state + session card equal to the live fold (P7); `idle` session folds to status word `idle`, not completion (P8 store leg).
- [ ] **2. Verify RED:** targeted run RED on exactly the new legs; existing legs stay GREEN.
- [ ] **3. Implement:** schema_version branch in `handleTaskEvent`/snapshot handlers folding schema-2 payloads to `TaskCardStateV2` (never overwriting the legacy lane); snapshot authority; `chat.ts` timeline grouping by `task_id` with constituent run audit cards preserved in the group.
- [ ] **4. Verify GREEN:** repeat targeted run; `pnpm typecheck`; whole `pnpm test:run` GREEN.
- [ ] **5. Commit:** `feat: fold durable task events and snapshots into chat cards`.

### Task 17B3: Presentation — session card, bound decisions, inert diagnostics

**Owns:** `apps/web/src/components/chat/SessionStatus.vue` (new), `PythonOperation.vue`, `TaskDecision.vue`, `TaskPlan.vue`, `TaskTimelineEntry.vue`, `RunCard.vue`; tests `tests/SessionStatus.test.ts` (new), `tests/PythonOperation.test.ts`, `tests/TaskDecision.test.ts` (extended).

- [ ] **1. RED tests:** `SessionStatus.test.ts` — one status word rendered from `SessionSummaryV1.status`; `idle` renders NO completion affordance; `waiting` renders blocker summary in already-public words; unknown word fails closed; hostile reason literal inert (no generated `<img>`/`onerror` element). `PythonOperation.test.ts` — `verified: false` report carries NO download affordance for its source/report links, shows `error_code` words (P2); failed-source pin likewise. `TaskDecision.test.ts` — "attempt 2 of 3" label from card fields (P1); BOTH grant types displayed with dimensions (P3); capped dimension disables `continue_execution`/`authorize_repair_cycle`/`continue_and_repair` with reason words (P4); display never flips `partial`→verified (P5 presentation leg).
- [ ] **2. Verify RED:** targeted `pnpm test:run -- tests/SessionStatus.test.ts tests/PythonOperation.test.ts tests/TaskDecision.test.ts` RED on exactly the new legs.
- [ ] **3. Implement:** `SessionStatus.vue` renders the session card (status word + lineage + blocker words); `TaskTimelineEntry.vue`/`RunCard.vue` consume the task-grouped history; `TaskDecision.vue` gains the grant/allowance/hard-cap rendering + disabled-action reasons from `TaskCardStateV2`; `PythonOperation.vue` gates downloads on `verified` and renders `error_code` words; `TaskPlan.vue` shows current-revision plan prose as text. ALL strings text-interpolated; no `v-html` on projection paths.
- [ ] **4. Verify GREEN:** repeat targeted run; `pnpm typecheck`; whole web `pnpm test:run` GREEN.
- [ ] **5. Commit:** `feat: present durable repairs and continuation controls` (parent-mandated subject, exactly).

### Task 17B4: Web-lane close — whole-lane gates + api floor re-measure

- [ ] **1. Verify:** `pnpm typecheck` GREEN; whole `pnpm test:run` GREEN; `pnpm build` GREEN. Credential-free api lane re-measured UNCHANGED ≥ **2,799 / 2 / 0** from `apps/api` (`env -u TEST_POSTGRES_URL PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' uv run python scripts/run_selected_tests.py --full-lane`); api lane file set byte-untouched vs BASE. Credential grep zero at head; alembic head `planning046`.
- [ ] **2. Record:** unit commits + review verdicts into the SDD ledger; then the docs close in ONE commit (sub-plan status + strike-through, parent §Task 17B close note, master ledger row 17B CLOSED + new lane floor if raised, `validations.md` Task 17B evidence section, next-sequence → Task 18).

---

## Close-out (after all units accepted)

Whole-subplan merge grade by `opencode/hy4-flash-free` (READY / READY WITH MINORS required; Critical/Important → fix rounds with owners). Docs close = ONE commit; carried MINs (if any) get owner rows in the master ledger.
