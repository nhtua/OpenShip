# Task 14 Repair Loop — Blocker 4 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan unit-by-unit. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Close blocker 4 — the integrated diagnose-and-repair loop: a settled failure re-runs the SAME logical step under a fresh evidence-derived assessment, bounded by `planning_v2_total_attempts_per_cycle` and every allowance, stopping honestly on two matching fingerprints or an exhausted allowance, and only a VERIFIED step yields a durable completion.

**Architecture:** Reuse everything the three closed blockers proved: blocker 1's typed `PythonExecutionReportV1` + published evidence, blocker 2's charge-before-dispatch/settle-exactly-once accounting (`reserve_task_work`, `dispatch_reservation_key`, `run:{run_id}` ceiling, v6 active intervals), blocker 3's `verify_step_v6 → VerificationReportV2` + `completion_stop_v6` gate. Add the missing pieces: `runs/tasks/repair.py` (assessment key, fingerprint, disposition), the v6 graph's verify→repair-source→same-step edges with a durable v6 completion write, and the stop/exhaustion rules pinned by the spec's exact RED names. No continuation grants, no new migrations.

**Tech stack:** Existing Python 3.13, SQLAlchemy, LangGraph compiled graph nodes, pytest (+pytest-asyncio, httpx.MockTransport), uv.

**Spec:** [parent plan](2026-11-13-planning-v2-conversation-continuity-and-python-repair.md) §Task 14 (line 443) — interfaces, RED names and Checkpoint D wording are copied from there.

**Parent:** [Planning V2 — Task 14](2026-11-13-planning-v2-conversation-continuity-and-python-repair.md#task-14-execute-the-integrated-diagnose-and-repair-loop). Siblings: [blocker 2](2026-11-18-task-12-accounting-and-settlement.md) (CLOSED `c511b06`), [blocker 3](2026-11-18-task-13-verification-gating.md) (CLOSED `52a6739`).

**Status:** Proposed 2026-11-19; execution method (subagent-driven; implementers on the session's own model `qwen3.8-flash-next-coder-iq1_m`, reviewers `opencode/beam-free`, exactly one subagent at a time) carried from the sibling sub-plans and awaiting explicit user approval. Baseline head `309adff` (credential-free full-lane floor 2,707 passed / 2 skipped / 0 failed at blocker-3 close).

## Global Constraints

- Every pytest invocation carries `--ignore=tests/integration/test_tool_admission_postgres.py`; the credential-free canonical lane (`apps/api`: `env -u TEST_POSTGRES_URL PYTEST_ADDOPTS='--ignore=…' uv run python scripts/run_selected_tests.py --full-lane`) must never regress below the recorded floor (2,707/2/0).
- `planning_v2_enabled` default stays `False` (`config.py:33`); tests may only monkeypatch the gate. `planning_v2_total_attempts_per_cycle: int = 3` (`config.py:34`, `Field(ge=1, le=24)`) stays the pinned default; journeys may monkeypatch the value but never the field contract.
- NO new Alembic revision (head stays `045_task_input_authority`; planning046-class stays absent through Task 15's boundary). If the durable v6 completion write needs storage, it reuses existing rows.
- No new `RETRYABLE_ERROR_CODES` (`providers/errors.py:164` stays `{"rate_limited", "provider_unavailable"}`); honest blockers reuse existing stop kinds. A denied/cancelled/possibly-run dispatch is NEVER a settled failure: uncertain routes to existing quiescence-backed recovery, never to automatic repair (Task 15 owns that decision).
- Credential hygiene: `TEST_POSTGRES_URL` credentials only in process env; a grep for the committed fixture password must return 0 hits at head.
- Commit discipline: fresh `/tmp` message file, staged rayloc secret scan must pass, explicit paths on `git add`/`git commit --`, never `-A`/`-a`/amend; no push/merge without user consent.
- Verification/repair reads NEVER re-charge: every re-dispatch is a normal charge-before-dispatch through blocker-2 sites (`dispatch_reservation_key`, model_turn/tool_call/step charges + active interval); repair must not bypass or double that accounting.
- Out of this sub-plan: continuation grants / successor handoff (Tasks 15–16 / blocker 6), semantic judging method (blocker 5), live acceptance (Task 20).

## Units

| Unit | Scope | Depends on | Status |
| --- | --- | --- | --- |
| 14A | repair decision machinery: `SettledFailure`, `RepairAssessmentKey`, `failure_fingerprint`, `select_repair → RepairDisposition` over durable records | — | Open |
| 14B | same-step repair wiring on the v6 graph + verify→repair-source edges + durable v6 completion write + gateway settlement move | 14A | Open |
| 14C | attempt bound + stop rules + exhaustion honesty (no 4th attempt, two-match stop at 2, retained-error publication with no fresh diagnosis, no stale-evidence reuse, downstream-only invalidation) + Checkpoint D fixture loop | 14A, 14B | Open |
| 14D | integrated qualification (credential-free floors + acceptance journey) + whole-subplan review | 14A–14C | Open |

Do not mark parent Task 14 or blocker 4 complete because a single unit passes.

### Unit 14A — repair decision machinery

**Files:** create `runs/tasks/repair.py`; extend `runs/tasks/v6_contracts.py` (report/stop vocabulary only: `SettledFailure`, `RepairDisposition`); extend `apps/api/tests/test_python_repair_loop_v6.py` (new module).

**Interfaces (verbatim from spec §443–449):** `RepairAssessmentKey` binds stage to task/plan/attempt/source/input/report/check digests; `select_repair(task: TaskProgressV2, *, failure: SettledFailure, allowance: AllowanceAdmission) -> RepairDisposition`; `failure_fingerprint(report: PythonExecutionReportV1, findings: tuple[CriterionResult, ...]) -> str`.

- [ ] **1. RED tests (new, exact names):** `test_fingerprint_is_evidence_identity` — same report+findings digests → equal fingerprint across two settled attempts; different source/input digest → different fingerprint (stale evidence can neither match nor be reused); NaN-laden findings still hash deterministically. `test_fresh_assessment_requires_current_digests` — a `RepairAssessmentKey` whose report/check digests lag the latest settled attempt is NOT assessable (missing digest → assessment refused, not cached verdict). `test_allowance_blocker_refuses_repair_disposition` — `select_repair` with `AllowanceAdmission(False, "task"|"episode"|"hard", …)` returns a refusal disposition naming the limiting dimension honestly (reuses `evaluate_allowance` outcomes, `allowances.py:158`); `test_uncertain_failure_selects_no_repair` — a failure-shaped input that is NOT settled (no durable settled attempt, e.g. denied/cancelled) yields NO repair disposition (None), never auto-repair.
- [ ] **2. Verify RED:** `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_python_repair_loop_v6.py` (module absent → collection error counts as RED for the new module; tests written first).
- [ ] **3. Implement:** pure functions over durable records only (attempts, published report rows, criterion outcomes) — no DB mutation, no inference call; `SettledFailure` carries the settled attempt identity + published report digest; fingerprint = stable digest over report identity + sorted finding outcomes. Keep `TaskProgressV2`/`TaskStopV6` untouched.
- [ ] **4. Verify GREEN** focused; commit `feat: decide bounded repair from durable evidence`

### Unit 14B — same-step repair wiring + durable completion

**Files:** modify `runs/task_graph.py` (switch/verify routing, `:1872` action gate region, `_after_verify`), `runs/conversation_graph.py` (v6 stage inference only if needed), `runs/tasks/v6_state.py` / `state.py` (durable v6 completion write; the 13C orphan at `state.py:1630` where only v5 `_record_verification` sets `task.status="completed"`); extend `apps/api/tests/test_python_repair_loop_v6.py`.

**Interfaces:** Consumes 14A `select_repair`/`failure_fingerprint` + 13B/13C `verify_step_v6`/`completion_stop_v6` + blocker-2 charge/settle sites. Produces: on a settled failure with an admissible allowance, the graph re-selects the SAME logical step (no dependent step dispatch before that step verifies); `verify → repair-source → execute` edges; a durable `completed` write exists ONLY when `completion_stop_v6` returns may-complete (all required criteria passed + dep paths verified).

- [ ] **1. RED tests (spec names, exact):** `test_client_gateway_graph_repairs_same_step_then_verifies` — drives REAL client/gateway/publication via `httpx.MockTransport`: source v1 failure → fresh assessment (14A machinery) → same step v2 → verified outputs; asserts exactly two dispatches on the SAME step and ZERO dependent dispatch before verification; [13D] journey anatomy proves refusal+repair admissibility already — here it must COMPLETE after the corrected v2 (durable completion observed). Also pin: `test_failed_attempt_never_marks_step_ineligible` (an attempt-1 failure leaves the step selectable; `verification_pending`, not banned); `test_completed_write_only_when_verified` — `task.status == "completed"` appears ONLY with all-passed criteria (asserts the 13C-absent durable write now exists and refuses otherwise).
- [ ] **2. Verify RED** focused as above.
- [ ] **3. Implement:** extend the `_after_switch` action gate (`task_graph.py:1872` already admits `{"execute","repair"}`) to route settled-failure dispositions to same-step re-dispatch through the EXISTING charge-before-dispatch sites (reservation key attempt identity bumps to attempt 2 — `dispatch_reservation_key` reuse, `allowances.py:413`); write durable completion at the verify edge post-`completion_stop_v6`, reusing existing rows (no new Alembic); apply the 12D/13D carried gateway settlement move: settlement for the gateway-exception finally path inside the node scope now that repair re-entry exists.
- [ ] **4. Verify GREEN** focused + allowances/active-time/verification-v6 modules green (blocker-2/3 accounting must not regress); commit `feat: repair settled failures on the same graph step`

### Unit 14C — attempt bound, stop rules, exhaustion honesty, Checkpoint D

**Files:** extend `runs/task_graph.py` (`_task_limits`/`_task_from_context` attempt ceilings `:212` region, switch decisions), `runs/tasks/repair.py` (stop rule); extend `apps/api/tests/test_python_repair_loop_v6.py`.

**Interfaces:** Consumes 14A fingerprint equality + `config.py:34` `planning_v2_total_attempts_per_cycle` (default 3, monkeypatched per cycle allowed); Produces Checkpoint D fixture-loop evidence.

- [ ] **1. RED tests (spec names, exact):** `test_no_automatic_fourth_attempt` — total dispatch count is exactly 3 with the config pinned (`{steps:3, model_turns:3, tool_calls:3}` style tallies via the `_dispatch_consumed` discipline); the 4th selection is an allowance-blocked honest refusal, never a silent cap. `test_no_progress_stops_after_two_matching_failures` — two settled attempts with EQUAL `failure_fingerprint` → repair stops at dispatch count 2 with an honest "no progress" task stop (bounded, names both attempt ordinals); a third attempt with a DIFFERENT fingerprint still respects the cycle cap.
- [ ] **2. Verify RED** focused.
- [ ] **3. Implement:** fingerprint-equality stop rule in `repair.py` (count via durable attempt rows, not in-memory); exhaustion honesty on the repair path: when assessment/inference is exhausted, publish the RETAINED error with "no fresh model diagnosis ran" (blocker-1 publication path), ZERO extra generation, earlier evidence not reused (fingerprint + assessment key pin it), unrelated completed steps stay intact; a source rename alone is no correction; material goal/data/profile/approach changes create visible revised plans with approval (reuse v5 `classify_revision` boundary, `routing.py`), NOT an implementation repair; invalidate verification only for affected downstream steps.
- [ ] **4. Verify GREEN** focused + `test_task_repairs.py` (v5 policy) green untouched; commit `feat: bound v6 repair attempts with honest stopping`

**Checkpoint D:** integrated fixture loop (14D) proves actual maintained boundaries; wrong-mean and attempt-exhaustion checks pass; accounting reports the binding dimension truthfully; no product activation.

### Unit 14D — integrated qualification + acceptance review

- [ ] **1. Credential-free floors:** coordinator re-measures the canonical lane at final head (≥ 2,707/2/0 + all new tests from 14A–14C).
- [ ] **2. Acceptance journey (credential-free, mirrors E4/12D/13D anatomy):** one v6 journey on a real session: step dispatch charged-before-dispatch → published zero-exit evidence with WRONG mean → `verify_step_v6` FAILS the numeric criterion → completion refused (13C edge) → `select_repair` admits attempt 2 → corrected v2 published → verified → DURABLE completion observed → totals pinned ≤ 3 dispatches, accounting settled exactly once per attempt, `run:{run_id}` ceiling counts settled work (12A semantics), no continuation granted (`count == 1` per cycle discipline), exhausted alternative stops honestly at two matching fingerprints.
- [ ] **3. Whole-subplan review** at final head (Beam Free, merge-grade) + scoped fix wave only if findings.

## Carried items

| Item | Owner | Status |
| --- | --- | --- |
| Continuation grants + successor handoff (Tasks 15–16) | Blocker 6 | Open — explicitly out of this sub-plan; the loop works WITHIN one cycle |
| Integrated-PG Checkpoint-C journey | carried since blocker 1 | Open — not closure in this sub-plan |
| Checkpoint B (Task 7 replay evidence) | blocker 5 accumulation | Open — unchanged by this sub-plan |
| Semantic judging method | Blocker 5 | Open — `needs_input` floor from blocker 3 stands |
| Blocker-1/2/3 unit Minors (parked lists in each unit report) | revisit at integrated lanes (Task 19) | Deferred observations |

## Review Focus

- Repair re-dispatching without blocker-2 accounting (a repair dispatch that skips `reserve_task_work` charge-before-dispatch or settles twice) → expected: every attempt is one normal charge/settle pair; totals pinned. Its test: 14B `test_client_gateway_graph_repairs_same_step_then_verifies` tallies + 14C `test_no_automatic_fourth_attempt` counts.
- Uncertainty mistaken for settled failure (a denied/cancelled/possibly-run dispatch auto-repaired) → expected: no repair disposition, quiescence recovery routing only. Its test: 14A `test_uncertain_failure_selects_no_repair`.
- Stale evidence reused across source revisions (fingerprint/assessment key matching an old attempt after a v2 source) → expected: fresh digests required; no cached verdict. Its tests: 14A `test_fingerprint_is_evidence_identity`, `test_fresh_assessment_requires_current_digests`.
- Durable `completed` racing the verification gate (completion written while a criterion is failed/needs_input) → expected: only may-complete reaches the write. Its test: 14B `test_completed_write_only_when_verified`.
- Two-match stop miscounted (stops on distinct failures, or loops past the cap on identical ones) → expected: exactly 2 on match, ≤ 3 overall, honest bounded stop. Its test: 14C `test_no_progress_stops_after_two_matching_failures`.

## Execution handoff

Approved only by explicit user instruction; units run sequentially 14A → 14B → 14C → 14D via subagent-driven development (implementer = session's own model, reviewer = `opencode/beam-free`, exactly one subagent at a time) mirroring the blocker-1/2/3 loops.
