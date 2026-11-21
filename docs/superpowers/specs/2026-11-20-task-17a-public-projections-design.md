Type: design spec · Date: 2026-11-20 · Status: Proposed — awaiting explicit user approval before execution
Summary: Task 17A design — one shared versioned projection surface for public API events and reloads (task/session/Python-report), plus the two Task-16 merge-grade MIN pointers now required in this scope.

# Task 17A — durable planning v2 public projections

Parent: [2026-11-13 plan §Task 17A](../plans/2026-11-13-planning-v2-conversation-continuity-and-python-repair.md)
("Expose consistent public session, task and Python evidence"; the "Public v6 payloads" section is
the binding shared public-payload contract). Prior close: Task 16 CLOSED at `70bb618` (docs
`099a43a`); credential-free lane floor **2,784 / 2 / 0**; Alembic head `planning046`.

## Scope boundary (parent binding)

- CREATE `runs/sessions/projections.py`; EXTEND `runs/tasks/v6_projections.py`;
  MODIFY `events/schemas.py`, `events/service.py`, `runs/schemas.py`, `runs/routes.py`,
  `runs/tasks/routes.py`, `main.py`, `execution/projections.py`.
- Tests: `apps/api/tests/test_planning_v2_public_api.py` (new module; parent RED names
  verbatim: `test_event_and_snapshot_report_match`, `test_run_success_does_not_imply_task_verified`,
  `test_private_state_absent_from_public_payload`).
- ONE commit subject: `feat: expose durable planning v2 public projections` (per-unit commits
  per SDD carry their own subjects; the CLOSING unit uses the parent-mandated subject).
- Carried REQUIRED from the Task-16 merge grade (ledger table `Carried MIN pointers`):
  **MIN-1** (task-scoped/coded decision read in the delivery hook, `messaging/delivery.py:97-102`)
  and **MIN-2** (`owner_run_id is None → scope_mismatch` symmetry guard in `reconcile_wait_to_end`).

## Decisions (proposals — need explicit user approval)

- **D1 — zero new Alembic through Task 17A** (extends Task 16's D2a). The persisted `Event`
  model (`runs/models.py:234`) stores `type` (string) + `payload` (JSON string) — new
  `session.*`/`task.*` event types and schema-2 payload envelopes ride the existing column
  with zero storage change. Every new public shape (`TaskSummaryV2` projection,
  `SessionSummaryV1`, `PythonReportSummaryV1`) is READ-SIDE only, composed from already-durable
  records (046 records, grant ledger, operations/attempts, SessionCheckpointReceipt). Head
  stays `planning046` (46 revisions). No `models.py` byte change.
- **D2 — event envelope versioning by payload, not storage.** New v6 event types
  (`session.updated`, `task.continuation_requested`, `task.continued`,
  `task.repair_exhausted`) are emitted with `{"schema_version": 2, ...}` inside the existing
  payload JSON; existing `task.*` events GAIN the schema-2 variant carrying the SAME
  `TaskSummaryV2` the reload will produce; all pre-existing schema-1 event bytes stay
  byte-identical and readable. Read-side validation refuses unknown `schema_version` values
  (coded refusal in the decode path; no new error family). No client may supply a payload
  schema_version through any write path — events remain server-minted.
- **D3 — single shared projections module contract.** `runs/tasks/v6_projections.py` gains the
  ONE DB→contract function per public shape: `project_task_summary_v2(db, task) -> TaskSummaryV2`
  (the contract class already exists from Task 2; Task 2 explicitly deferred its database
  projection to here). `runs/sessions/projections.py` owns `project_session_summary(db, session)
  -> SessionSummaryV1` (+ session-snapshot assembly helpers). `execution/projections.py` owns
  `project_python_report(db, operation) -> PythonReportSummaryV1`. Events service, snapshot
  stream, operations page, run reads and the v6 decision-result replay ALL call these —
  routes never hand-assemble summary fields. Task 15's apply-side already returns
  `TaskDecisionResultV2.task: TaskSummaryV2`; 17A replaces any route-local assembly with the
  shared projection (byte-equality of replay vs reload is the pin).
- **D4 — `SessionSummaryV1` is a public contract, not a storage model** (name carries the
  session-summary schema version independently of schema-1 events; parent's verbatim wording
  keeps `SessionSummaryV1`). Exposes exactly: `session_id`, `epoch`,
  status ∈ `idle|executing|waiting|blocked|archived`, active `run_id`/`task_id` (nullable),
  safe `blocker` summary. NEVER: accepted checkpoint id, checkpoint receipt, owner run/fence,
  input frontier, planning envelope internals.
- **D5 — `PythonReportSummaryV1` is secret-safe and projected, not stored.** Composed from
  durable operation/attempt/failure records + report/source links already persisted:
  `report_id`, `operation_id`, `status`, `error_code` (nullable), `source_links`,
  `report_links`, `verified` flag. "Failed reports are not successful deliverables": a
  report whose operation failed NEVER projects `verified=true` (property pin). Excerpts stay
  bounded and downloads stay authorized (existing artifact auth doors unchanged).
- **D6 — MIN-1 fix direction:** the delivery-hook decision read becomes the SAME task-scoped,
  terminal-or-open-aware read shape the disposition uses (`continuation.py:445-449` pattern:
  `.all()` + multiplicity guard) and reuses the coded refusal `policy_change_before_claim`
  (existing code, no 7th code). MIN-2 fix direction is exactly the guard already shipped in
  16C's reconciler (`:273-276` shape), mirrored into `reconcile_wait_to_end`.

## Properties (binding, each pinned by a named test)

- **P1 single projection** — event payloads and snapshot/reload reads carry field-for-field
  EQUAL `TaskSummaryV2` for the same durable state; no route hand-assembles a second copy
  (grep-shape: routes call `project_*` helpers only).
- **P2 event↔snapshot report match** — parent RED name verbatim: initial emitted event and
  reloaded snapshot agree on exit/error/source/report fields for operation events
  (`python_report` summary equal on both sides).
- **P3 run success ≠ task verified** — parent RED name verbatim: a delivered-but-partial task
  stays `disposition="partial"` on every surface after run success; verified only from the
  durable verification record.
- **P4 private state absent** — parent RED name verbatim: grant ledger internals,
  `SessionCheckpointReceipt` rows, accepted-head trio, owner run/fence, execution-cursor
  internals, planning envelopes are absent from ALL public payload shapes
  (event reads, snapshots, run/task reads, decision results).
- **P5 legacy byte-compatibility** — every pre-existing schema-1 response shape and event
  payload stays byte-identical (v5 guard set green + pinned v5 response snapshots).
- **P6 decision-route refusal matrix** — 404/409/410/422 + replay-before-expiry on
  `POST /api/tasks/{task_id}/decisions` unchanged from Task 15 (regression pins; do not
  re-implement the matrix).
- **P7 MIN-1 pinned** — a task carrying both a consumed successor decision row and an open row
  no longer raises `MultipleResultsFound` in the delivery hook: deterministic task-scoped read,
  coded `policy_change_before_claim` refusal when the shape is genuinely ambiguous.
- **P8 MIN-2 pinned** — `reconcile_wait_to_end` with `session.owner_run_id is None` refuses
  `scope_mismatch` and writes NOTHING (mirrors P3-ordering: authority before any write).
- **P9 task identity on member-run projections** — origin-run and successor-run reads both
  carry the SAME task summary/identity (advances the Task-15 M5/M6 pointer at the public
  surface).
- **P10 session status words** — `idle|executing|waiting|blocked|archived` projected from
  durable session state; idle ≠ archived ≠ waiting; never inferred from run liveness alone.

## Unit decomposition (proposal — sub-plan will finalize)

- **17A1** — shared projections layer: `project_task_summary_v2` + session/report projection
  modules + contracts (no route wiring yet; pure functions pinned against seeded 046 lanes).
- **17A2** — event side: schema-2 emission + read decode/refusal (`events/schemas.py`,
  `events/service.py`, `main.py`) + P2/P5 legs.
- **17A3** — read side: snapshot/stream additions, operations-page `python_report`, run/task
  identity (`runs/schemas.py`, `runs/routes.py`, `runs/tasks/routes.py`, `events/service.py`)
  + P1/P3/P4/P9/P10 legs.
- **17A4 (closing)** — MIN-1 + MIN-2 + refusal-matrix regression + final integration legs
  (parent-mandated commit subject here).

## Review Focus

1. **Drift**: event payload vs reload summary byte-equality (P1/P2) — the highest-value check.
2. **Leaks**: P4 private-state absence across EVERY response shape (incl. error bodies).
3. **Legacy regression**: schema-1 payloads and v5 guards byte-green (P5 + the v5 route file
   untouched except authorized v6 registration hunks).
4. **MIN-1/MIN-2 actually landed** (owed from Task 16 — must not slip silently).
5. **No second gate / no re-forging**: shared projections only; no new stop kinds, no new
   error family/codes, no new Alembic (D1), no client-supplied schema_version.

## Out of scope (recorded, NOT closure)

Chat/UI presentation → Task 17B; bootstrap/retain/restore + durable hard-cap carrier (M4)
→ Task 18; cross-run multi-run journeys → Task 19; service lanes → authorization. MIN-3/MIN-4
stay owned by Task 18 per the ledger table.
