# Task 17A — Public Projections — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan unit-by-unit. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Land parent Task 17A: ONE shared, versioned projection surface (task summary / session summary / Python report) used identically by durable event payloads and reload reads; plus the two owed Task-16 MIN pointers (delivery-hook decision read, wait-to-END owner guard).

**Architecture:** `project_task_summary_v2` extends `runs/tasks/v6_projections.py`; new `runs/sessions/projections.py` owns session-summary projections; `execution/projections.py` gains `PythonReportSummaryV1` + `project_python_report`. Events side: schema-2 envelopes ride the existing persisted `Event(type, payload-JSON)` storage (D1 — zero new Alembic); read decode refuses unknown schema versions. Reads side: snapshot/stream gain nullable `session` + task summaries keyed by task_id; operations gain `python_report`; v6 member-run reads gain task identity; the v6 decision route replays via the SHARED projection (never hand-assembled).

**Tech Stack:** Python 3.13 / SQLAlchemy / Pydantic frozen contracts; FastAPI routers; pytest credential-free lane (no new PG module — 17A adds no durable storage).

**Spec:** [task-17a design spec](../specs/2026-11-20-task-17a-public-projections-design.md) (D1–D6 **user-approved 2026-11-20**; P1–P10). Executors read both documents; the spec is the binding authority on any conflict.

**Parent:** [Task 17A §507](2026-11-13-planning-v2-conversation-continuity-and-python-repair.md:507) + the "Public v6 payloads" section §197-208 (binding shared public-payload contract). Closed sibling: [Task 16 sub-plan](2026-11-20-task-16-successor-handoff.md) (CLOSED, docs `099a43a`; its MIN-1/MIN-2 are this plan's material, MIN-3/MIN-4 stay with Task 18).

**Status:** **CLOSED 2026-11-20** — units 17A1 `63e432e`, 17A2 `c0d40c4`, 17A3 `188b21f`, 17A4 `25e673a` (parent-mandated `feat: expose durable planning v2 public projections`), plus the plan amendment `9ec1655` (Hy4 17A2 Finding 5 — no production emitter anywhere at 17A2 close → amendment assigns REQUIRED emitters to 17A4, landed). Unit reviews all **Approved with observations** (0 fix rounds needed). Whole-subplan merge grade **READY WITH MINORS** (0 Critical/Important; 8 Minors recorded with owners in the master ledger). Credential-free lane floor **2,799 / 2 / 0**; Alembic head `planning046` (D1 honored — zero new revisions through Task 17A). BASE was code head `099a43a` (credential-free lane floor 2,784/2/0).

## Global Constraints

- BASE verified clean before each unit; credential-free lane must never regress below **2,784 / 2 / 0**; new credential-free tests only move it up; every pytest carries `--ignore=tests/integration/test_tool_admission_postgres.py`.
- Alembic: **NO new revision (D1)** — head stays `planning046` (46 revisions); `models.py` (incl. `Event` `runs/models.py:234`) byte-untouched: new event types + schema-2 payload envelopes ride the persisted `type` + `payload` JSON string.
- Legacy byte-compatibility (P5): every pre-existing schema-1 response shape, event payload byte, and v5 guard module stays green BY CONSTRUCTION; `runs/tasks/decisions.py` byte-untouched; `runs/tasks/routes.py` edited ONLY in authorized hunks (shared-projection call sites + task identity), legacy v5 route + `TaskProgressProjection` response untouched. `events/schemas.py` schema-1 classes byte-untouched — schema-2 classes are ADDED alongside.
- No new error families or codes: reuse `TaskDecisionError` codes (`policy_change_before_claim`, `scope_mismatch`, …); unknown schema_version refusals reuse existing codes. No new stop kinds, no `RETRYABLE_ERROR_CODES` changes.
- `config.py:33 planning_v2_enabled = False` untouched (tests monkeypatch only). Task 17B/18/19/20 doors untouched: no UI/web change, no bootstrap/retain/restore, no Task 19 module, no service activation.
- MIN-1 (`messaging/delivery.py:97-102`) and MIN-2 (`runs/tasks/continuation.py` `reconcile_wait_to_end`) are REQUIRED in this sub-plan (17A4): hunk-scoped edits per the spec D6 directions; the rest of BOTH files byte-identical. MIN-3/MIN-4 NOT touched here.
- PG evidence ONLY via process-env `TEST_POSTGRES_URL` (container `openship-sdd-pg` :55432, plain `docker start`; password via `docker exec … printenv POSTGRES_PASSWORD` at runtime, never echoed/committed). NEVER touch 127.0.0.1:1212. Existing PG-marked modules keep their credential-free skip behavior green.
- Private-state absence (P4) pinned on EVERY response shape incl. error bodies: grant internals beyond ids, `SessionCheckpointReceipt` rows, accepted-head trio, owner run/fence, ExecutionCursor internals, planning envelopes.
- Dispatch policy: exactly ONE subagent in flight; implementers `strata/qwen3.8-flash-next-coder-iq1_m`; reviewers (unit + fix re-reviews + merge-grade) `opencode/hy4-flash-free`.
- Commit discipline: one commit per unit, exact subject, fresh `/tmp/opencode` message file, explicit paths on add/commit (never `-A`/`-a`/amend), rayloc staged scan must pass (accept reviewed false positives into `.rayloc.yaml`, never weaken content); tree clean after each unit. No push, no merge without user consent.

## Review Focus

Input classes this surface implies that no task names directly — each pinned by a test in the owning unit:

1. Event payload vs reload summary DRIFT: schema-2 event emitted at decision time and the snapshot read later MUST carry field-for-field equal `TaskSummaryV2`/report summaries (→ 17A2/17A3).
2. PRIVATE state leaking through ANY public shape, incl. error bodies and unknown-schema refusal bodies (→ 17A1/17A4).
3. LEGACY regression: schema-1 events + v5 responses still byte-green after the schema-2 additions (→ 17A2/17A3).
4. MIN-1/MIN-2 actually landed (owed from Task 16 merge grade — must not slip silently) (→ 17A4).
5. No second gate / no re-forging: every route/event calls the shared `project_*` functions; no client-supplied schema_version path; zero new Alembic (→ all units).

---

### Task 17A1: Shared projections layer — one DB→contract function per public shape

**Files:**
- Modify: `apps/api/src/openship/runs/tasks/v6_projections.py` (ADD `project_task_summary_v2`; existing `TaskSummaryV2`/`AllowanceLine` contracts byte-untouched)
- Create: `apps/api/src/openship/runs/sessions/projections.py` (`SessionSummaryV1` frozen contract + `project_session_summary`)
- Modify: `apps/api/src/openship/execution/projections.py` (ADD `PythonReportSummaryV1` contract + `project_python_report`)
- Test: `apps/api/tests/test_planning_v2_public_api.py` (credential-free; grows through 17A2–17A4)

**Interfaces (produces for 17A2–17A4):**
- `project_task_summary_v2(db: Session, *, task_id: UUID) -> TaskSummaryV2` — projects ONLY from durable 046 records (TaskRecord/TaskRunBinding/decision ledger rows/plan+attempt counts, allowance ledger). `pending_decision_id` = the task's OPEN schema-2 decision when one exists (public id; no payload leak). Refuses (plain `LookupError`/`None` handling at call sites — no new code) for unknown task_id.
- `project_session_summary(db: Session, session: ConversationSession) -> SessionSummaryV1` — exposes `session_id`, `epoch`, status ∈ `idle|executing|waiting|blocked|archived`, nullable active `run_id`/`task_id`, safe `blocker` summary (connector blocker words already public). NEVER accepted checkpoint ids, receipt rows, owner run/fence, input frontier.
- `project_python_report(db: Session, operation) -> PythonReportSummaryV1 | None` — NULL unless the operation is a durable python report lane; fields `report_id`, `operation_id`, `status`, nullable `error_code`, `source_links`/`report_links` (already-public link refs), `verified` TRUE only from the durable verification record — a failed operation NEVER projects `verified=true`.
- `SessionSummaryV1` + `PythonReportSummaryV1` frozen Pydantic contracts (parent verbatim names), `extra="forbid"`.

- [ ] **1. RED** — credential-free: `test_run_success_does_not_imply_task_verified` (parent-verbatim name; seed a delivered-but-partial task lane: run `succeeded` yet durable verification partial → summary `disposition="partial"` on ALL projection call paths; plus a python report whose operation failed → `verified=false` even with run success); `test_private_state_absent_from_public_payload` (parent-verbatim name; assert SessionSummaryV1 dumps contain NO accepted-checkpoint/owner/fence/receipt keys, seeded lane carries all of them). Plus projection field pins against seeded 046 lanes (counts/revision/allowance lines equal durable truth; pending decision id surfaces for an OPEN decision, NULL when none).
- [ ] **2. Verify RED** credential-free (expect ImportError for `runs.sessions.projections`).
- [ ] **3. Implement** per interfaces block (read-only DB lookups via maintained accessors; frozen contracts).
- [ ] **4. Verify GREEN** credential-free + guards green BY CONSTRUCTION: `test_task_decisions_v6.py` 17/0, `test_task_run_bindings.py` 9/0, `test_python_repair_loop_v6.py` 14/0.
- [ ] **5. Commit** — subject exactly `feat: project durable task and session summaries`.

### Task 17A2: Event side — schema-2 envelopes on persisted events, decode + refusal

**Files:**
- Modify: `apps/api/src/openship/events/schemas.py` (ADD schema-2 event classes: `SessionUpdatedEvent`, `TaskContinuationRequestedEvent`, `TaskContinuedEvent`, `TaskRepairExhaustedEvent`, each `schema_version: Literal[2]` carrying the shared contract types; schema-1 classes byte-untouched)
- Modify: `apps/api/src/openship/events/service.py` (`_event_to_read` decodes payload envelope; unknown `schema_version` → coded refusal on the READ path; new emission helper so server callers append schema-2 events with the shared contract `model_dump_json`)
- Modify: `apps/api/src/openship/main.py` (ONLY if router registration for the v6 task-decision router is missing — verify; else byte-untouched)
- Modify: `apps/api/tests/test_planning_v2_public_api.py`

**Interfaces (consumes 17A1):** schema-2 event payloads carry the SAME `TaskSummaryV2`/`PythonReportSummaryV1` JSON the reload reads will produce — emission calls `project_*` at emit time; NO client path supplies schema_version (events stay server-minted; inbox/graph emission untouched except the new v6 types appended at the decision/continuation sites already writing events).

- [ ] **1. RED** — credential-free: `test_event_and_snapshot_report_match` PART 1 (parent-verbatim name; emit a schema-2 `task.continued`/operation event from a seeded lane, read it back via events read → payload fields equal what `project_*` would produce for the same durable state); schema-1 legacy event bytes decode unchanged (P5 pin); a hand-crafted persisted event with `schema_version: 3` refuses with a coded read-path refusal that leaks nothing.
- [ ] **2. Verify RED** credential-free (module above).
- [ ] **3. Implement** per interfaces block.
- [ ] **4. Verify GREEN** credential-free + guards: journeys 13/0, `test_task_wait_delivery.py` 17/0 (emission vocabulary unchanged elsewhere).
- [ ] **5. Commit** — subject exactly `feat: version durable event payloads at the envelope`.

### Task 17A3: Read side — snapshot/stream/run/operations reads share the projections

**Files:**
- Modify: `apps/api/src/openship/events/schemas.py` (SnapshotResponse/StreamResponse gain nullable `session: SessionSummaryV1 | None` + `task_summaries` keyed by task_id — additive, legacy keys byte-unchanged)
- Modify: `apps/api/src/openship/events/service.py` (snapshot/stream assembly call `project_session_summary` + `project_task_summary_v2`)
- Modify: `apps/api/src/openship/runs/schemas.py` (v6 member-run `RunResponse` gains nullable `task: TaskSummaryV2 | None`; v5 runs NULL)
- Modify: `apps/api/src/openship/runs/routes.py` (operations page items gain nullable `python_report` via `project_python_report`; run reads populate `task` for v6 member runs)
- Modify: `apps/api/tests/test_planning_v2_public_api.py`

**Interfaces (consumes 17A1/17A2):** P1 equality — event payload JSON vs read summary field-for-field EQUAL; P9 origin-run and successor-run reads carry the SAME task identity/summary; P2 parent RED name completes here (report match across emit vs reload); P10 status words pinned from durable session state (idle ≠ waiting ≠ archived; never run-liveness inference).

- [ ] **1. RED** — credential-free: complete `test_event_and_snapshot_report_match` (reload half: snapshot after the 17A2 emission equals the event payload fields for exit/error/source/report); `test_task_identity_survives_the_handoff_on_public_reads` (origin and successor run reads carry the same task_id + equal summary); session-status word pins (`idle|executing|waiting|blocked|archived` from seeded durable states incl. archived-then-read).
- [ ] **2. Verify RED** credential-free (module above).
- [ ] **3. Implement** per interfaces block.
- [ ] **4. Verify GREEN** credential-free + guards: `test_task_current_lifecycle.py` 15/0, `test_task_decisions_v6.py` 17/0, `test_task_run_bindings.py` 9/0.
- [ ] **5. Commit** — subject exactly `feat: read session and task summaries on reload surfaces`.

### Task 17A4: MIN-1 + MIN-2 + production schema-2 emitters + decision-route regression matrix — close

*(Amended 2026-11-20 per 17A2 Hy4 review Finding 5 — sub-plan-level escalation: the four schema-2
event TYPES exist as contracts after 17A2, but no production emitter existed; parent §208
"Add versioned `session.updated`, `task.continuation_requested`, `task.continued`,
`task.repair_exhausted` events" would go unmet at close. 17A4's owned files contain the maintained
v6 moments, so emitters land there.)*

**Files:**
- Modify: `apps/api/src/openship/messaging/delivery.py` (MIN-1 ONLY: task-scoped, coded decision read at :97-102 per D6; rest byte-identical)
- Modify: `apps/api/src/openship/runs/tasks/continuation.py` (MIN-2 owner guard + REQUIRED emission wiring: `task.continued` + `session.updated` appended via `append_schema2_event` on reconciler cursor-swap SUCCESS inside the swap's own transaction under the SAME authority; `task.continuation_requested` on 16A admission SUCCESS; hunks stay hunk-scoped, 16A/16C/16D semantics byte-conserved, refusal paths stay write-free — no event on refused authority)
- Modify: `apps/api/src/openship/runs/tasks/routes.py` (decision result replay uses `project_task_summary_v2`; refusal matrix 404/409/410/422 + replay-before-expiry behavior UNCHANGED — regression pins, not re-implementing)
- Modify: `apps/api/tests/test_planning_v2_public_api.py`

**Interfaces (consumes 17A1–17A3 + Task 16 surfaces):** MIN-1 shape mirrors `continuation.py:445-449` (`.all()` + multiplicity guard → `policy_change_before_claim`; no 7th code). MIN-2 mirrors `continuation.py:273-276`. P6: the v6 decision route pinned matrix (Task 15) + `TaskDecisionResultV2.task` byte-equal to the reload projection. **Emitters (parent §208):** three of the four types get production emitters at maintained sites in 17A4-owned files (above); `task.repair_exhausted` has NO maintained site in the touched files (exhaustion lives at the 16B door/allowance ledger) → recorded EXPLICITLY OPEN at close (owner: Task 18 or authorization lanes), never silently dropped. Event rows on refusal paths: ZERO (authority-before-write ordering extends to events).

- [ ] **1. RED** — credential-free: `test_delivery_hook_survives_two_schema_two_rows` (seed a task with a consumed successor decision row + an open row; delivery-hook path no longer raises `MultipleResultsFound`; genuinely ambiguous shape → `policy_change_before_claim` with NOTHING written); `test_wait_to_end_refuses_a_null_owner_authority` (owner_run_id NULL → `scope_mismatch`, zero writes — pin config/head/receipts unchanged); `test_decision_result_task_summary_matches_reload` (route replay result `task` field-equal to `project_task_summary_v2` read later) + refusal-matrix regression legs (404/409/410/422, replay-after-expiry cannot grant twice); `test_v6_moments_emit_schema2_events_on_production_paths` (drive the REAL admission/reconciler functions on a seeded lane: persisted `Event` rows for `task.continuation_requested`/`task.continued`/`session.updated` exist with `schema_version: 2` payload field-equal to `project_*` output; stale/forged-authority lanes persist ZERO event rows).
- [ ] **2. Verify RED** credential-free (module above).
- [ ] **3. Implement** MIN-1/MIN-2 + shared-projection call-site swap + emitter wiring per interfaces block.
- [ ] **4. Verify GREEN (full)** credential-free: `test_planning_v2_public_api.py` + guard set (`test_task_decisions_v6.py` 17/0, `test_task_decisions.py` v5 46/0, `test_task_continuation_decisions_models_v6.py`, `test_task_current_lifecycle.py` 15/0, `test_task_run_bindings.py` 9/0, `test_python_repair_loop_v6.py` 14/0, `test_task_allowances_v6.py` 32/0, `test_task_wait_delivery.py` 17/0, journeys 13/0) + `ruff check`/`format --check` on touched files; coordinator re-measures the canonical lane — expect 2,793 + Σ(new credential-free tests) / 2 / 0, floor recorded.
- [ ] **5. Commit** — subject exactly the parent-mandated `feat: expose durable planning v2 public projections`.

---

## Close-out (after all units accepted)

Per-unit reviews (Hy4 `opencode/hy4-flash-free`, Acceptable gate; fix rounds resume the unit implementer, re-review on Hy4) then a whole-subplan merge-grade review (Hy4). Docs close in ONE commit: sub-plan status block, parent §Task 17A strike-through + commit chain, master ledger scorecard + lane-floor + next sequence (**Task 17B** next), and the `docs/validations.md` evidence entry (shared projection layer byte-equality, schema-2 event envelopes with schema-1 bytes green, session/run reads + task identity, MIN-1/MIN-2 landed, refusal matrix green, carried OPEN after 17A: chat presentation → 17B, bootstrap/retain/restore + durable hard-cap carrier M4 + MIN-3/MIN-4 → 18, cross-run journeys → 19, service lanes → authorization).
