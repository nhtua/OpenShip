# Blocker 5 — Integrated Qualification & Checkpoints B/C — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan unit-by-unit. Steps use checkbox (`- [ ]`) syntax for tracking.

**STATUS 2026-11-19: CLOSED** — all five units accepted at merge grade (`READY WITH MINORS`, 0 Critical; the one Important was a wording fix inside this unit's own evidence record, scoped fix applied before commit). Chain: 5A `2e45d09`+fix `d3e6ea3` · 5B `f7410e4`+`c4daa2f` · 5C `8972c1d` · 5D `0c36e71` · 5E docs close. Credential-free lane at final head: **2,740 / 2 / 0** (floor chain 2,721 → +4 → +0 → +13 → +2 = 2,740, every new test accounted). Evidence record: `docs/validations.md` (blocker-5 section) + `docs/operations/opensandbox.md` (lane commands). Blocker 5 closes NO parent task beyond the Task 7/Task 11 evidence gates; Tasks 15–20 and every service lane stay open. Next work: parent **Task 15** (with the 046-migration decision owed first).

**Goal:** Close blocker 5 — a **buffered integration step**, not a master-plan task: take what blockers 1–4 proved (Tasks 1–14) and make it work as ONE maintained v6 agent path, qualifying the seams between tasks that no single task's tests exercised: Checkpoint B (committed-stage replay + uncertainty reconciliation, unproven on the worker path), Checkpoint C against real PostgreSQL, a cross-task integration journey over Tasks 1–14, and a reviewed semantic-judging method.

**What blocker 5 deliberately does NOT do:** it closes no master-plan task beyond the Task 7 and Task 11 **evidence gates**. Parent **Task 19 stays OPEN** — its own header says `Dependencies: 1–18`, and Tasks 15–18 (continuation decisions, successor handoff, public API/UI projections, bootstrap/retain/restore) are absent, so its browser-reload, cross-run-continuation and full-stack legs cannot be exercised honestly without stubbing the doors it exists to qualify. Task 19 runs later, after blocker 6. The same for Task 20 (live, needs authorization).

**Architecture:** Do not build a new agent. Route the already-maintained doors — v6 conversation graph, worker publication hooks (`runs/worker.py`), `execution/admission.py`, `execution/python_publication.py`, `runs/tasks/v6_state.py` — and prove they hold under replay, crash order, real PostgreSQL and restart. The only genuine production additions this plan makes are (a) the missing consumer of `reconcile_pending_dispatch` on the v6 worker path and (b) the reviewed semantic-criterion judge. Everything else is qualification evidence, and PG-fixture seed repair.

**Tech stack:** Python 3.13, SQLAlchemy, pytest (+pytest-asyncio, `httpx.MockTransport`), uv; PostgreSQL only through the existing `postgres`-marked integration lane (`TEST_POSTGRES_URL` in process env).

**Spec:** [parent plan](2026-11-13-planning-v2-conversation-continuity-and-python-repair.md) — §Task 7 (line 299, Checkpoint B at line 313), §Task 11 (line 411, Checkpoint C at line 425), and the gated service selectors (§577–621, used by 5B's real-PG lane). §Task 19 (line 549) is read as **context only** — its journeys and file list are its own later deliverable, not this buffer step's. Interfaces, RED names and checkpoint wording are copied from there.

**Parent:** [Planning V2](2026-11-13-planning-v2-conversation-continuity-and-python-repair.md). Closed siblings: [blocker 1 evidence chain](2026-11-17-evidence-chain-python-failure-journey.md) (`76c7c96`), [blocker 2 accounting](2026-11-18-task-12-accounting-and-settlement.md) (`c511b06`), [blocker 3 verification gating](2026-11-18-task-13-verification-gating.md) (`52a6739`), [blocker 4 repair loop](2026-11-19-task-14-repair-loop.md) (`60a56c0`).

**Status:** Proposed 2026-11-19 — **awaiting explicit user approval before execution.** Baseline head `7307283` (credential-free full-lane floor **2,721 passed / 2 skipped / 0 failed** at blocker-4 close `60a56c0`).

## Global Constraints

- Every pytest invocation carries `--ignore=tests/integration/test_tool_admission_postgres.py`; the credential-free canonical lane (`apps/api`: `env -u TEST_POSTGRES_URL PYTEST_ADDOPTS='--ignore=…' uv run python scripts/run_selected_tests.py --full-lane`) must never regress below **2,721 / 2 / 0**.
- PostgreSQL evidence ONLY via process-env `TEST_POSTGRES_URL` (the existing `openship-sdd-pg` container on `:55432`). Credentials NEVER in a tracked file: a grep for the committed fixture password must return **0 hits at head** after every commit in this sub-plan.
- NO new Alembic revision **in this sub-plan**: head stays `045_task_input_authority`; PG fixtures may create lane schemas/tables but never migrations. **Decision owed before blocker 6, not inside it:** parent Task 15's step text says "Create migration 045", but `045_task_input_authority` is already taken and the plan's migration table reserves `046_task_continuation_decisions` — so Task 15 needs a NEW revision, which reads against the blanket no-new-Alembic policy. Resolve with the user before Tasks 15–18 start; blocker 5 is unaffected.
- `config.py:33` `planning_v2_enabled` default stays `False` (monkeypatch only); `config.py:34` `planning_v2_total_attempts_per_cycle` **field contract** untouched (value may be monkeypatched).
- No new `RETRYABLE_ERROR_CODES` (`providers/errors.py:164` stays `{"rate_limited", "provider_unavailable"}`); no new stop kinds; honest blockers reuse existing vocabulary.
- Verification/repair/replay reads NEVER re-charge: every re-dispatch is one normal blocker-2 charge-before-dispatch/settle-exactly-once pair (`reserve_task_work`, `dispatch_reservation_key`).
- Test fixtures may synthesize external model/source transport, **never** operation records, ledger rows, or the result being asserted. A broken edge must fail with an observed missing behavior, not be hidden by hand-built success records.
- Commit discipline: fresh `/tmp/opencode` message file (rayloc staged secret scan must pass), explicit paths on `git add` and `git commit --`, never `-A`/`-a`/amend; **no push, no merge** without user consent.
- Service lanes needing authorization are NOT run in this sub-plan: JetStream (`OPENSHIP_TEST_PLANNING_V2_JETSTREAM=1` needs `TEST_NATS_URL` + `TEST_NATS_AUTH_FILE` mode 0600), full-stack (`OPENSHIP_FULL_STACK_PLANNING_V2=1`), live (`OPENSHIP_LIVE_PLANNING_V2=1`, Task 20). A skipped or unrun lane keeps its gate open.

## Units

| Unit | Scope | Depends on | Status |
| --- | --- | --- | --- |
| 5A | Checkpoint B: wire unsettled-dispatch uncertainty reconciliation into the v6 worker path + qualification evidence for replay, crash order and bounded v6 admission history | 1–4 | **CLOSED** — `2e45d09`+`d3e6ea3`, Acceptable with minors, lane 2,725/2/0 |
| 5B | Checkpoint C against real PostgreSQL: repair the two drifting allowance-PG fixture seeds, then qualify the failed-evidence journey on real PG | 5A | **CLOSED** — `f7410e4`+`c4daa2f`, Acceptable with minors, lane 2,725/2/0 (+3 PG deselected credential-free) |
| 5C | Cross-task integration qualification: one composed credential-free journey wiring Tasks 1–14 through the maintained doors (identity → admission → chat → replay → inputs → evidence → accounting → verification → repair), plus the two carried blocker-4 gates exercised honestly | 5A, 5B | **CLOSED** — `8972c1d`, Acceptable with minors, lane 2,738/2/0; ceiling gate CLOSED by observation, fingerprint gate carried OPEN |
| 5D | Reviewed semantic-judging method: `semantic` criteria judged over cited evidence, deterministic and credential-free; missing method still cannot pass | 5C | **CLOSED** — `0c36e71`, Acceptable with minors, lane 2,740/2/0; method approved by user before implementation |
| 5E | Integrated qualification close: evidence record in `docs/validations.md` + runbook + whole-subplan merge-grade review | 5A–5D | **CLOSED** — merge-grade READY WITH MINORS (0 Critical, I1 credential-wording fix applied in the record); docs close committed |

Do not mark parent Tasks 7/11/19 or blocker 5 complete because a single unit passes.

## Review Focus

The spec implies these inputs; no unit's own name names them, and each is where an integrator is most likely to be quietly wrong:

1. A checkpoint commit lands **after** the operation commit but **before** final publication, and the process then dies → replay must reuse the committed stage and publish exactly one response identity, never re-dispatch. Its test: 5A `test_checkpoint_lag_between_operation_and_publication_publishes_once`.
2. A run is **killed mid-dispatch** so the ledger has an unsettled attempt and no claim → the agent must treat it as uncertain (0 new automatic executions, charged attempt preserved) rather than auto-repairing or silently retrying. Its test: 5A `test_unsettled_dispatch_becomes_uncertain` (parent §307's name, absent today) + 5A's worker-path pin.
3. A PG fixture seed drifts from the real `043` schema or the real clock semantics → the migration/allowance test must fail loudly, not "pass" against a hand-built shape that proves nothing. Its test: 5B's two repaired seeds verified against BASE reproduction.
4. Two v6 tasks share one conversation → they share context, never each other's authority, allowances or completion. Its test: 5C `test_two_v6_tasks_share_context_not_authority`.
5. A `semantic` criterion is present with cited evidence but no reviewed judge method, or a judge that would guess → `needs_input`, never `passed`. Its test: 5D `test_semantic_criterion_needs_input_without_reviewed_method` and its sibling pinning the reviewed judge.

---

### Unit 5A — Checkpoint B: replay + uncertainty reconciliation on the maintained v6 path

**Files:**
- Modify: `apps/api/src/openship/runs/worker.py` (the `run.graph_version == 6` publication block at `:1662`–`:1692`, which already calls `reconcile_publication` at `:1684`; add the unsettled-dispatch reconciliation beside it)
- Modify: `apps/api/src/openship/runs/sessions/reconcile.py` (`:27` `reconcile_pending_dispatch` currently has NO production consumer — only its own test at `apps/api/tests/test_session_stage_replay.py:177/:183`)
- Extend: `apps/api/tests/test_session_stage_replay.py` (credential-free, 14 tests today)
- Create: `apps/api/tests/test_v6_checkpoint_b_qualification.py`

**Interfaces (verbatim from parent §305):** `StageKey` includes session/epoch/run, purpose, plan revision, step/attempt, input/evidence digest and model binding; `load_committed_stage(db: Session, key: StageKey) -> StageResult | None`; `commit_stage_result(db: Session, *, key: StageKey, result: StageResult) -> StageResult`. Consumes the existing `DispatchReconciliation` (`reconcile.py:16`) and `reconcile_pending_dispatch` (`reconcile.py:27`) — reuse, do not fork a second reconciliation type.

- [ ] **1. RED tests** in the two modules (exact names; new — none of the 14 existing tests covers them):
  - `test_unsettled_dispatch_becomes_uncertain` — parent §307's name, **absent from the tree today**; asserts `0` new automatic executions, the charged attempt stays accounted (settled exactly once, zero open reservations), and the disposition is explicit uncertainty — never auto-repair (Task 15 owns that decision).
  - `test_checkpoint_lag_between_operation_and_publication_publishes_once` — one sandbox dispatch and one public response identity across the crash order.
  - `test_v6_worker_reconciles_unsettled_dispatch_without_redispatch` — the NEW production behavior: drive the maintained worker/graph (no hand-built records) with a ledger carrying an unsettled attempt and no live claim; assert the worker's reconciliation result is uncertain and dispatch counter stays `0`.
  - `test_v6_admission_draws_bounded_history_only` — the Checkpoint B clause "no broad history injection remains in the v6 admission path": pin that the v6 path admits bounded user-visible history only (`runs/task_graph.py:352` already documents "User-visible history only; never the system prompt or current turn"), and assert system prompt / current turn / hidden reasoning never enter.
- [ ] **2. Verify RED:** `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_session_stage_replay.py tests/test_v6_checkpoint_b_qualification.py`. Expect the new tests to fail; the 14 existing stay green. Report the failure reason per test honestly.
- [ ] **3. Implement:** wire `reconcile_pending_dispatch` into the v6 worker block as the honest consumer of an unsettled ledger (fail-closed uncertainty, charged attempt preserved, no new automatic execution). Do NOT invent a new reconciliation shape, do NOT widen `planning_v2_enabled`, do NOT touch v5 semantics. Keep the `graph_version == 6` guard so v5 publication is byte-for-byte unchanged.
- [ ] **4. Verify GREEN:** focused both modules; then guard set `test_session_stage_replay.py` + `test_v6_checkpoint_b_qualification.py` + `test_python_repair_loop_v6.py` + `test_task_allowances_v6.py` + `test_task_verification_v6.py` green. Coordinator re-measures the full lane; floor ≥ 2,721 + new.
- [ ] **5. Commit:** subject exactly `feat: reconcile unsettled v6 dispatch through committed stage replay`.

**Checkpoint B evidence this unit must produce** (parent §313 wording): ordinary multi-run chat + wait/resume + replay checks pass; no broad history injection in the v6 admission path; existing v5 graph/worker tests remain green; feature gate still off. Record each clause with its test, and record any clause that cannot yet be shown as OPEN rather than closing it.

---

### Unit 5B — Checkpoint C on real PostgreSQL (seed repair first, journey second)

**Files:**
- Modify: `apps/api/tests/integration/test_task_allowances_postgres.py` (`:171` `test_planning044_upgrades_populated_postgres_043_schema(tmp_path)` hand-builds an `043` schema at `:189`–`:230`; `:1097` `test_new_fence_recovers_abandoned_interval_once(allowance_pg)`; the `allowance_pg` fixture at `:364` skips when `TEST_POSTGRES_URL` is unset)
- Create: `apps/api/tests/integration/test_python_failed_publication_postgres.py` (`postgres`-marked, mirrors credential-free E3/E4 anatomy)

**Why the order matters:** both named tests fail at BASE, so a green PG run is meaningless until the seeds are repaired. Reproduce first, never patch to match an expectation.

- [ ] **1. Reproduce at BASE** with the existing container, credentials env-only:
  `cd apps/api && TEST_POSTGRES_URL='…' uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/integration/test_task_allowances_postgres.py`
  Record the exact two failures and their tracebacks. If the container is gone, `docker start openship-sdd-pg` (never relaunch the model server on `:1212`).
- [ ] **2. Fix the seeds honestly:** make `:171` build the REAL populated `043` schema (derive tables/columns/CHECKs from the actual `043`/`044` migration surface, not hand-typed literals that drift), and make `:1097` exercise the real clock/takeover semantics (abandoned interval, fence bump, replacement owner, recover-once). No assertion may be weakened; a genuinely wrong expectation is corrected with a comment naming the evidence.
- [ ] **3. Commit the seed repair** (subject: `fix: seed allowance PG fixtures from real 043 schema`). Confirm both named tests now pass on PG AND the credential-free lane is untouched (they are `postgres`-marked).
- [ ] **4. RED the PG Checkpoint-C journey** — new module, `postgres`-marked, exact names reused from parent §419: `test_failed_report_survives_publication_replay_and_reload`, `test_failed_outputs_are_not_accepted_deliverables`, `test_failed_tool_message_contains_actionable_diagnostic`. Drive the MAINTAINED client/gateway/publication over real PG — no selector stubs, no hand-built ledger rows.
- [ ] **5. Verify GREEN on PG** then re-measure the credential-free lane (must still be ≥ floor; PG modules are deselected). Credential grep at head = 0.
- [ ] **6. Commit** (subject: `test: qualify failed Python evidence against real PostgreSQL`).

**Checkpoint C:** parent §425 — actual maintained client and gateway show retained failure/source and identical reload, sanitizer and unchanged sandbox output-safety tests pass. Credential-free Checkpoint C was already qualified (E3/E4); this unit closes the **integrated-PG leg** carried since blocker 1.

---

### Unit 5C — Cross-task integration qualification (the buffer step — NOT parent Task 19)

**This unit qualifies the INTEGRATION of Tasks 1–14. It does not close parent Task 19**, whose own header says `Dependencies: 1–18`: Tasks 15–18 (continuation decisions, successor handoff, public projections, bootstrap/restore) are absent, so Task 19's browser reload, cross-run continuation and full-stack legs cannot be exercised honestly today. Task 19 keeps its own file `apps/api/tests/test_planning_v2_journeys.py` as an open deliverable later; this unit deliberately uses a different module name so nothing is double-counted.

**Files:**
- Create: `apps/api/tests/test_planning_v2_integration_journeys.py` (credential-free; **not** Task 19's `test_planning_v2_journeys.py`)
- Create: `apps/api/tests/fixtures/planning_v2/` (deterministic stage/source fixtures — synthesize external model/source transport ONLY)
- Reuse: journey helpers in `apps/api/tests/test_python_repair_loop_v6.py` (14B/14C/14D) and `apps/api/tests/test_task_allowances_v6.py:296-308` (`_v6_dispatch_lane`)

**Interfaces:** existing application/worker/gateway doors only — no new doors. Produces the integration evidence 5E reports; consumes 5A's uncertainty reconciliation and 5B's PG-qualified publication.

- [ ] **1. RED journeys** (one distinct test each, credential-free; each names the tasks it links):
  - `test_one_thread_spans_two_runs_with_one_session_identity` — Tasks 1/2/5/6: two runs, one session/thread, distinct fences.
  - `test_discuss_clarify_in_fifo_order_then_confirm_exact_plan` — Tasks 3/5/6: FIFO follow-ups, `typed-yes` cannot consume a confirmation.
  - `test_admitted_prior_artifact_drives_a_task_step` — Tasks 8/10/12: exact staged bytes + durable pin feed the step; listing-name-only refuses.
  - `test_keyerror_then_v2_correction_then_independent_verification_then_end` — Tasks 9/10/11/13/14: retained failure → fresh assessment → corrected v2 → verified → END, with charge/settle pinned per attempt.
  - `test_restart_replays_committed_effects_without_generation` — Tasks 4/7: process death + reload reuses committed stage/ledger, `0` new automatic executions (ledger + session level; public snapshots belong to Task 17A, so do not assert them).
  - `test_two_v6_tasks_share_context_not_authority` — Tasks 2/5/12: shared context, disjoint allowances/completion.
  - `test_wrong_mean_never_marks_step_ineligible`, `test_exhausted_repairs_stop_honestly_within_one_cycle`, `test_context_overflow_persists_input_and_blocks_dispatch`, `test_manual_tool_outcome_imported_once_under_owner`, `test_no_inference_escalation_without_authorization` — Tasks 6/8/12/13/14 clauses that gate progression.
- [ ] **2. Exercise the two blocker-4 carried gates honestly** (this is where they close or stay open, so record which):
  - **Cycle-vs-loop ceiling:** pin an observed ceiling report — assert which ceiling binds first for a real v6 cycle at default `capabilities/contracts.py:241` `LoopLimits.max_tool_calls = 2` versus `config.py:34` cycle cap `3`, with defaults UNTOUCHED. Test name: `test_binding_ceiling_reported_for_default_cycle`.
  - **Graph-level two-matching-fingerprint stop:** attempt end-to-end again; `sandboxes/source_versions.py:362` refuses an identical source and `:283` parses `TaskPlan` (v1) only. If no authorized-reuse path exists, keep it a **carried open gate** — do NOT widen the parse or weaken the refusal.
- [ ] **3. Verify RED/GREEN** credential-free: `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_planning_v2_integration_journeys.py`; then guard set incl. Tasks 12/13/14 modules. Never weaken an existing assertion; strengthen instead.
- [ ] **4. Commit** (subject: `test: link planning v2 tasks into one working integration`).

A fixture that hand-builds the record being asserted is disqualifying; a broken edge must fail with an observed missing behavior — the parent §558 rule applies to this unit even though it is not Task 19.

---

### Unit 5D — Reviewed semantic-judging method

**Status of this unit's design: APPROVED by the user 2026-11-19** — the deterministic, credential-free, cited-evidence-only predicate judge as specified below is approved for implementation (predicate set: `equal_normalized`, `contains`, `set_inclusion`, `field_match`, `numeric_agree` over cited published evidence rows; anything not expressible abstains to `needs_input`; no LLM call in this lane). Model-as-judge stays out of scope: it would require the authorization-gated service lane with a recorded judge identity.

**Files:**
- Modify: `apps/api/src/openship/runs/tasks/v6_verification.py` (blocker 3's gate; `evaluate_criterion`, `CriterionResult`, `CriterionOutcomeV2` shapes)
- Extend: `apps/api/tests/test_task_verification_v6.py`

**Interfaces (parent §447 + §50):** `semantic` is one arm of the strict tagged union (`json_shape`, `required_keys`, `numeric_value`, `row_count`, `date_coverage`, `image_structure`, `semantic`); semantic adds an explicit question; outcomes stage `passed|failed|needs_input` plus cited evidence; **missing methods cannot pass**. No new evaluation modes beyond that union.

- [ ] **1. Specify the reviewed method** in one paragraph the user can approve: deterministic, credential-free, no live model, no inference call; judge the semantic question ONLY against cited published evidence rows (artifact bytes + report/criterion digests), bounded input, normalized comparison; abstain → `needs_input`. Anything requiring judgment beyond the cited rows must abstain, not guess.
- [ ] **2. RED:** `test_semantic_criterion_needs_input_without_reviewed_method` (no method → `needs_input`, cannot pass) and `test_reviewed_semantic_judge_cites_evidence_only` (judge over cited rows; uncited or out-of-bounds input → `needs_input`).
- [ ] **3. Verify RED**, then **implement only after the user approves the method**, then **Verify GREEN** with 13C/13D pins intact (`advance == "finish"`, `stopped == "blocked"`, `needs_input` floor from blocker 3 still standing).
- [ ] **4. Commit** (subject: `feat: judge semantic criteria over cited evidence deterministically`).

If the user has NOT approved the method, stop this unit and record it OPEN — an unreviewed judge must not land.

---

### Unit 5E — Integrated qualification record + merge-grade review

- [ ] **1. Coordinator re-measures the credential-free lane** at final head: expect ≥ 2,721 + all new tests, 0 failed. Record the floor line in the ledger.
- [ ] **2. Record evidence** in `docs/validations.md` and the runbook: per-clause Checkpoint B and Checkpoint C status, PG counts (pass/fail/skipped) with the env-only credential note, the ceiling-binding observation, the explicit list of service lanes NOT run and why (JetStream/full-stack/live authorization), and every carried open gate.
- [ ] **3. Whole-subplan merge-grade review** at final head (reviewer: `opencode/deepseek-v4.1-flash-free` preferred; `opencode/beam-free` fallback while its free quota is exhausted) + scoped fix wave ONLY if Critical/Important.
- [ ] **4. Docs close:** update this sub-plan's status block + unit table, the parent plan's blocker-5 paragraph, and [the master ledger](2026-11-18-master-plan-blocker-ledger.md) (strike blocker 5 as an **integration buffer, not a task close**; next work = parent **Task 15**, then 16→17→18, then parent Task 19, then Task 20). Commit (subject: `docs: close blocker 5 integrated qualification`).

## Carried items

| Item | Owner | Status |
| --- | --- | --- |
| Parent Tasks 15–18 (task decisions, successor handoff, public API/UI, bootstrap/retain/restore) | blocker 6+ | **Not started** — `runs/tasks/v6_decisions.py`, `runs/tasks/continuation.py`, `runs/sessions/projections.py`, `runs/sessions/bootstrap.py`, `runs/sessions/restore.py` all absent (verified) |
| Parent Task 19 (its own journey/full-stack/browser legs) + Task 20 (live acceptance) | after Tasks 15–18 | **OPEN, deliberately deferred** — `Dependencies: 1–18`; qualifying it now would mean stubbing the doors it exists to qualify. Its five files are absent |
| JetStream, full-stack and live service lanes | Task 19/20 with operator authorization | Open — not runnable without explicit authorization; a skipped lane keeps its gate open |
| Graph-level two-matching-fingerprint capture (authorized reuse) | the unit that later owns authorized reuse | Open — `source_versions.py:362` refusal + v1-only `:283` parse deliberately intact |
| Continuation grants + successor handoff (Tasks 15–16) | blocker 6 | Out of this sub-plan |
| Task-8 residuals (8F items 3+4) | Blocker 7 | Deferred |
| Minors M3/M4 + 14B claim-guard/truncation | Task 15+ cleanup | Deferred observations |

## Execution handoff

Approved only by explicit user instruction. Units run sequentially **5A → 5B → 5C → 5D → 5E via subagent-driven development** (implementer = the session's own model, reviewer = the approved review model, exactly one subagent at a time), mirroring the blocker 1–4 loops. 5D additionally requires the user's approval of the proposed judging method before its Step 3.

**Order to respect:** finish blocker 5 (this buffer step) BEFORE starting parent Task 15. Blocker 5 is the seam-qualification of Tasks 1–14; Tasks 15+ add continuation authority on top of that seam, and building them first would leave their behavior unqualified against an unstable base.
