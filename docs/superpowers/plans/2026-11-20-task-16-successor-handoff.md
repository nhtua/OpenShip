# Task 16 — Successor Handoff — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan unit-by-unit. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Land parent Task 16: admit the Task-15-recorded successor exactly once behind a grant-aware dispatch door, reconcile the session cursor from the terminal origin to the successor without reopening it, and disposition resolved Stop/expiry through a deterministic wait-to-END path.

**Architecture:** `admit_task_successor` + `reconcile_session_resume` in new `runs/tasks/continuation.py` delegate cycle authority to the ONE cycle authority (`v6_state.validate_attempt_cycle`, NOT edited beyond its landed 15C body); `runs/tasks/state.py` cycle legs become grant-aware (D2b Option A — authorized prose-pin relocation, refusal CODES enforced); session runtime/reconcile + messaging/delivery ride the existing checkpoint/wait vocabulary; zero new durable tables.

**Tech Stack:** Python 3.13 / SQLAlchemy, pytest credential-free lane + postgres-marked PG module, FastAPI untouched here.

**Spec:** [task-16 design spec](../specs/2026-11-20-task-16-successor-handoff-design.md) (D2a + D2b Option A user-approved 2026-11-20; P1–P7). Executors read both documents; the spec is the binding authority on any conflict.

**Parent:** [Task 16 §491](2026-11-13-planning-v2-conversation-continuity-and-python-repair.md:491). Closed sibling: [Task 15 sub-plan](2026-11-20-task-15-task-owned-continuation-decisions.md) (CLOSED, head `5b2e97b`; its carried pointers M4–M7 are this plan's material).

**Status:** **CLOSED 2026-11-20** — units 16A `975dba3`+fix `2927ed7`, 16B `0a35668`+fix `c750614`, 16C `b91d5e3`+fix `e25272f`, 16D `70bb618` (parent-mandated `feat: hand off task continuation to one successor run`), plus the user-consented gateway-deadline hygiene `4b603a6`. Whole-subplan merge grade **READY WITH MINORS** (0 Critical/Important outstanding; MIN-1…MIN-5 recorded as 17A/18 pointers). Credential-free lane floor **2,784 / 2 / 0**; Alembic head `planning046` (D2a honored — zero new revisions through Task 16). BASE was code head `d9c9655` (credential-free lane floor 2,760/2/0).

## Global Constraints

- BASE verified clean before each unit; credential-free lane must never regress below **2,760 / 2 / 0**; new credential-free tests only move it up; every pytest carries `--ignore=tests/integration/test_tool_admission_postgres.py`.
- Alembic: **NO new revision in this sub-plan (D2a)** — head stays `planning046` (46 revisions). 046/`models.py` durable surface untouched.
- `config.py:33 planning_v2_enabled = False` and `:34` field contract UNTOUCHED (monkeypatch at test level only). No new `RETRYABLE_ERROR_CODES`, no new stop kinds.
- `v6_state.validate_attempt_cycle` is NOT edited at all (its 15C body is final). `runs/tasks/state.py` is extended ONLY at its cycle-leg refusals (D2b); the two blocker-5 refusal CODES (`cycle_grant_unavailable` unmatched, `cycle_grant_invalid` cycle-1 fabrication) stay enforced everywhere.
- The ONE authorized assertion move: the journeys J11 prose-match on "grant authority is not implemented" relocates to the truthful door prose in 16B's commit, recorded honestly (precedent: 15C's relocated BASE pin). EVERYWHERE else: never weaken existing assertions — strengthen instead. The 15C direct-`validate_attempt_cycle` prose pin and `test_task_current_lifecycle.py` forged-grant pin stay green BY CONSTRUCTION (they pin the ledger door / cycle-1 leg — untouched shapes).
- v5 surface, legacy schema-1 decision route, `runs/tasks/decisions.py`, `v6_decisions.py` consumption semantics: byte-untouched (16 consumes, never edits). Task 17A/17B/18/19/20 doors stay untouched: no public schema-2 payloads, no service activation, no Task 19 module.
- PG evidence ONLY via process-env `TEST_POSTGRES_URL` (container `openship-sdd-pg` :55432, plain `docker start`; password via `docker exec … printenv POSTGRES_PASSWORD` at runtime, never echoed/committed). NEVER touch 127.0.0.1:1212.
- Dispatch policy: exactly ONE subagent in flight; implementers `strata/qwen3.8-flash-next-coder-iq1_m`; reviewers (unit + fix re-reviews + merge-grade) `opencode/hy4-flash-free`.
- Commit discipline: one commit per unit, exact subject, fresh `/tmp/opencode` message file, explicit paths on add/commit (never `-A`/`-a`/amend), rayloc staged scan must pass (accept reviewed false positives into `.rayloc.yaml`, never weaken content); tree clean after each unit. No push, no merge without user consent.

## Review Focus

Input classes this surface implies that no task names directly — each pinned by a test in the owning unit:

1. Admission after a crash that landed BETWEEN the decision commit and the origin finalization, and between the checkpoint write and the cursor swap — both crash orders converge to the SAME single successor (→ 16A).
2. A grant used TWICE — a second task, or a second cycle, or an already-`consumed` grant naming an attempt — never gets a second cycle (→ 16B).
3. A resume attempted by a STALE or FORGED owner (session acquired after the lane moved, run/fence from another claim) — the origin cursor never moves (→ 16C).
4. New input injected while the OLD task's decision is still OPEN — the new invocation is refused outright (not auto-resolved) (→ 16D).
5. A successor whose `execution_configuration` was recorded from a SUPERSEDED lane policy, or a policy change between grant and claim — admission refuses or demands new approval, dispatches nothing (→ 16A).

---

### Task 16A: Successor admission — consume the recorded successor once, pin configuration

**Files:**
- Create: `apps/api/src/openship/runs/tasks/continuation.py` (module header + `admit_task_successor`; reconciler arrives in 16C)
- Test: `apps/api/tests/test_task_continuation_handoff.py` (credential-free; grows through 16B–16D)

**Interfaces (produces for 16B–16D):**
- `admit_task_successor(db: Session, *, decision_id: UUID, task_id: UUID, principal_id: UUID) -> Run` (parent-verbatim). Returns the UNIQUE recorded successor: `task_decisions[decision_id].resuming_run_id` names a `Run` that is queued, bound to the SAME task via `TaskRunBinding`, same session/epoch as the decision, distinct from the terminal origin. Admission is non-mutating EXCEPT the one idempotent configuration pin: write the CURRENT lane configuration into the successor's NULL `Run.execution_configuration`; prior runs' snapshots never touched. Refusals reuse `TaskStateError`-family codes: `successor_missing` (NULL `resuming_run_id`), `scope_mismatch` (foreign decision/task/principal), `successor_started` (not queued), `successor_unbound` (binding mismatch), `successor_outbox_lost` (its command outbox intent absent/consumed-away), `policy_change_before_claim` (successor's recorded config ≠ current lane config AND already pinned → refusal; current config pins once, idempotently).
- Crash-replay idempotence by construction: re-admission revalidates and returns the SAME Run (grants/outbox counts unmoved).

- [ ] **1. RED** — credential-free in `test_task_continuation_handoff.py`: `test_duplicate_commands_and_crash_create_one_successor` (seed a 15D-style grant-bearing decision with queued successor + outbox intent; crash order A: commit-then-die-before-origin-finalize → re-admit; crash order B: die-after-checkpoint-before-cursor-swap → re-admit; assert exactly ONE successor Run/grant/outbox intent after both re-admissions, `admit` returns the same Run id each time); `test_policy_change_before_claim_dispatches_nothing` (pin successor config; change lane config fixture; second admission → `policy_change_before_claim` refusal, zero dispatch, successor still queued). Plus the refusal table pinned in-module (missing/foreign/started/unbound/outbox-lost each refuse with its code).
- [ ] **2. Verify RED** credential-free (module above; expect collection ImportError for `runs.tasks.continuation`).
- [ ] **3. Implement** `admit_task_successor` per the interfaces block (reads via maintained lookups: `TaskDecisionRecord` schema-2 row, `TaskRunBinding`, `Run.status == 'queued'`, outbox lookup; configuration pin via `json` write of the current `model_configuration`/`execution_configuration` payloads already carried by the decision's lane fixtures).
- [ ] **4. Verify GREEN** credential-free (module above) + guard: `tests/test_task_decisions_v6.py` 17/0 stays green.
- [ ] **5. Commit** — subject exactly `feat: admit the recorded task successor exactly once`.

### Task 16B: Grant-aware dispatch door — cycle legs only, consume once, prose relocation

**Files:**
- Modify: `apps/api/src/openship/runs/tasks/state.py` (cycle legs ONLY: replace the blanket `cycle.ordinal > 1` refusal + fabricated-grant leg per D2b; everything else in the file byte-identical)
- Modify: `apps/api/tests/test_task_continuation_handoff.py`
- Modify: `apps/api/tests/test_planning_v2_integration_journeys.py` (the ONE authorized prose-match move, in-module rationale comment)

**Interfaces (consumes/produces):**
- Consumes: 15C `validate_attempt_cycle` (UNCHANGED), 15A grant ledger, `TaskGrantRecord` state `open→consumed`.
- Produces: door admission for `cycle.ordinal >= 2` iff `cycle.grant_id` names an UNCONSUMED `repair_cycle` grant with matching `cycle_ordinal` for the COMMAND's task AND `validate_attempt_cycle` agrees; the FIRST admitted attempt of that cycle marks the grant `consumed` (via a small `authorize` helper in `continuation.py` reusing 15C's `consume_repair_cycle_grant` authority — single cycle authority preserved); later attempts of the SAME cycle stay admitted via the existing active-cycle authority row (`cycle.grant_id` equality already checked upstream). Truthful door prose for unmatched/forged refusals (names `grant`-family reason; codes unchanged).

- [ ] **1. RED** — credential-free: `test_grant_admits_cycle_two_once_and_consumes` (mint repair grant for cycle 2 via the 15C ledger door; door admits the cycle-2 first attempt, grant flips `consumed` once; a SECOND task's cycle-2 with the same grant_id → refusal; an already-consumed grant naming another attempt → refusal — Review Focus 2); cycle-1 fabrication stays `cycle_grant_invalid` at the door (pin); unmatched cycle ≥ 2 → `cycle_grant_unavailable` with the new truthful prose (pin).
- [ ] **2. Verify RED** credential-free (module above).
- [ ] **3. Implement** the door widening per interfaces block; update the ONE journeys J11 prose-match to the new truthful door prose in the same commit (the journeys' REFUSAL CODE assertion stays; comment cites D2b Option A + precedent).
- [ ] **4. Verify GREEN** credential-free (module above) + guards green BY CONSTRUCTION: `tests/test_task_current_lifecycle.py` forged-grant cycle-1 pin green, `tests/test_task_decisions_v6.py` ledger-door prose pin byte-green (16 never re-edits `validate_attempt_cycle`), journeys module green with the moved match.
- [ ] **5. Commit** — subject exactly `feat: admit grant-bearing repair cycles at the dispatch door`.

### Task 16C: Session-resume reconciliation — live owner, cursor swap, durable expired write

**Files:**
- Modify: `apps/api/src/openship/runs/tasks/continuation.py` (add `reconcile_session_resume`)
- Modify: `apps/api/tests/test_task_continuation_handoff.py`

**Interfaces (consumes/produces):**
- `reconcile_session_resume(db: Session, *, owner: SessionOwner, decision_id: UUID) -> ExecutionCursor` (parent-verbatim; `SessionOwner` from `runs/sessions/ownership.py`, `ExecutionCursor` from `runs/sessions/state.py`). Validates: decision names a terminal origin whose `resuming_run_id` successor passes 16A's admission; `owner` EQUALS a freshly-acquired live `SessionOwner(session, epoch, run, fence)` (stale/forged → refusal); swap the origin cursor for the successor's cursor ONLY — origin stays terminal, `source`/attempt/usage counters monotonic and untouched (Review Focus 3). Persists the wait cursor/checkpoint BEFORE finalizing the origin via `SessionCheckpointReceipt` + `durable_task_wait` vocabulary (P4 slice). P6: on observing an OPEN schema-2 request past `expires_at` under authority, write durable `state='expired'` (legacy CHECK admits it; the lazy apply-side 410 rule untouched); projection now truthful.

- [ ] **1. RED** — credential-free: `test_terminal_origin_continues_on_same_thread` (parent-verbatim RED: same session/epoch/task/thread, successor run distinct + fence governs, origin still terminal, monotonic source/attempt/usage; cursor swap succeeds only under a live acquired owner); stale/forged-owner refusal leg pinned; expired-request leg: reconcile writes `state='expired'` on the past-expiry OPEN row + `_request_view` projects `expired` (closes M7 at this surface).
- [ ] **2. Verify RED** credential-free (module above).
- [ ] **3. Implement** per interfaces block (delegate membership to 16A's `admit_task_successor`; owner check via `acquire_session_owner`-equivalent live read; checkpoint receipt via the maintained sessions machinery).
- [ ] **4. Verify GREEN** credential-free (module above) + guards: 15A/15B/15C/15D modules + journeys green.
- [ ] **5. Commit** — subject exactly `feat: reconcile session resume onto the successor cursor`.

### Task 16D: Resolved Stop/expiry wait-to-END + eligibility + PG qualification — close

**Files:**
- Modify: `apps/api/src/openship/runs/tasks/continuation.py` (wait-to-END disposition helper), `apps/api/src/openship/messaging/delivery.py` (resolved Stop/expiry reconciliation hook into the wait-to-END path), `apps/api/src/openship/runs/sessions/runtime.py` (eligibility quiescence per parent §501-502)
- Modify: `apps/api/tests/test_task_continuation_handoff.py`
- Create: `apps/api/tests/integration/test_task_continuation_postgres.py` (postgres-marked, 15A's `bounded_postgres_url` pattern)

**Interfaces (consumes/produces):** 16A–16C surfaces. Parent §502 GREEN checklist + the added journey `test_stop_or_expiry_then_new_task_does_not_resume_old_work`: resolved stop/expiry → deterministic wait-to-END under the next eligible live session owner BEFORE new input injects; settles the old cursor only; grants no old-task authority; zero inference/tool work; origin never reopened; a STILL-OPEN decision BLOCKS new-input invocation (refusal — Review Focus 4). Preserve `abort|repeat_step|continue_next` eligibility: repeat requires quiescence, skip never becomes verified success; long waits release capacity and never charge active time (Task 12 rule).

- [ ] **1. RED** — credential-free: `test_stop_or_expiry_then_new_task_does_not_resume_old_work` (resolved Stop → wait-to-END reconciles old cursor, new input proceeds with the NEW task only; then variant: OPEN decision → new-input invocation refused); eligibility pins (repeat without quiescence refuses; skip never verified-success); P7 pin — the successor of an `execution_continuation` grant dispatches REMAINING work on the SAME task (episode authorization) without ever allocating another task block; long-wait pin (wait releases capacity; `consumed`/active-time unmoved — Task 12 rule).
- [ ] **2. Verify RED** credential-free (module above).
- [ ] **3. Implement** the disposition + delivery hook + runtime eligibility slice per interfaces block.
- [ ] **4. PG leg** — postgres-marked integrated handoff on real PG (fresh chain to head `planning046`; populated grant-bearing decision + successor + crash re-admission + cursor swap on PG rows; expect 3/0 on PG; credential-free: 3 skipped). Record counts either way.
- [ ] **5. Verify GREEN (full)** credential-free: `test_task_continuation_handoff.py` + guard set (`test_task_decisions_v6.py`, `test_task_continuation_decisions_models_v6.py`, `test_task_current_lifecycle.py`, `test_task_run_bindings.py`, `test_python_repair_loop_v6.py`, `test_task_allowances_v6.py`, `test_task_wait_delivery.py`, journeys); coordinator re-measures the canonical lane — expect 2,760 + Σ(new credential-free tests) / 2 / 0, floor recorded.
- [ ] **6. Commit** — subject exactly the parent-mandated `feat: hand off task continuation to one successor run`.

---

## Close-out (after all units accepted)

Per-unit reviews (Hy4 `opencode/hy4-flash-free`, Acceptable gate; fix rounds resume the unit implementer, re-review on Hy4) then a whole-subplan merge-grade review (Hy4). Docs close in ONE commit: sub-plan status block, parent §Task 16 strike-through + commit chain, master ledger scorecard + lane-floor + next sequence (**Task 17A** next), and the `docs/validations.md` evidence entry (grant-aware door with refusal CODES green + the D2b prose relocation recorded, admission-once + config pin, cursor swap + durable `expired` write closing M7 here, wait-to-END disposition + eligibility preservation, PG handoff counts, carried OPEN after Task 16: durable hard-cap carrier → Task 18, public schema-2 projections → 17A, cross-run journeys → 19, service lanes by authorization).
