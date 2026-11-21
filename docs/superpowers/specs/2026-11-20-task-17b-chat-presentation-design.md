Type: design spec · Date: 2026-11-20 · Status: APPROVED 2026-11-20 — 17B-D1…D6 approved by user as proposed
Summary: Task 17B design — browser mirror of Task 17A's exact public payloads: safe live/reloaded task cards, session-status card, task-grouped timeline, and bound continuation controls, with hostile diagnostic text rendered as text.

# Task 17B — present durable repairs and bound continuation controls in chat

Parent: [2026-11-13 plan §Task 17B](../plans/2026-11-13-planning-v2-conversation-continuity-and-python-repair.md)
("safe live/reloaded cards and task-grouped history"). Prior close: Task 17A CLOSED at code
`25e673a` / docs `59313d7`; credential-free api lane floor **2,799 / 2 / 0**; Alembic head
`planning046`. The 17A design spec (`2026-11-20-task-17a-public-projections-design.md`) and the
maintained projection modules (`runs/tasks/v6_projections.py`, `runs/sessions/projections.py`,
`execution/projections.py`, `runs/tasks/v6_contracts.py`) are the payload AUTHORITY — this task
mirrors them, it never redefines them.

## Scope boundary (parent binding)

- **Files (parent-bound):** create `apps/web/src/components/chat/SessionStatus.vue`; modify
  `apps/web/src/types/index.ts`, `src/services/api.ts`, `src/stores/chat.ts`, `src/stores/taskProgress.ts`,
  `src/components/chat/PythonOperation.vue`, `TaskDecision.vue`, `TaskPlan.vue`, `TaskTimelineEntry.vue`, `RunCard.vue`.
- **Tests (parent-bound):** extend `tests/PythonOperation.test.ts`, `tests/TaskDecision.test.ts`,
  `tests/TaskProgressStore.test.ts`; create `tests/SessionStatus.test.ts`, `tests/PlanningV2Reload.test.ts`.
- **Interface (parent-bound):** `submitTaskDecisionV2(taskId: string, command: TaskDecisionCommandV2): Promise<TaskDecisionResultV2>`
  preserves the request ID on retry. Use Task 17A's EXACT payloads; group the timeline by task ID;
  preserve constituent run audit cards. Commit subject: `feat: present durable repairs and continuation controls`.
- **Web-only task.** No api-lane file is touched; the credential-free api lane stays ≥ 2,799/2/0
  untouched (measured at unit heads); Alembic head stays `planning046`; `planning_v2_enabled` stays `False`.
- **Gates (web lane):** `pnpm test:run -- tests/<names>` for per-unit RED/GREEN; full close requires
  `pnpm typecheck`, `pnpm test:run` (whole web suite), `pnpm build` — all GREEN.

## Decisions (proposals — need explicit user approval)

- **17B-D1 — the wire mirror is field-for-field against the 17A contracts.** `src/types/index.ts`
  gains TypeScript mirrors of exactly the maintained pydantic shapes, snake_case wire names,
  `schema_version` Literal discriminators, UUIDs as `string`, tuples as arrays:
  `TaskSummaryV2` (`task_id`, `origin_run_id`, `current_run_id`, `plan_revision ≥ 1`,
  `disposition: pending|verified|partial|blocked|stopped`, `step_count`, `attempt_count`, `cycle_count`,
  `source_links`, `report_links`, `verified_outputs`, `allowance_lines` (`dimension`, `consumed`, `reserved`,
  `effective_limit`, `hard_cap`), `pending_decision_id`), `PythonReportSummaryV1` (`report_id?`, `operation_id`,
  `status`, `error_code?`, `source_links`, `report_links`, `verified`), `SessionSummaryV1` (`session_id`, `epoch`,
  `status` words `idle|executing|waiting|blocked|archived`, `run_id?`, `task_id?`, plus `blocker?`
  carrying `SessionBlockerSummary` fields),
  `TaskDecisionCommandV2` (all twelve
  actions incl. `continue_execution`, `authorize_repair_cycle`, `continue_and_repair`,
  `provide_guidance`; text only for `answer`/`provide_guidance`), `TaskDecisionResultV2`
  (`resuming_run_id?`, `grant_id?`, `allowance_revision`, `task: TaskSummaryV2`). The mirror is a
  TYPE contract, never a serializer; legacy schema-1 `TaskSummary` stays byte-identical so legacy
  cards keep rendering.
- **17B-D2 — one v6 door on the client, mirroring the maintained route.** `services/api.ts` gains
  `taskDecisionV2Api.submit(taskId, command)` posting `/api/tasks/${taskId}/decisions` (the route
  17A registered at `runs/tasks/routes.py:139`) with the `TaskDecisionCommandV2Body` shape and
  response typed `TaskDecisionResultV2`; the parent interface `submitTaskDecisionV2` wraps it and,
  on network retry of the same logical decision, re-sends the SAME `client_request_id`/`request_id`
  (never mints a second request identity) and keeps composer FIFO submission order. The legacy
  `taskDecisionApi.submit` stays for legacy cards.
- **17B-D3 — the store fold gains a schema_version branch, not a second authority.**
  `stores/taskProgress.ts` folds schema-2 `task.*` event payloads and the reload snapshot into a new
  frozen `TaskCardStateV2` (its `progress` IS a `TaskSummaryV2`) alongside legacy `TaskCardState`;
  snapshot remains authoritative over the fold (reload lands without old SSE history).
  `stores/chat.ts` groups timeline entries by `task_id` (task-grouped history) while every
  constituent run audit card (`RunCard`) stays inside its group — grouping is presentation, audit
  cards keep their own run identity.
- **17B-D4 — status words are read from records, never inferred from delivery.** New
  `SessionStatus.vue` renders exactly one of `idle / executing / waiting / blocked / archived` from
  `SessionSummaryV1.status` — an idle session is NOT a completed conversation and renders no
  completion affordance. Task-card presentation distinguishes `running / repairing / waiting /
  verified / partial / stopped` from the durable fields alone (`cycle_count` > 0 with non-terminal
  disposition ⇒ repairing; `pending_decision_id` ⇒ waiting) and a succeeded run NEVER upgrades a
  `partial` task display — mirror of 17A's "run success ≠ verified task".
- **17B-D5 — grants, allowance lines and the hard cap render from the projection, and bound
  continuation controls bind to it.** `TaskDecision.vue` labels attempts as "attempt N of M" from
  `attempt_count`/`allowance_lines`; displays BOTH grant types the ledger carries (continuation
  grant and repair-cycle grant) with their dimensions; and disables `continue_execution`,
  `authorize_repair_cycle` and `continue_and_repair` whenever any dimension is at its cap
  (`consumed + reserved >= hard_cap`) — a disabled control says why, in words from the records.
  Hard-cap truth remains the backend's (M4 carrier stays 17A-7/Task 18 material); the client only
  mirrors what the payload carries.
- **17B-D6 — diagnostics render as text, and failed evidence is never an affordance.** Every
  diagnostic, `error_code`, source/report label and blocker reason crosses into the DOM through
  text interpolation only (no `v-html` on any projection path), so a durable hostile literal
  `<img onerror=alert(1) on src=x>` displays as literal text with zero generated elements
  (rayloc-scanable pin in `PythonOperation.test.ts`/`SessionStatus.test.ts`). `verified: false`
  on `PythonReportSummaryV1` ⇒ no download affordance for that source/report link; the failed
  report card shows `error_code` words instead.

## Properties (binding, each pinned by a named test)

- **P1 attempt label** — "attempt 2 of 3" rendered from `attempt_count` + allowance effective
  limit, not UI bookkeeping (`TaskProgressStore.test.ts` + `TaskDecision.test.ts` legs).
- **P2 failed downloads refused** — failed source/report links carry no download affordance
  (`PythonOperation.test.ts`).
- **P3 both grant types displayed** — continuation and repair grants both shown with dimensions
  (`TaskDecision.test.ts`).
- **P4 hard-cap continuation disabled** — capped dimension disables all three continuation actions
  with reason words (`TaskDecision.test.ts`).
- **P5 partial retained after run delivery** — successful successor delivery never flips a
  `partial` task display or card to verified (`TaskProgressStore.test.ts` reload leg + `RunCard.test` guard).
- **P6 hostile text inert** — literal `<img onerror=...>` from durable diagnostics shows as text,
  no element generated, no HTML parsing (`SessionStatus.test.ts`, `PythonOperation.test.ts`).
- **P7 reload without old events** — `PlanningV2Reload.test.ts`: snapshot-only replay reconstructs
  task summary, pending decision, source/report state and session card; equal to the live fold.
- **P8 session status words** — `idle` ≠ completed; `waiting` shows the blocker summary in
  already-public words; unknown status words fail closed (no rendered guess) (`SessionStatus.test.ts`).
- **P9 no authority leakage** — checkpoint/owner/fence and grant-ledger internals stay absent
  from every card type (extends 17A P4 to the browser surface).

## Unit decomposition (proposal — sub-plan will finalize)

1. **17B1 wire mirror + single door** — `src/types/index.ts`, `src/services/api.ts`; gate:
   `pnpm typecheck` GREEN + existing web tests still GREEN (types are additive).
2. **17B2 store fold + grouping** — `stores/taskProgress.ts`, `stores/chat.ts`; RED/GREEN on
   `TaskProgressStore.test.ts` + `PlanningV2Reload.test.ts` legs.
3. **17B3 presentation** — `SessionStatus.vue` (new) + `PythonOperation.vue`, `TaskDecision.vue`,
   `TaskPlan.vue`, `TaskTimelineEntry.vue`, `RunCard.vue`; RED/GREEN on
   `SessionStatus.test.ts`, `PythonOperation.test.ts`, `TaskDecision.test.ts`.
4. **17B4 web-lane close** — full `pnpm typecheck`, whole `pnpm test:run`, `pnpm build` GREEN;
   api lane re-measured ≥ 2,799/2/0 untouched; credential grep zero.

## Review focus

Hostile-text/XSS handling (P6), authority leakage onto the browser (P9), reload equality (P7),
display never implying backend authority (P5), legacy card preservation, FIFO retry identity
(P/D2).

## Out of scope (recorded, NOT closure)

- Playwright e2e journeys — Task 19's journey lane (MIN-4 pointer stays exactly there).
- `task.repair_exhausted` and 17A-1…17A-7 residuals — unchanged, Task 18-owned.
- New session-fetch routes: `SessionSummaryV1` arrives via the existing conversation snapshot
  response; no new HTTP surface is opened here.
- Composer FIFO mechanics beyond the retry-ID preservation — untouched.
