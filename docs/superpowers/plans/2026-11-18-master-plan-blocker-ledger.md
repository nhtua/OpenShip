# Planning V2 — Master-Plan Blocker Ledger (side-check tracker)

Type: progress ledger · Date: 2026-11-18 · Status: ACTIVE — blockers 5–7 open (blockers 1–4 closed) · Summary: blocker scorecard for [parent plan](2026-11-13-planning-v2-conversation-continuity-and-python-repair.md) with task status, lane floors and next sequence.

**Goal:** Track the master plan's numbered blockers and what is next, so resumed sessions can find current state without re-deriving it. This is a tracker, not an execution plan; unit-level detail lives in the sub-plan documents.

**Parent:** [Planning V2 conversation continuity and Python repair](2026-11-13-planning-v2-conversation-continuity-and-python-repair.md). Sub-plans: [Task 8 staging](2026-11-14-task-8-v5-reuse-and-input-staging.md) (8A–8F), [evidence chain](2026-11-17-evidence-chain-python-failure-journey.md) (E1–E4), [Task 12 accounting](2026-11-18-task-12-accounting-and-settlement.md) (12A–12D), [Task 13 verification gating](2026-11-18-task-13-verification-gating.md) (13A–13D), [Task 14 repair loop](2026-11-19-task-14-repair-loop.md) (14A–14D).

**Head chain:** `c348dc9` (master snapshot) → E-chain `2b7d8d0`→`7464e0b`→`1690d37`→`76c7c96`→`5000b45` → accounting `f499b01`→`9f9d720`→`cdd5f24`→`005a606`→`2f61eea`→`1ecc804`→`c511b06`→`93110b5` → docs `f597008`/`c0b2e9a`/`5c6fa8a` → verification `207a4f4`→`0ad359e`→`c685f93`→`52a6739` → repair loop docs-open `e433926`→14A `09c3c2e`→14B `33843c9`→14C `ca89c1d`→`239acb3`→14D `60a56c0`→ this docs-close commit (branch `task/planning-v2-conversation-spec`; nothing pushed or merged).

## Task status (baseline at `c348dc9`, updated through blocker-4 close)

| Task | Baseline at `c348dc9` | Now |
| --- | --- | --- |
| 1–6 sessions/identity/history/checkpoints/admission/chat | ✅ implemented + reviewed; Checkpoint A passed (real-PG saver evidence) | ✅ unchanged |
| 7 replay/reconciliation | foundation reviewed; `reconcile_publication` deferred to Task 11's path; Checkpoint B NOT closed | ⚠ still open — Checkpoint B evidence owed to blocker 5 |
| 8 authorized prior-artifact inputs | ✅ CLOSED via 8A–8F (journey + three compiled refusals; items 3+4 carried) | ✅ CLOSED (carried minors = blocker 7) |
| 9 Python diagnostics | ❌ no production consumer | ✅ CLOSED at scope — typed report consumed on the v6 tool path (E1) |
| 10 source lineage | ❌ no production capture caller | ✅ CLOSED at scope — capture/replay wired (E2) |
| 11 failed-evidence publication | ❌ durable publication + replay unimplemented; Checkpoint C open | ✅ credential-free Checkpoint C qualified (E3/E4); integrated-PG Checkpoint-C journey carried OPEN (blocker 5) |
| 12 allowances/accounting | ❌ `v6_clock.py` zero production imports; wiring open | ✅ CLOSED — blocker 2 complete at `c511b06`, docs close `93110b5` |
| 13 verification/completion gating | ❌ `completion_checks` authored but never evaluated | ✅ CLOSED at scope — blocker 3 complete 2026-11-19 at `52a6739` (independent recompute beats model claims; completion gated on verified criteria + dep paths) |
| 14 repair loop | routing primitives only; blocked by 9/11/12/13 | ✅ CLOSED at scope — blocker 4 complete 2026-11-19 at `60a56c0` (14A–14D; same-step repair under fresh evidence-derived assessment, cycle+allowance bounds, honest two-match/cycle stops, durable v6 `completed` write on verified criteria only) |
| 15–16 continuation decisions/successors | contracts only (`TaskDecisionCommand`), no endpoint, no 046-class migration | ❌ OPEN — blocker 6 |
| 17–20 projections/retention/integrated qualification/live acceptance | partial `PythonOperation.vue`/`TaskDecision.vue` views; lanes/acceptance not started | ❌ OPEN — blocker 5/6 territory |

## Blocker scorecard

1. ~~Evidence chain (Tasks 9+10+11, Checkpoint C)~~ — **CLOSED 2026-11-18** (E1 `2b7d8d0`, E2 `7464e0b`, E3 `1690d37`, E4 `76c7c96`; whole-subplan READY TO MERGE; docs `5000b45`). Carried OPEN: integrated-PostgreSQL Checkpoint-C journey → blocker 5.
2. ~~Safe task accounting (Task 12)~~ — **CLOSED 2026-11-18** (12A `cdd5f24` (impl `9f9d720` + fix round), 12B `2f61eea` (`005a606` + fix round), 12C `1ecc804` (3 Minors deferred), 12D `c511b06`; whole-subplan merge-grade review READY TO MERGE; docs close `93110b5`). Carried OPEN gates, explicitly NOT closure: integrated-PG Checkpoint-C journey; two pre-existing PG fixture failures (`planning044` seed graph + `new_fence` seed, owned by earlier v6-allowance fixtures, independently reproduced at BASE); gateway-node settlement move owed to Task 14/15; journey once-settle proof relocates if Task 14 settles in-node.
3. ~~**Verification + completion gating (Task 13)**~~ — **CLOSED 2026-11-19** ([task-13 sub-plan](2026-11-18-task-13-verification-gating.md): 13A `207a4f4`, 13B `0ad359e`, 13C `c685f93`, 13D `52a6739`; whole-subplan READY TO MERGE, 0 Critical/Important; no fix wave). Carried OPEN gates, not closure: durable v6 completion write ABSENT by design (owner: Task 14/15 — v6 tasks stay `verification_pending` until it lands); verify-node-local session re-check; rev-2 fixture-seeded plan record (durable writer still legacy); semantic judging needs reviewed method (Blocker 5); integrated-PG Checkpoint-C journey.
4. ~~**Repair loop (Task 14)**~~ — **CLOSED 2026-11-19** at `60a56c0` ([task-14 repair loop](2026-11-19-task-14-repair-loop.md): 14A `09c3c2e`, 14B `33843c9`, 14C `239acb3`, 14D `60a56c0` all accepted; whole-subplan merge-grade review **Ready with minors**, 0 Critical / 0 Important, **no fix wave**). Delivered: fresh evidence-derived assessment per settled failure (`_settled_failure_repair` + `assessment_is_current_for_claim` reading PUBLISHED row digests), SAME-logical-step re-dispatch through the existing action gate, bounded by `planning_v2_total_attempts_per_cycle` AND every allowance, honest dimension-named stop on `repeated_failure_pair` (two matching fingerprints) or `cycle_attempts_exhausted`, retained-error publication with zero fresh generation, and the durable v6 `completed` write (`v6_state.py` `record_v6_step_verification`) gated on `completion_stop_v6` may-complete + the gateway settlement move. Credential-free lane raised to **2,721/2/0**. Carried open gates, explicitly NOT closure: graph-level two-matching-fingerprint exercise → Task 15 (no authorized-reuse capture path; `source_versions.py:362` refusal and v1-only `:283` parse deliberately intact); default-`LoopLimits` vs cycle-cap binding in real deployments → Task 19 integrated lane; Minors M3/M4 + 14B claim-guard/truncation → Task 15/19 cleanup.
5. **Integration buffer — Checkpoints B & C closure (Tasks 7/11 evidence gates)** — **SUB-PLAN DRAFTED 2026-11-19, awaiting user approval**: [blocker 5 integrated qualification](2026-11-19-blocker-5-integrated-qualification-and-checkpoints.md) (units 5A–5E; baseline `7307283`, floor 2,721/2/0). This blocker is a **buffered integration step linking Tasks 1–14 into one working v6 agent path**, deliberately NOT parent Task 19 — Task 19 says `Dependencies: 1–18` and Tasks 15–18 are absent, so its browser/cross-run/full-stack legs cannot be qualified honestly now. Confirmed open gaps: `reconcile_pending_dispatch` (`runs/sessions/reconcile.py:27`) has NO production consumer, parent Task 7's `test_unsettled_dispatch_becomes_uncertain` is absent from the tree, two allowance-PG fixture seeds fail at BASE (`test_task_allowances_postgres.py:171` hand-built 043 schema, `:1097` fence/clock takeover), and the semantic-judging method is unreviewed.
6. **Continuation decisions & successors (Tasks 15–17)** — OPEN: decision endpoint + 046-class continuation-decisions migration (stays absent) + one-successor admission + API/UI projections.
7. **Carried Task-8 residuals (8F items 3+4)** — composition lines, broader gate-off qualification — low-priority deferrals.

## Lane floors (credential-free canonical lane)

- 2,671/2/0 at `76c7c96` → 2,676/2/0 at `9f9d720` → 2,678/2/0 at `cdd5f24` → 2,684/2/0 at `1ecc804` → 2,685/2/0 at `c511b06` → 2,700/2/0 at `207a4f4` → 2,703/2/0 at `0ad359e` → 2,706/2/0 at `c685f93` → 2,707/2/0 at `52a6739` (blocker 3 close) → 2,711/2/0 at `09c3c2e` (14A) → 2,715/2/0 at `33843c9` (14B) → 2,719/2/0 at `239acb3` (14C) → **2,721/2/0 at `60a56c0` (14D, HEAD code)** — floor rule: never regress below recorded. Credential grep 0 at every head.
- Recorded load flakes (not regressions): `test_gateway` wall-clock flake under 8-way load; `setup_db` alembic-subprocess timeout ×2 at `c511b06`; `setup_db` ×7 + synthetic-AWS-worker 60 s subprocess timeout ×1 at `c685f93` lane run 1 (zero assertion failures, all isolated-green, clean re-run 2,706/2/0).
- PG contention evidence at `c511b06`: task-allowances PG module 17 passed / 2 failed; both failures pre-existing (BASE reproduction). Endpoint via process-env only — credentials never tracked.

## Active policy anchors

- One subagent at a time; implementers = session model `qwen3.8-flash-next-coder-iq1_m`; reviewers = `opencode/deepseek-v4.1-flash-free` (preferred) with `opencode/beam-free` as the in-session fallback while the DeepSeek free quota is exhausted — ALL blocker-4 reviews (14A/14B/14C unit reviews + 14D whole-subplan merge-grade review) ran on `beam-free` after one quota-exhausted attempt produced no work product.
- Every pytest carries `--ignore=tests/integration/test_tool_admission_postgres.py` (exception: authorized PG-module run, env-only URL). Credential grep at head = 0 hits.
- `planning_v2_enabled` default `False` (`config.py:33`, monkeypatch only); no new Alembic revision (046-class absent); no new `RETRYABLE_ERROR_CODES`.
- Commit discipline: explicit paths, fresh message file CLEAN-scanned, never `-A`/`-a`/amend; no push/merge without user consent.
- Model server is user-owned (Strata instance on `:1212`) — do not start it.

## Next recommended sequence

1. ~~**Blocker 4** — Task 14 repair loop~~ — **CLOSED 2026-11-19** at `60a56c0` (lane 2,721/2/0).
2. **NEXT — Blocker 5 (integration buffer, not a task close)**: see [blocker 5 sub-plan](2026-11-19-blocker-5-integrated-qualification-and-checkpoints.md) (units 5A–5E) — Checkpoint B close (Task 7 replay/reconciliation evidence, incl. the missing `reconcile_pending_dispatch` worker consumer and the absent `test_unsettled_dispatch_becomes_uncertain`), Checkpoint C integrated-PG leg (Task 11, after repairing the two BASE-failing allowance-PG fixture seeds), a cross-task integration journey linking Tasks 1–14 (unit 5C, **deliberately NOT parent Task 19**), and a user-approved semantic-judging method. It also exercises blocker 4's cycle-vs-`LoopLimits` ceiling observation.
3. **THEN parent Task 15** (blocker 6 begins): task-owned continuation/repair decisions. **Decision owed first:** Task 15's step text says "Create migration 045" but `045_task_input_authority` is taken and the plan's table reserves `046_task_continuation_decisions` — confirm with the user that a new 046 revision may land at Task 15.
4. **Then Tasks 16 → 17A/17B → 18** (successor handoff, public API/UI projections, chat presentation, bootstrap/retain/restore).
5. **THEN parent Task 19** (its own `test_planning_v2_journeys.py` + fixtures + full-stack/browser legs — qualification only possible after Tasks 15–18 exist), and **Task 20** live acceptance last, behind explicit live/provider authorization.
6. Blocker 7 (carried Task-8 8F items 3+4) stays a low-priority deferral throughout.
