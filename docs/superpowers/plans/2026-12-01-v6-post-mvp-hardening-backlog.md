---
type: plan
summary: Deferred post-MVP backlog of security hardening, multi-dimensional grant accounting, legacy v1-v5 removal, crash-race fault injection, and full-stack/live acceptance gates moved out of the 2026-12-01 deliverable continuity plan.
date: 2026-12-01
status: deferred — post-MVP backlog after 2026-12-01-v6-deliverable-continuity-plan
---

# V6 Post-MVP Hardening & Advanced Agentics Backlog

**Entry Criteria:** Activate this backlog **only after** [2026-12-01-v6-deliverable-continuity-plan.md](2026-12-01-v6-deliverable-continuity-plan.md) is green and working end-to-end on real conversations.

All items below are preserved from [2026-11-13-planning-v2-conversation-continuity-and-python-repair.md](2026-11-13-planning-v2-conversation-continuity-and-python-repair.md) and [2026-11-23-v6-native-continuity-completion.md](2026-11-23-v6-native-continuity-completion.md) (Tasks 6–12 & 20) so nothing is lost when delivering the MVP.

---

## Phase H1 — Multi-Dimensional Grant Accounting & Rich Wait UX

*Deferred from 2026-11-23 Tasks 6 & 9:*

- [ ] **H1.1 — 6-Dimension Linear `TaskGrantRecord` Accounting:** Re-enable cumulative cross-episode `TaskAllowance` tracking across all 6 dimensions (`steps`, `tool_calls`, `model_turns`, `generation_attempts`, `output_tokens`, `active_ms`), separate `TaskBaseAllowance` from operator hard caps (`HARD_CAP_CARRIER_KEY`), and enforce `base * (1 + approved_continuations)` without compounding.
- [ ] **H1.2 — Full 7 Wait Kinds × 12 Actions:** Re-enable `configuration`, `recovery` (`abort`, `repeat_step`, `continue_next` with `_close_interrupted_calls`), `execution_continuation`, `repair_cycle`, `combined_continuation`, and `provide_guidance` text input in `TaskDecision.vue` / `v6_decisions.py`.
- [ ] **H1.3 — Web Lane-Debt Recovery & Stream Parity:** Re-enable `retryV6Refresh` / `retryTaskLaneRefresh(taskId)` in `apps/web/src/stores/chat.ts`, `V6_FOLDED_TASK_EVENTS` in `taskProgress.ts`, and coded 409 refusal on corrupt `TaskPlanRecord` / `TaskDecisionRecord` payloads (`events/service.py` 17A-2).

---

## Phase H2 — Strict Domain Verification & Provenance Hardening

*Deferred from 2026-11-23 Tasks 2, 3, 4, 8:*

- [ ] **H2.1 — Mandatory 7-Family `reviewed_checks` Enforcement:** Tighten `validate_plan_draft` and `verify_step_v6` when strict domain verification is desired (`json_shape`, `required_keys`, `numeric_value` recomputed from CSV bytes, `row_count`, `date_coverage`, `image_structure`, `semantic`).
- [ ] **H2.2 — Strict Provenance & Citation Attestation:** Re-introduce `[inspected]` vs. `[metadata]` byte-door attestation and explicit basis/citation enforcement if required for high-assurance compliance mode.
- [ ] **H2.3 — Cross-Connection Input Isolation (`_independent_session`):** Re-evaluate whether `runs/tasks/inputs.py` needs physically distinct DBAPI connection checks for multi-tenant isolation beyond conversation-scoped trust.

---

## Phase H3 — Crash-Race, Restore-Audit & Secrecy Hardening

*Deferred from 2026-11-23 Tasks 7, 8, 11:*

- [ ] **H3.1 — Fenced Checkpointer & Stage Receipt Compaction (old Task 7):**
  - Ensure `GuardedPostgresSaver._inflight_put` is written/cleared strictly under `self._guard_lock` with `try/finally` reset.
  - Compact `commit_stage_input` receipts (drop serialized `ModelRequest` payloads and unify `evidence_digest` across all stages).
  - Qualify two-process PostgreSQL barrier competition (`test_v6_native_replay_postgres.py`) and pending-write fan-in safety.
- [ ] **H3.2 — Lifetime Retention, Restore Audit & Secrecy Probes (old Task 8):**
  - Enforce `native_conversation_predicate()` across all `events/retention.py`, `workspace/maintenance.py`, `artifacts/maintenance.py`, and `runs/sessions/restore.py` sweeps.
  - Preserve `blocked` and `waiting` dispositions across `chat/lifecycle.py` archive/unarchive and wire `ensure_execution_allowed` across all admission doors.
  - Close error-render credential-leak surfaces (`messaging/connection.py`, `worker.py`, `broker.py`) with synthetic secret-sentinel tests (`test_v6_native_secrecy.py`).
- [ ] **H3.3 — Owned Subprocess & NATS JetStream Fault-Injection Harness (old Task 11):**
  - Build `tests/fixtures/planning_v2/native_stack.py`, `tests/full_stack/planning_v2_process.py`, and `tests/integration/test_v6_native_jetstream.py` for redelivery-after-worker-death, lease expiry, and non-quarantining old-generation delivery.

---

## Phase H4 — Legacy Runtime (`v1–v5`) Removal & Full-Stack / Live Qualification

*Deferred from 2026-11-23 Tasks 10, 12, 20:*

- [ ] **H4.1 — Remove Superseded `v1–v5` Agent Execution Paths (old Task 10):**
  - Relocate `ModelResult` out of `runs/graph.py`; delete `runs/task_graph.py`, `runs/graph.py`, `runs/agent_graph.py`, and `runs/sessions/bootstrap.py`; close `POST /api/runs/{conversation_id}/turns` for native conversations; migrate or retire ~30 legacy test modules per `docs/testing/v6-native-test-transition.md`.
- [ ] **H4.2 — Full-Stack Browser & Real OpenSandbox Qualification (old Task 12):**
  - Build `apps/api/tests/full_stack/planning_v2_harness.py`, `apps/api/tests/full_stack/test_planning_v2.py`, and `apps/web/tests/full-stack/planning-v2.spec.ts` running against live PostgreSQL, JetStream, and OpenSandbox.
- [ ] **H4.3 — Authorized Live-Provider Qualification (old Task 20 / P28):**
  - Run `OPENSHIP_LIVE_PLANNING_V2=1` (`tests/live/test_planning_v2_journey.py`) against a real LLM provider and obtain explicit human acceptance before enabling `planning_v2_enabled=True` in production defaults or resuming Phase 7B.
