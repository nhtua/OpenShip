# Task 13 Verification Gating — Blocker 3 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan unit-by-unit. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Close blocker 3 — independently verified completion. Make real goal checks gate task progression and completion: deterministic criteria recompute from evidence (a model claiming "pass" cannot override a backend failure), unverified/skipped/failed dependencies never supply verified input to dependents, and a required check that cannot be evaluated leaves the task uncompletable — honestly, behind the v6 gate.

**Architecture:** Reuse the landed foundation — `runs/tasks/checks.py` (`evaluate_criterion` :206), `runs/tasks/verification.py` (`verify_step` :206, published-artifact evidence snapshot, `VerificationError` :119), `runs/tasks/v6_contracts.py` (`CompletionCriterion` tagged union :119, stop kinds incl. `needs_input` :186, `completion_criteria` :135) — and the blocker-1 evidence chain's published typed reports. Add the missing pieces: a v6 verification report surface (`v6_verification.py`, `VerificationReportV2`), independent numeric recomputation pinned by tests, and completion gating wired at the v6 task-graph terminal step. Do not redefine contracts.

**Tech stack:** Python 3.13, FastAPI/SQLIQ-style session code, pytest (+pytest-asyncio), uv.

**Spec:** `docs/superpowers/plans/2026-11-13-planning-v2-conversation-continuity-and-python-repair.md` §Task 13 (line 418) — interfaces and RED names are copied from there.

**Status:** User approved execution on 2026-11-18 (subagent-driven; implementers on the session's own model `qwen3.8-flash-next-coder-iq1_m`, reviewers `opencode/beam-free`, exactly one subagent at a time). Baseline head `5c6fa8a` (credential-free full-lane floor 2,685 passed / 2 skipped / 0 failed at blocker-2 close). **CLOSED 2026-11-18 at `52a6739`** — units 13A–13D accepted; final credential-free lane floor 2,707 passed / 2 skipped / 0 failed; whole-subplan merge-grade review READY TO MERGE (0 Critical/Important). Carried OPEN gates, not closure: integrated-PostgreSQL Checkpoint-C journey; the durable v6 completion write is ABSENT by design (owner: Task 14/15 — v6 tasks stay `verification_pending` until it lands); verify-node-local session re-check; rev-2 fixture-seeded plan record (durable writer still legacy); semantic judging needs a reviewed method (Blocker 5); continuation grants (Tasks 15–16) out of scope.

## Global Constraints

- Every pytest invocation carries `--ignore=tests/integration/test_tool_admission_postgres.py`; the credential-free canonical lane (`apps/api`: `env -u TEST_POSTGRES_URL PYTEST_ADDOPTS='--ignore=…' uv run python scripts/run_selected_tests.py --full-lane`) must never regress below the recorded floor (2,685/2/0).
- `planning_v2_enabled` default stays `False` (`config.py:33`); tests may only monkeypatch the gate.
- NO new Alembic revision (head stays `045_task_input_authority`; planning046-class stays absent). If `verify_step_v6` needs storage, it reuses existing rows.
- No new `RETRYABLE_ERROR_CODES` (`providers/errors.py:164` stays `{"rate_limited", "provider_unavailable"}`); honest blockers reuse existing stop kinds (`v6_contracts.py:186` incl. `needs_input`).
- Credential hygiene: `TEST_POSTGRES_URL` credentials only in process env; a `git grep` for the committed fixture password must return 0 hits at head.
- Commit discipline: fresh `/tmp` message file, staged rayloc secret scan must pass, explicit paths on `git add`/`git commit --`, never `-A`/`-a`/amend; no push/merge without user consent.
- Inspect at most existing admitted artifact-byte limits; oversized unsupported evidence stays unverified (never "passed", never fabricated).
- Continuation grants (Tasks 15–16), the Task 14 repair loop itself, and live acceptance (Task 20) are out of this sub-plan.

## Units

| Unit | Scope | Depends on | Status |
| --- | --- | --- | --- |
| 13A | independent criterion evaluation: numeric recomputation, tolerance, NaN/inf, duplicate/ambiguous paths | — | Closed 2026-11-18 at `207a4f4` (RED 15→GREEN 45; review Acceptable, 3 Minors deferred) |
| 13B | `v6_verification.py` report surface: `verify_step_v6 → VerificationReportV2`, evidence binding to published blocker-1 artifacts, dependency-input honesty | 13A | Closed 2026-11-18 at `0ad359e` (GREEN 3 + 78 regression; review Acceptable, 4 Minors deferred) |
| 13C | goal-check gating wired on the v6 task-graph completion path: required criteria all-pass, honest refusals, model-pass-never-overrides-backend-failure | 13A, 13B | Closed 2026-11-18 at `c685f93` (module 6; regression 132; review Acceptable, 3 deferrals) |
| 13D | integrated qualification (credential-free floors + acceptance journey) + whole-subplan review | 13A–13C | Closed 2026-11-18 at `52a6739` (journey 7/7; lane floor 2,707/2/0; whole-subplan READY TO MERGE) |

Do not mark parent Task 13 or blocker 3 complete because a single unit passes.

### Unit 13A — independent criterion evaluation

**Files:** extend `apps/api/tests/test_task_goal_checks.py`; modify `runs/tasks/checks.py` only where a pinned test fails (evaluation already landed with NaN/inf, duplicate-key and row-limit hardening — this unit pins the spec's exact RED before widening code).

- [ ] **1. RED test:** `test_valid_chart_wrong_mean_fails` — evidence: zero-exit Python publication, decodable PNG chart, JSON result reporting mean `3.5`; the criterion is `numeric_value` comparing JSON numeric path `mean` against backend-computed CSV `mean` over an exact input artifact ref, explicit column, bounded equality filter → independently recomputed expected `1.75` → result `failed` (not `needs_input`, not `passed`). Also pin: absolute-tolerance boundary pass, NaN/infinity literal rejection (`failed`), duplicate JSON keys / ambiguous path (`needs_input` honest), and CSV exceeding the admitted row limit (`needs_input`, existing limit — not a pass).
- [ ] **2. Verify RED:** `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_task_goal_checks.py`.
- [ ] **3. Implement:** close only the gaps the RED exposes; no new evaluation modes beyond the spec union (`json_shape`, `required_keys`, `numeric_value`, `row_count`, `date_coverage`, `image_structure`, `semantic`); numeric sources are ONLY a reviewed literal target or backend-computed CSV `count|sum|mean|min|max` — no Python/SQL/expressions/imports evaluated from model-supplied data.
- [ ] **4. Verify GREEN** focused; commit `feat: independently recompute v6 goal checks`.

### Unit 13B — v6 verification report and evidence binding

**Files:** create `runs/tasks/v6_verification.py`; extend `apps/api/tests/test_task_verification_v6.py` (new module; the non-v6 `test_task_verification.py` stays green untouched); modify `runs/tasks/v6_contracts.py` only for the report type.

- [ ] **1. RED tests:** `test_v6_verify_step_reports_criteria_honestly` — `verify_step_v6(db, *, claim, task_id, step_id) -> VerificationReportV2` reuses `verify_step` machinery (evidence from published artifact rows only) plus `evaluate_criterion` over the step's task `completion_criteria`; every criterion outcome appears with its evidence binding refs. `test_skipped_or_failed_dependency_cannot_supply_verified_input` — a dependency step skipped (`user_skip` pattern from `test_task_verification.py:643`) or failed cannot contribute verified evidence to a dependent criterion → dependent is `needs_input`/`failed`, never `passed`. `test_v6_semantic_criterion_needs_input_without_method` — semantic criterion variant: explicit question + cited evidence; stages `passed|failed|needs_input`; a missing semantic method (no reviewed judge) → `needs_input`, cannot pass.
- [ ] **2. Verify RED** as above.
- [ ] **3. Implement:** `VerificationReportV2` carries per-criterion `CriterionResult` + cited artifact refs + overall `passed|failed|needs_input`; evidence binds ONLY artifacts published by the blocker-1 chain (typed publication), same-scope and byte-snapshot revalidated (reuse `_artifact_covers`/`_stored_bytes` discipline); oversized unsupported evidence stays unverified.
- [ ] **4. Verify GREEN** focused + `tests/test_task_verification.py` green; commit `feat: report v6 step verification from published evidence`.

### Unit 13C — completion gating on the v6 task-graph

**Files:** modify `runs/task_graph.py` (terminal step completion path near `verify_step` call :1595), `runs/tasks/v6_contracts.py` (task stop mapping only); extend `apps/api/tests/test_task_verification_v6.py`.

- [ ] **1. RED tests:** `test_unsupported_required_check_is_unverified` — task with a required criterion that no evaluator can satisfy (unsupported/oversized evidence) → task COMPLETION refused (honest `needs_input`-style blocker via existing stop kinds, bounded distinct message naming the criterion), never success, never `uncertain`. `test_model_pass_cannot_override_backend_failure` — model/report-claimed success with a deterministic backend criterion `failed` → gate refuses completion; the model claim is recorded as evidence, not authority. `test_v6_task_completes_only_with_all_required_criteria_passed` — completion requires every required criterion passed AND every dependency path verified (not merely every operation settled).
- [ ] **2. Verify RED:** focused `tests/test_task_verification_v6.py`.
- [ ] **3. Implement:** call `verify_step_v6` on the v6 step-completion edge; gate task completion on the report; refusals map to existing stop kinds/blockers — no new retryable codes, no fabricated uncertainty; verification re-checks do NOT re-dispatch work (no re-charge beyond the attempt's own charge — blocker-2 accounting unchanged).
- [ ] **4. Verify GREEN** focused + allowances/active-time modules green; commit `feat: gate v6 completion on verified criteria`.

### Unit 13D — integrated qualification + acceptance review

- [ ] **1. Credential-free floors:** coordinator re-measures the canonical lane at final head (≥ 2,685/2/0 + all new tests from 13A–13C).
- [ ] **2. Acceptance journey (credential-free, mirrors the E4/12D pattern):** one v6 journey — step dispatches with charge-before-dispatch (blocker 2), publishes zero-exit evidence whose chart mean is wrong (blocker-1 chain), `verify_step_v6` independently FAILS the numeric criterion, task completion is REFUSED with an honest blocker, accounting settled exactly once, and one bounded repair attempt remains admissible (Task 14 precondition preserved; no continuation granted).
- [ ] **3. Whole-subplan review** at final head (Beam Free, merge-grade) + scoped fix wave only if findings.

## Carried items

| Item | Owner | Status |
| --- | --- | --- |
| Integrated-PG Checkpoint-C journey | carried since blocker 1 | Open — not closure in this sub-plan |
| Task 14 repair loop consumes the gate | Blocker 4 | Becomes unblocked at 13D close |
| Semantic judging needs a reviewed method before it can pass | Blocker 5 (inference/live-model work) | Open — `needs_input` is the honest floor here |
| Continuation grants / successor resume | Blocker 6 / Tasks 15–16 | Explicitly out of this sub-plan |

## Review Focus

- A criterion outcome derived from model-supplied values (reported mean, claimed pass) vs the backend recomputation — deterministic failure must win, always.
- Skipped/failed dependency stepping into "verified input" for a dependent — expected: dependent stays unverified.
- Oversized or undecodable evidence treated as pass — expected: unverified/`needs_input`, never silent success.
- Completion granted while some required criterion is unsettled — expected refusal with an honest, bounded blocker.
- Verification re-dispatching work (double-charge under blocker-2 accounting) — expected: verification reads evidence only.

## Execution handoff

Execution method (subagent-driven; own-model implementers, Beam Free reviewers, one subagent at a time) mirrors the blocker-1/2 sub-plans and requires explicit user approval before the first unit starts.
