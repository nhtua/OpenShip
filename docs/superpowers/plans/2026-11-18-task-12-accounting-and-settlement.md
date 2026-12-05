# Task 12 Accounting and Settlement — Blocker 2 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan unit-by-unit. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Close blocker 2 — safe task-wide accounting. Wire the reviewed allowance foundation into the production v6 dispatch path so every step/tool-call/model-turn/generation-attempt is charged before dispatch and settled once after, make active-time crash-recovery-safe (charge exactly once), and give elapsed time a monotonic, DB-clock-owned source so active-time admission can be qualified honestly.

**Architecture:** Reuse the landed foundation — `runs/tasks/allowances.py` (`TaskBaseAllowance`, `AllowanceSnapshot`, `evaluate_allowance`, `reserve_task_work`), `v6_clock.py` (DB-clock helpers, owner-liveness, highwater, settle), alembic 043 (allowance ledger) + 044 (clock ownership). Add the missing production wiring at the task_graph step-selection gate and worker dispatch routes; do not redefine contracts.

**Tech Stack:** Existing Python, SQLAlchemy/Alembic, LangGraph task graph. PostgreSQL evidence only on the authorized disposable endpoint.

**Spec:** [parent design §12](../specs/2026-11-13-planning-v2-conversation-continuity-and-python-repair-design.md) + [Task 12 plan text](2026-11-13-planning-v2-conversation-continuity-and-python-repair.md#task-12-charge-run-and-task-allowances-before-dispatch).

**Parent:** Planning V2 Task 12. **Blocker ref:** progress-ledger blocker 2 (hard dependency of Task 14 repair loop / blocker 4).

**Status:** User approved execution on 2026-11-18 (subagent-driven; implementers on the session's own model `qwen3.8-flash-next-coder-iq1_m`, reviewers `opencode/beam-free`, exactly one subagent at a time). Baseline head `5000b45` (credential-free full-lane floor 2,671 passed / 2 skipped / 0 failed). **CLOSED 2026-11-18 at `c511b06`** — units 12A–12D accepted; final credential-free lane floor 2,685 passed / 2 skipped / 0 failed; PG contention evidence 17 passed / 2 pre-existing failures (attributed by BASE reproduction, owned by earlier v6-allowance fixtures); whole-subplan merge-grade review READY TO MERGE (carried open gates documented, not closure).

## Global Constraints

- v6 gate `planning_v2_enabled` stays default `False` (`config.py:33`); tests monkeypatch only. Production wiring lives BEHIND the gate.
- Alembic: 043/044/045 are the head chain; NO new revision (046-class stays absent — Task 15+ out of scope).
- No new `RETRYABLE_ERROR_CODES` (the set stays `{rate_limited, provider_unavailable}`).
- Reservation semantics: charge BEFORE dispatch; settle/release EXACTLY ONCE after completion/failure/refusal; replay of the same attempt reuses its reservation (stable `reservation_key` = attempt identity + phase), never double-charges.
- Exhaustion distinguishes honest blockers: episode-limit, task-allowance, hard-cap — never a fabricated success, never `uncertain`.
- Active-time: elapsed never decreases; clock rollback cannot yield negative or lost time (owned DB clock from 044 + highwater clamp); a crash between open and close charges conservatively ONCE at recovery via owner-liveness (`_active_owner_is_live`); no row lock spans provider/sandbox I/O (short owned transactions only).
- Continuation grants (`TaskDecisionCommand` grants, successor admission) are OUT of scope — blocker 6/parent Tasks 15–16.
- Credential hygiene: PG tests ONLY via process env `TEST_POSTGRES_URL`, UUID-owned schemas on the disposable endpoint; credentials never in tracked files (`git grep <token> <head>` == 0 at every unit head). `tests/integration/test_tool_admission_postgres.py` must never run — every pytest invocation carries `--ignore=tests/integration/test_tool_admission_postgres.py`.
- Lane floors: credential-free canonical lane (`env -u TEST_POSTGRES_URL PYTEST_ADDOPTS='--ignore=…' uv run python scripts/run_selected_tests.py --full-lane` from apps/api) must never regress below 2,671/2/0 plus each unit's new tests; re-measured by the coordinator at every unit head.
- Commits: explicit paths only (never -A/-a/amend); message from a fresh /tmp file scanned CLEAN with `rayloc scan`; no push/merge.
- Each unit: RED → minimal change → GREEN → local commit → independent review; record exact commands/results and unresolved gates.

## Foundation state at head `5000b45` (verified 2026-11-18)

| Piece | In place | Missing |
| --- | --- | --- |
| Allowance ledger | `allowances.py` records + `reserve_task_work` + `evaluate_allowance` (outcomes: allowed/episode/task/hard); alembic 043 | No production callers — `allowances.py` is imported only by `v6_clock.py`; step-selection gate `task_graph.py:206` refuses without an admitted allowance but nothing charges it |
| Active-time helpers | `v6_clock.py`: `_database_now`, highwater, `_settle_interval`, `open_active_interval`, `close_active_interval`; 044 ownership | Zero production imports; `active_deadline` (`allowances.py:359`) unreferenced in routes |
| Existing tests | `tests/test_task_allowances_v6.py` (193 lines), `tests/test_task_active_time_v6.py` (259 lines), `tests/integration/test_task_allowances_postgres.py` (drives open/close on PG) | Production charge/settle wiring; crash-charge-once under recovery; monotonic admission behind gate |
| Run-level budget | `runs/budget.py reserve_generation` wired via `providers/runner.py:372` (run/loop level) | Task-level (this sub-plan's level) not wired into dispatch |

## Units

| Unit | Scope | Depends on | Status |
| --- | --- | --- | --- |
| 12A | production reservation charge + settlement on the v6 dispatch path | — | Closed 2026-11-18 at `cdd5f24` (impl `9f9d720` + fix round 1) |
| 12B | crash-charge-once recovery for active intervals (ownership + liveness) | — | Closed 2026-11-18 at `2f61eea` (impl `005a606` + fix round 1) |
| 12C | monotonic DB-clock active-time admission wired behind the gate | 12A, 12B | Closed 2026-11-18 at `1ecc804` (review Acceptable, 3 Minors deferred) |
| 12D | integrated qualification (credential-free floors + PG contention evidence) + subplan review | 12A–12C | Closed 2026-11-18 at `c511b06` (whole-subplan review READY TO MERGE) |

Do not mark parent Task 12 or blocker 2 complete because a single unit passes.

### Unit 12A — production reservation charge and settlement

**Files:** modify `runs/task_graph.py` (step-selection admission, `:206` region — the gate that currently refuses without an admitted allowance), `runs/worker.py` (attempt dispatch route) and `runs/tasks/allowances.py` (thin production helpers only if needed); extend `apps/api/tests/test_task_allowances_v6.py`.

- [ ] **1. RED tests:** `test_v6_step_charge_before_dispatch` — dispatching an admitted v6 step calls `reserve_task_work` (charge `steps`+`tool_calls`+`model_turns` as applicable, `reservation_key` = attempt identity + phase) BEFORE provider/sandbox I/O; `test_v6_replay_reuses_reservation_no_double_charge` — replay of the same attempt sees the same reservation, usage not double-incremented; `test_v6_exhausted_allowance_refuses_honestly` — allowance spent → task-level blocker refusal (distinct safe_message, `evaluate_allowance` "task" outcome), never success, never `uncertain`; `test_v6_failure_settlement_releases_once` — settlement/release happens exactly once on the failure path (cross-check against evidence-chain publish release at `python_publication.py`).
- [ ] **2. Verify RED:** `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_task_allowances_v6.py`.
- [ ] **3. Implement:** charge in a short owned transaction (same discipline as `reserve_task_work` claim checks), settle on completion AND on published failure (reuse existing release sites; do not double-release via the gateway failure path); wire the task_graph step-selection gate to consume the admitted reservation, not re-derive it.
- [ ] **4. Verify GREEN:** focused module + `tests/test_task8_end_to_end.py` and gateway suites stay green; commit `feat: charge task allowances on v6 dispatch path`.

### Unit 12B — crash-charge-once recovery

**Files:** modify `runs/tasks/v6_clock.py` (this unit owns it now), extend `apps/api/tests/test_task_active_time_v6.py`.

- [ ] **1. RED tests:** `test_active_interval_crash_recovers_charged_once` — owner dies mid-interval (dead owner per `_active_owner_is_live`), a later recovery close settles conservatively ONCE (no second charge); `test_clock_rollback_cannot_lose_or_negate_time` — DB clock earlier than a stored highwater → elapsed clamps to highwater (never negative, never resets); `test_close_idempotent_after_settlement` — settling then closing charges nothing new.
- [ ] **2. Verify RED:** `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_task_active_time_v6.py`.
- [ ] **3. Implement:** use 044's owned-clock rows as the single time source; highwater on every settle; dead-owner recovery path settles via `_settle_interval(..., conservative=True)`; keep transactions short and owned.
- [ ] **4. Verify GREEN:** focused module + PG-marked siblings stay deselected credential-free; commit `fix: settle active intervals once under recovery`.

### Unit 12C — monotonic active-time admission wired

**Files:** modify `runs/task_graph.py` / `runs/worker.py` (attempt open/close around dispatch), `v6_clock.py` (deadline evaluation via `_database_now` ownership); extend `tests/test_task_active_time_v6.py`.

- [ ] **1. RED tests:** `test_v6_attempt_wrapped_in_owned_active_interval` — open before dispatch, close after, each in short owned transactions, none spanning provider I/O; `test_v6_active_deadline_blocks_honestly` — elapsed ≥ `active_deadline(...)` → task blocker refusal (bounded, distinct message), no new retryable codes; `test_v6_replay_after_crash_within_allowance` — crash-charged interval + replay stays within limits and dispatches once.
- [ ] **2. Verify RED** as above.
- [ ] **3. Implement:** wire open/close around v6 attempt dispatch; deadline from the owned DB clock + highwater (monotonic by construction); refusal maps to `evaluate_allowance` "task"/"hard" outcomes honestly.
- [ ] **4. Verify GREEN:** focused + allowances module green; commit `feat: gate v6 dispatch on monotonic active-time`.

### Unit 12D — integrated qualification + acceptance review

- [ ] **1. Credential-free floors:** coordinator re-measures the canonical lane at head (≥ 2,671/2/0 + all new tests).
- [ ] **2. PG contention evidence:** `tests/integration/test_task_allowances_postgres.py` (+ new PG-marked siblings) green on the authorized `TEST_POSTGRES_URL` disposable endpoint (UUID-owned schemas); contention/lease-expiry during a settle transaction refuses without corrupting usage counters.
- [ ] **3. Acceptance test (mirrors E4 pattern):** one credential-free journey — v6 task step → charged reservation → known failure (KeyError journey fixture from `test_evidence_chain_checkpoint_c.py`) → settlement released once → allowance remains for one bounded repair retry (the Task 14 precondition), all behind the monkeypatched gate.
- [ ] **4. Whole-subplan review** at final head (Beam Free, merge-grade) + scoped fix wave only if findings.

## Carried items

| Item | Owner | Status |
| --- | --- | --- |
| Continuation grants + successor admission (TaskDecisionCommand) | Blocker 6 / Tasks 15–16 | Open — explicitly out of this sub-plan |
| Live acceptance (Task 20) | parent | Out of scope |
| Task 14 repair loop consumes closed accounting | Blocker 4 | Unblocked at 12D close (2026-11-18) — owned by blocker 4 work |
| SQLite Core-savepoint outer-rollback caveat | parent Task 12 history | Re-verify at 12A (savepoint fixes already landed; journey will re-prove) |

## Review Focus

- Charge-before-dispatch and settle-exactly-once at every route pair (12A/12C vs evidence-chain release sites — no double-release, no leak).
- Replay never double-charges; reservations stable per attempt identity (12A).
- Clock rollback cannot mint negative/lost time; dead-owner recovery charges once (12B).
- Blockers honest and distinct (episode/task/hard); no new retryable codes; no fabricated uncertainty (12A/12C).
- Transactions short and owned; no row lock spans provider I/O (all units).
- Credential hygiene re-checked at every unit head.

## Execution handoff

Approved on 2026-11-18 by the user; units run sequentially 12A → 12B → 12C → 12D via subagent-driven development.
