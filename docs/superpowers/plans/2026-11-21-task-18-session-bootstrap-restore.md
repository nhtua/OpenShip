# Task 18 — Session Bootstrap, Retention, Restore — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan unit-by-unit. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Land parent Task 18: safe rollout — durable schema/readers already at head, proven by re-running `inbox038 → planning046` (fresh AND populated, SQLite + PostgreSQL, old revision files byte-untouched); bootstrap imports legacy conversations into durable sessions exactly once at a provably idle boundary, no reinterpretation; retention protection as policy (archive suspends, explicit delete removes, routine cleanup never touches the protected set); restore validates → reports (`SessionConsistencyReport`) → blocks execution; rebuild explicit and audited; plus the carried pointer batch (MIN-3, 17A-2…17A-6, MIN-4) and the closing M4 hard-cap carrier + `task.repair_exhausted` emitter with the equality pin flipped in the same commit.

**Architecture:** New modules `runs/sessions/bootstrap.py` (explicit importer, coded disqualification returns, provenance/frontier recording) and `runs/sessions/restore.py` (`validate_restored_session` → `SessionConsistencyReport`, frozen contract). Retention protection EXTENDS the maintained predicates in `events/retention.py` (`_event_has_unpublished_outbox` shape is the model for pending-write protection) + `workspace/maintenance.py` + `workspace/projects.py`; `chat/lifecycle.py` + `chat/routes.py` gain archive-suspends / delete-removes semantics and DEAD legacy code paths deleted outright (18-D2 amendment — no compat shim, no external users). `runs/sessions/admission.py` gains the rollout gate check (gate `planning_v2_enabled` stays False in source; tests monkeypatch). Migration safety lands as PG-marked re-run evidence in `tests/integration/test_planning_v2_migration_postgres.py`. Pointer batch is hunk-scoped: `continuation.py:169-173`, `events/service.py:587`, `v6_projections.py:185-188`, `continuation.py:235`, `events/routes.py:128/:159`, `task_graph.py` exhaustion site. Close unit flips `v6_projections.py:178` `hard_cap = effective_limit` stand-in to the carried value in `task_allowances.base_json` AND flips `test_planning_v2_public_api.py:661` equality pin in the SAME commit.

**Tech Stack:** Python 3.13 / SQLAlchemy 2 / FastAPI / alembic (NO new revisions — 18-D1); pytest credential-free lane + PG-marked integration on container `openship-sdd-pg` :55432; `scripts/run_selected_tests.py --full-lane`.

**Spec:** [task-18 design spec](../specs/2026-11-21-task-18-session-bootstrap-restore-design.md) (18-D1…D7 **user-approved 2026-11-21**, D2 amended same day — legacy session CODE paths deleted, no shim; P1–P10). Executors read both documents; the spec is the binding authority on any conflict.

**Parent:** [Task 18 §—](2026-11-13-planning-v2-conversation-continuity-and-python-repair.md) (binding files/tests/interfaces; parent commit subject `feat: migrate and retain persistent conversation sessions safely` lands on 18F). Closed siblings: [Task 17A sub-plan](2026-11-20-task-17a-public-projections.md) (payload authority — pointers 17A-1…17A-7 owned HERE), [Task 17B sub-plan](2026-11-20-task-17b-chat-presentation.md) (web mirror — 17B-1/17B-2 fixture re-pin stays OPEN, web files not parent-bound).

**Status:** **CLOSED 2026-11-21** — units 18A `1f4e93d` (lane 2,806), 18B `f5201e3` + fix round `14854e3` (lane 2,822), 18C `596296c` (PG 7/0; credential-free flat), 18D `4f9ce2c` + fix round `41b6fab` (PG 10/0; credential-free flat), 18E `8c905df` (lane 2,828), 18F `4a4e3d1` (parent-mandated subject exactly, lane 2,844). BASE code head `0b86db3` (clock-hygiene commit over docs head `b75c9e5` = the 18-D2 amendment). Unit reviews (Hy4 `opencode/hy4-flash-free`): 18A APPROVED WITH OBSERVATIONS 0/0, 18B CHANGES REQUESTED → one fix round → APPROVED WITH OBSERVATIONS 0/0, 18C READY WITH MINORS 0/0, 18D APPROVED WITH OBSERVATIONS with **1 Important** → one fix round → APPROVED 0/0/0, 18E READY WITH MINORS 0/0, 18F APPROVED — READY WITH MINORS 0/0. **Whole-subplan merge grade: READY WITH MINORS — 0 Critical / 0 Important / 18 Minors carried with owners** (18A 3 + 18B 4 + 18C 3 + 18D 0 + 18E 4 + 18F 4), no fix wave beyond the two unit fix rounds. Credential-free lane floor **raised 2,799 → 2,844 / 2 / 0** (18A +7, 18B +16, 18C/18D PG-marked +0 credential-free, 18E +6, 18F +16; coordinator-measured at every unit head, 8 shards exit 0). Alembic head `planning046` (46 revisions, 18-D1 honored — ZERO new; hard-cap carrier rides `task_allowances.base_json`). ZERO `apps/web/**` files subplan-wide; web lane untouched at 45/466. Credential grep ZERO at every head. Nothing pushed or merged.

## Global Constraints

- Dispatch policy: exactly ONE subagent in flight; implementers `strata/qwen3.8-flash-next-coder-iq1_m`; reviewers (unit + fix re-reviews + merge-grade) `opencode/hy4-flash-free`.
- Commit discipline: one commit per unit, fresh `/tmp/opencode` message file, explicit paths on `git add`/`git commit -F` (never `-A`/`-a`/amend), rayloc staged scan must PASS (accept reviewed false positives into `.rayloc.yaml`, never weaken content), tree clean after each unit. No push, no merge without user consent.
- **API-only.** ZERO `apps/web/**` files touched (17B-1/17B-2 web fixture re-pin stays OPEN → integration follow-up). Web lane untouched at 45 files / 466 tests.
- Credential-free api lane floor **2,799 / 2 / 0** — never regresses; new credential-free tests RAISE the pass count. Every pytest invocation carries `--ignore=tests/integration/test_tool_admission_postgres.py`; full lane from `apps/api`: `env -u TEST_POSTGRES_URL PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' uv run python scripts/run_selected_tests.py --full-lane`. Never two full sweeps concurrently.
- **PG evidence rules:** `TEST_POSTGRES_URL` ONLY as process env, never committed/echoed; container `openship-sdd-pg` :55432, plain `docker start` (no `-d`); password via `docker exec openship-sdd-pg printenv POSTGRES_PASSWORD` at runtime. Credential grep ZERO at every head. NEVER touch model server 127.0.0.1:1212.
- Alembic head stays `planning046` (18-D1: ZERO new revisions through Task 18; the hard-cap carrier rides `task_allowances.base_json` as a versioned JSON key). `config.py:33 planning_v2_enabled = False` untouched — tests monkeypatch only; the gate is NEVER flipped in source.
- Legacy DATA preservation: bootstrap NEVER rewrites legacy durable rows; incomplete legacy tool calls become history, never open calls, no fabricated results (the data-level pins stay binding verbatim even under the 18-D2 code-path amendment). Parent RED names land VERBATIM: `test_import_once_only_at_idle_legacy_boundary`, `test_incomplete_legacy_calls_become_history_not_open_calls` (18A), `test_archive_restore_preserves_head_and_artifacts`, `test_missing_restore_bytes_blocks_without_empty_thread` (18C).
- Dead-code deletions (18-D2): ONLY entry points/call sites within parent-bound files (`chat/lifecycle.py`, `chat/routes.py`, `runs/sessions/admission.py`) superseded by bootstrap/restore, each proven dead BEFORE deletion (grep for maintained callers + test leg) — RED-first discipline applies; anything ambiguous stays, with the ambiguity recorded.
- Task 19/20 modules never created early; no Playwright/browser e2e here (MIN-4 leg is the credential-free behavioral lane); no service/provider activation — authorization only.

## Review Focus

1. BOOTSTRAP never reinterpretates legacy state: opaque/incompatible continuation stays private and UNFORWARDED; active/waiting/uncertain/open-decision/pending-write each DISQUALIFY with a coded return, zero partial import; idempotence = zero new rows on re-run (→ 18A).
2. PROTECTED-SET completeness: one missed class = live data loss — required tasks + plans/attempts/cycles, origin runs, transcripts/refs, sources/diagnostics lineage, `session_checkpoint_receipts`, pending writes (unpublished outbox) all pinned SURVIVING retention sweeps + maintenance; legacy terminal-run cleanup still allowed (→ 18B).
3. RESTORE blocks on ANY mismatch: never partial-trust execution; report names EXACT missing public refs; leak-free per P10 (no owner/fence/receipt digests) (→ 18C).
4. MIGRATION byte-untouched: old revision files + snapshot bytes unchanged; downgrade with v6 rows REFUSES (pinned refusal, not deletion) (→ 18D).
5. POINTER batch hunk-scoped: only the named hunks touched; 17A-6 exit-word decision recorded honestly (implement only if the maintained door is unambiguous in owned files, else re-record EXPLICITLY OPEN — no invention) (→ 18E).
6. CARRIER flip atomicity: code + equality-pin flip in ONE commit, no disagreement window; `task.repair_exhausted` exactly-once on exhaustion determination, ZERO on non-exhaustion/refusals (17A discipline) (→ 18F).

---

### Task 18A: Bootstrap importer — idle-boundary, once-only, no reinterpretation

**Owns:** `apps/api/src/openship/runs/sessions/bootstrap.py` (new), `apps/api/tests/test_session_bootstrap_retention.py` (new — bootstrap + retention legs share this parent-bound file).

- [ ] **1. RED tests:** `test_import_once_only_at_idle_legacy_boundary` (parent name verbatim) — idle legacy conversation imports ONCE (ordered, provenance + frontier recorded); SECOND `bootstrap_session` call lands ZERO new rows; each disqualifier legged: active run / waiting / uncertain state / open decision / unpublished outbox → coded return, ZERO partial import rows. `test_incomplete_legacy_calls_become_history_not_open_calls` (verbatim) — seeded legacy half-call renders as history in the imported thread, never an open call; ZERO fabricated results. Opaque incompatible continuation: stays private, UNFORWARDED, legacy bytes byte-untouched.
- [ ] **2. Implement:** `bootstrap_session(db: Session, *, conversation_id: UUID, principal_id: UUID) -> ConversationSession` — disqualification predicate first (reuse maintained status words; read, never infer), then ordered import (retained messages, compatible COMPLETE transcripts, refs) into the existing `conversation_sessions` surface (039 shape — no new columns); provenance/frontier recorded explicitly; idempotence via ledger-style marker.
- [ ] **3. Verify GREEN:** targeted `uv run pytest tests/test_session_bootstrap_retention.py` (with the ignore flag); credential-free full lane ≥ 2,799 pass / skip ≥ 2 / ZERO fail; ruff clean.
- [ ] **4. Commit:** `feat: bootstrap legacy conversations into durable sessions once` (own subject; parent subject is 18F).

### Task 18B: Retention protection + archive/delete lifecycle + dead legacy code removal

**Owns:** `apps/api/src/openship/events/retention.py`, `apps/api/src/openship/workspace/maintenance.py`, `apps/api/src/openship/workspace/projects.py`, `apps/api/src/openship/chat/lifecycle.py`, `apps/api/src/openship/chat/routes.py`; extends `apps/api/tests/test_session_bootstrap_retention.py`.

- [ ] **1. RED tests:** seeded live v6 session (required task + attempts + origin run + receipts + transcript + pending outbox write) survives `run_retention` + `dry_run_retention` + workspace maintenance sweep — each protected class pinned surviving individually; legacy terminal-run cleanup still allowed (positive control leg). Archive leg: archived conversation keeps session head trio + receipts + artifacts byte-identical (status word change only); explicit delete through policy removes coherently (no orphan receipts).
- [ ] **2. Dead-code pass:** enumerate superseded legacy session entry points in the three owned chat/admission-adjacent files; for each, prove no maintained caller (grep + a leg), then DELETE completely — no shim, no stub (18-D2 amendment). Ambiguous sites: left intact, recorded in the ledger for 18F to re-record.
- [ ] **3. Implement:** extend the maintained prune predicates (model: `_event_has_unpublished_outbox`) so every protected class is filtered out of deletion paths; archive suspends (identity/status word), delete removes through policy.
- [ ] **4. Verify GREEN:** targeted run; credential-free full lane ≥ 2,799 / ZERO fail; ruff.
- [ ] **5. Commit:** `feat: protect durable session data from routine retention` (own subject).

### Task 18C: Restore + SessionConsistencyReport (PG-marked)

**Owns:** `apps/api/src/openship/runs/sessions/restore.py` (new — `validate_restored_session` + `SessionConsistencyReport` frozen contract), `apps/api/tests/integration/test_session_restore_postgres.py` (new, PG-marked).

- [ ] **1. RED tests (PG):** `test_archive_restore_preserves_head_and_artifacts` (verbatim) — coordinated restore across application rows + checkpointer + artifact backup keeps the SAME session identity, head trio + artifacts intact. `test_missing_restore_bytes_blocks_without_empty_thread` (verbatim) — missing artifact bytes → report names the EXACT missing public ref and admission for that session is BLOCKED (no execution on an empty thread). Head-trio vs receipts mismatch and frontier mismatch each produce their report class. P10 legs: report + return shapes carry ZERO owner fence tokens / receipt digests / private continuation content.
- [ ] **2. Implement:** `validate_restored_session(db: Session, *, session_id: UUID, artifact_store, checkpointer) -> SessionConsistencyReport`; rebuild/reimport is an explicit audited operation recording provenance — NEVER an automatic fallback; admission (`runs/sessions/admission.py` read-side only here) refuses execution for a session with an unresolved report.
- [ ] **3. Verify:** PG run with `TEST_POSTGRES_URL` process env (container rules above) GREEN; credential-free lane unchanged floor (PG file skips credential-free).
- [ ] **4. Commit:** `fix: audit restored sessions and block execution on inconsistency` (own subject — retune wording to content at commit time).

### Task 18D: Migration rollout/rollback safety (PG-marked)

**Owns:** `apps/api/tests/integration/test_planning_v2_migration_postgres.py` (new, PG-marked), `apps/api/src/openship/runs/sessions/admission.py` (rollout gate READ: gate-off → v6 admission refused; gate never flipped in source).

- [ ] **1. PG evidence tests:** `inbox038 → planning046` chain re-run GREEN fresh (empty) AND populated (seeded with v6 rows) on SQLite + PostgreSQL; old revision files + alembic snapshot bytes byte-untouched (assert vs git); downgrade WITH v6 rows present REFUSES via a pinned coded path (not silent deletion); gate-off rollback keeps existing v6 data readable and safely blocked (admission refuses; data intact).
- [ ] **2. Implement:** admission rollout check — gate-off = coded refusal (mirrors existing gate semantics); NO new alembic revisions (18-D1), head stays `planning046`.
- [ ] **3. Verify:** PG-marked run GREEN; credential-free lane ≥ 2,799 / ZERO fail; alembic head `planning046`.
- [ ] **4. Commit:** `feat: prove migration rollout and rollback safety at head` (own subject).

### Task 18E: Pointer batch — MIN-3, 17A-2…17A-6, MIN-4 (hunk-scoped)

**Owns (hunk-scoped ONLY):** `runs/tasks/continuation.py` (:169-173 origin decode; :235 admit-emitter leg hardening), `events/service.py:587` (α seam), `runs/tasks/v6_projections.py:185-188` (O5), `events/routes.py:128/:159` (corrupt-row mapping), `events/schemas.py` (contract reference only), plus test extensions in existing/owned test files; `docs/superpowers/plans/2026-11-20-task-17a-public-projections.md` status lines if a pointer closes.

- [ ] **1. MIN-3:** seed unreadable origin `execution_configuration` JSON → coded `policy_change_before_claim` fail-closed, ZERO writes (mirror the successor read's `(ValueError, TypeError)` mapping at :188-202; no new error code).
- [ ] **2. 17A-2:** α discriminator at `service.py:587` — task-consistent where both views exist; corrupt-lane divergence pinned + documented (pin, not invention).
- [ ] **3. 17A-3:** duplicate open decisions seeded → `pending_decision_id` projection surfaces coded ambiguity (MIN-1 pattern: never renders a wrong id), `v6_projections.py:185-188`.
- [ ] **4. 17A-4:** admit-emitter `landed > 0` skip branch at `continuation.py:235` → explicit TEST leg (test-only hardening, no source edit if branch is correct).
- [ ] **5. 17A-5:** corrupt schema-version event row at the HTTP face → coded leak-free 4xx at `events/routes.py:128/:159` (service already refuses; route mapping lands here).
- [ ] **6. 17A-6:** `exit`-word — inspect the maintained door; implement the operation-event emitter ONLY if unambiguous in owned files, else re-record EXPLICITLY OPEN in the ledger (no invention).
- [ ] **7. MIN-4 behavioral leg:** successor ACTUALLY dispatches remaining SAME-task work — `consumed` byte-uncharged at dispatch, no second block/grant/lineage — credential-free lane pins here (16D structural pin stands).
- [ ] **8. Verify:** targeted runs GREEN each; credential-free full lane ≥ 2,799 / ZERO fail; credential grep 0.
- [ ] **9. Commit:** `fix: close carried projection and continuation seams` (own subject).

### Task 18F: Close — M4 hard-cap carrier + repair_exhausted emitter + docs

**Owns:** `runs/tasks/v6_projections.py:178` (carrier read), `runs/tasks/allowances.py` (grant/allowance doors write the versioned hard-cap key in `base_json` — payload-level versioning, zero storage change), `runs/task_graph.py` (`cycle_attempts_exhausted`/allowance-exhausted blocker site :246-299 → `task.repair_exhausted` append_schema2_event exactly-once per cycle-terminal determination), `apps/api/tests/test_planning_v2_public_api.py:661` (equality pin FLIPPED same commit), new `docs/operations/planning-v2.md`; close docs: this sub-plan + parent §Task 18 + master ledger + `docs/validations.md`.

- [ ] **1. RED:** no-grants → `hard_cap == effective_limit` (equality retained as the no-grant case); grant raises `effective_limit` ONLY → `hard_cap` stays the carried value (`effective_limit > hard_cap` distinguishes); `task.repair_exhausted` exactly-once on exhaustion determination (crash-replay lands one), ZERO on non-exhaustion and refusals; envelope decodes through 17A's maintained decode (no new envelope shape).
- [ ] **2. Implement + FLIP IN SAME COMMIT:** carrier key written by maintained grant doors; projection reads carried value; `test_planning_v2_public_api.py:661` equality pin flipped to grant-distinguishes pin — code and test agree at the resulting head ONLY.
- [ ] **3. Docs:** `docs/operations/planning-v2.md` — rollout/rollback procedure, archive-suspend vs explicit-delete semantics, restore audit (report classes + what blocks), bootstrap boundary rules. Then close docs: sub-plan status + strike-through, parent §Task 18 close note, master ledger (18 CLOSED + carried rows for anything left open incl. 17B-1/17B-2 seam + 17A-6 decision outcome), `validations.md` Task 18 evidence section (incl. PG re-run evidence), next-sequence → Task 19.
- [ ] **4. Verify close:** credential-free full lane GREEN (≥ 2,799, raised by new tests) 8 shards exit 0; alembic head `planning046` (46 revisions); web lane byte-untouched (0 `apps/web` files changed subplan-wide); credential grep ZERO at head; tree clean.
- [ ] **5. Commit:** `feat: migrate and retain persistent conversation sessions safely` (parent-mandated subject, exactly) — then the docs close as a SEPARATE `docs:` commit (17A/17B precedent).

---

## Close-out (after all units accepted)

Whole-subplan merge grade by `opencode/hy4-flash-free` (READY / READY WITH MINORS required; Critical/Important → fix rounds with owners). Docs close = ONE commit; carried MINs get owner rows in the master ledger (17B-1/17B-2 seam re-recorded OPEN → integration follow-up unless the approved scope folds it).
