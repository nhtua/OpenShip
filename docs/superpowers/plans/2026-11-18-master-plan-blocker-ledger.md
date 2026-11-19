# Planning V2 — Master-Plan Blocker Ledger (side-check tracker)

Type: progress ledger · Date: 2026-11-18 · Status: ACTIVE — blockers 3–7 open · Summary: blocker scorecard for [parent plan](2026-11-13-planning-v2-conversation-continuity-and-python-repair.md) with task status, lane floors and next sequence.

**Goal:** Track the master plan's numbered blockers and what is next, so resumed sessions can find current state without re-deriving it. This is a tracker, not an execution plan; unit-level detail lives in the sub-plan documents.

**Parent:** [Planning V2 conversation continuity and Python repair](2026-11-13-planning-v2-conversation-continuity-and-python-repair.md). Sub-plans: [Task 8 staging](2026-11-14-task-8-v5-reuse-and-input-staging.md) (8A–8F), [evidence chain](2026-11-17-evidence-chain-python-failure-journey.md) (E1–E4), [Task 12 accounting](2026-11-18-task-12-accounting-and-settlement.md) (12A–12D).

**Head chain:** `c348dc9` (master snapshot) → E-chain `2b7d8d0`→`7464e0b`→`1690d37`→`76c7c96`→`5000b45` → accounting `f499b01`→`9f9d720`→`cdd5f24`→`005a606`→`2f61eea`→`1ecc804`→`c511b06`→`93110b5` → docs `f597008`/`c0b2e9a`/`5c6fa8a` → verification `207a4f4`→`0ad359e`→`c685f93`→`52a6739` (branch `task/planning-v2-conversation-spec`; nothing pushed or merged).

## Task status (baseline at `c348dc9`, updated through blocker-2 close)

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
| 14 repair loop | routing primitives only; blocked by 9/11/12/13 | ⚠ UNBLOCKED — prereqs 1–3 all closed — **blocker 4, NEXT** |
| 15–16 continuation decisions/successors | contracts only (`TaskDecisionCommand`), no endpoint, no 046-class migration | ❌ OPEN — blocker 6 |
| 17–20 projections/retention/integrated qualification/live acceptance | partial `PythonOperation.vue`/`TaskDecision.vue` views; lanes/acceptance not started | ❌ OPEN — blocker 5/6 territory |

## Blocker scorecard

1. ~~Evidence chain (Tasks 9+10+11, Checkpoint C)~~ — **CLOSED 2026-11-18** (E1 `2b7d8d0`, E2 `7464e0b`, E3 `1690d37`, E4 `76c7c96`; whole-subplan READY TO MERGE; docs `5000b45`). Carried OPEN: integrated-PostgreSQL Checkpoint-C journey → blocker 5.
2. ~~Safe task accounting (Task 12)~~ — **CLOSED 2026-11-18** (12A `cdd5f24` (impl `9f9d720` + fix round), 12B `2f61eea` (`005a606` + fix round), 12C `1ecc804` (3 Minors deferred), 12D `c511b06`; whole-subplan merge-grade review READY TO MERGE; docs close `93110b5`). Carried OPEN gates, explicitly NOT closure: integrated-PG Checkpoint-C journey; two pre-existing PG fixture failures (`planning044` seed graph + `new_fence` seed, owned by earlier v6-allowance fixtures, independently reproduced at BASE); gateway-node settlement move owed to Task 14/15; journey once-settle proof relocates if Task 14 settles in-node.
3. ~~**Verification + completion gating (Task 13)**~~ — **CLOSED 2026-11-19** ([task-13 sub-plan](2026-11-18-task-13-verification-gating.md): 13A `207a4f4`, 13B `0ad359e`, 13C `c685f93`, 13D `52a6739`; whole-subplan READY TO MERGE, 0 Critical/Important; no fix wave). Carried OPEN gates, not closure: durable v6 completion write ABSENT by design (owner: Task 14/15 — v6 tasks stay `verification_pending` until it lands); verify-node-local session re-check; rev-2 fixture-seeded plan record (durable writer still legacy); semantic judging needs reviewed method (Blocker 5); integrated-PG Checkpoint-C journey.
4. **Repair loop (Task 14)** — **NEXT** — sub-plan drafted in-tree: [task-14 repair loop](2026-11-19-task-14-repair-loop.md) (units 14A–14D; proposed 2026-11-19 at baseline `309adff`, awaiting user approval). Also owns the durable v6 completion write + gateway settlement move.
5. **Checkpoints B & C closure + integrated qualification (Tasks 7/11/19)** — OPEN. Checkpoint B replay evidence still unclosed; integrated-PG Checkpoint-C journey carried; credential-free integrated lane remains.
6. **Continuation decisions & successors (Tasks 15–17)** — OPEN: decision endpoint + 046-class continuation-decisions migration (stays absent) + one-successor admission + API/UI projections.
7. **Carried Task-8 residuals (8F items 3+4)** — composition lines, broader gate-off qualification — low-priority deferrals.

## Lane floors (credential-free canonical lane)

- 2,671/2/0 at `76c7c96` → 2,676/2/0 at `9f9d720` → 2,678/2/0 at `cdd5f24` → 2,684/2/0 at `1ecc804` → 2,685/2/0 at `c511b06` → 2,700/2/0 at `207a4f4` → 2,703/2/0 at `0ad359e` → 2,706/2/0 at `c685f93` → **2,707/2/0 at `52a6739` (HEAD code)** — floor rule: never regress below recorded.
- Recorded load flakes (not regressions): `test_gateway` wall-clock flake under 8-way load; `setup_db` alembic-subprocess timeout ×2 at `c511b06`; `setup_db` ×7 + synthetic-AWS-worker 60 s subprocess timeout ×1 at `c685f93` lane run 1 (zero assertion failures, all isolated-green, clean re-run 2,706/2/0).
- PG contention evidence at `c511b06`: task-allowances PG module 17 passed / 2 failed; both failures pre-existing (BASE reproduction). Endpoint via process-env only — credentials never tracked.

## Active policy anchors

- One subagent at a time; implementers = session model `qwen3.8-flash-next-coder-iq1_m`; reviewers = `opencode/beam-free`.
- Every pytest carries `--ignore=tests/integration/test_tool_admission_postgres.py` (exception: authorized PG-module run, env-only URL). Credential grep at head = 0 hits.
- `planning_v2_enabled` default `False` (`config.py:33`, monkeypatch only); no new Alembic revision (046-class absent); no new `RETRYABLE_ERROR_CODES`.
- Commit discipline: explicit paths, fresh message file CLEAN-scanned, never `-A`/`-a`/amend; no push/merge without user consent.
- Model server is user-owned (Strata instance on `:1212`) — do not start it.

## Next recommended sequence

1. **Blocker 4** — Task 14 repair loop (prereqs 1–3 closed): refresh graph assessment after each known failure, explicitly re-select the failed logical step, bounded by blocker 2's accounting; also owns the durable v6 completion write and the gateway settlement move.
2. **Blockers 5–7** then: Checkpoint B close, integrated-PG lanes (Checkpoint-C journey), continuation controls (15–17), projections/lifecycle (17–18), integrated qualification (19), live acceptance (20).
