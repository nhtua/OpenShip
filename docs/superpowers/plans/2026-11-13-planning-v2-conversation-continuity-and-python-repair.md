# Planning V2 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Keep one durable conversation across bounded executions, and execute, diagnose, repair and independently validate Python work without losing context, evidence or authorization boundaries.

**Architecture:** Introduce chat graph v6 over a conversation-owned session and the existing run, inbox, operation, transcript and artifact ledgers. A guarded maintained PostgreSQL saver serializes checkpoint writes with live ownership checks; task-owned accounting and decisions permit explicit cross-run continuation. Fixed graph nodes consume committed evidence and versioned source, never model-authored execution authority.

**Tech Stack:** Python, FastAPI, SQLAlchemy, Alembic, Pydantic, psycopg, LangGraph/PostgresSaver, existing NATS JetStream/outbox, Vue 3, TypeScript, Vitest and Playwright.

**Spec:** [Planning V2 — Conversation Continuity and Python Self-Repair](../specs/2026-11-13-planning-v2-conversation-continuity-and-python-repair-design.md).

## Global Constraints

- Written spec and starting allowances were approved by the user on 2026-11-13. The user reviewed this implementation plan and selected **subagent-driven execution** on 2026-11-13, with GPT-6 Luna as the implementation model and Beam Free as the review model. That authorizes the tasks below inside this worktree only; it does not authorize push, merge, production migration or paid/live calls.
- This is a Phase 7A follow-up. Phase 7B stays paused until implementation, verification and user acceptance.
- Base task allowances: **32 plan steps, 64 tool calls, 128 model turns, 256 generation attempts, 48,000 output-token reservations**; active-time base comes from admitted settings.
- Cumulative renewable limits are `base × (1 + approved_continuations)`. Usage/reservations never reset. General Continue does not grant repair attempts.
- Per-request output limit remains **4,000**; operator/provider absolute token, cost, time, context, policy and authority controls are not renewable.
- Default repair cycle: **three total automatic execution attempts**, initial plus two corrected attempts. Decision expiry default: **24 hours**.
- Diagnostics: **256 KiB maximum combined stdout/stderr**; use pinned Rayloc redaction as best effort before retention/publication. If redaction fails or bounded processing cannot complete, discard diagnostics and mark them unavailable while preserving process completion facts. This does not guarantee detection of every credential. Failed model envelope **at most 16 KiB**, including references.
- One fixed v6 topology and root namespace `""`; opaque session UUID is the stable thread ID. Epoch, run and fence are not per-turn namespaces.
- Target one current implementation. Per the user's 2026-11-14 correction, there is no backward-compatibility requirement for v1–v5 graphs, APIs, decoders, snapshots or limits. Reuse working code; refactor or replace incompatible code rather than maintaining parallel legacy paths. Current authorization, evidence integrity, replay and execution bounds remain required. Do not delete databases or unrelated work without authorization.
- Retain full admitted context without compaction, summaries, last-N windows or silent clipping. Context overflow persists input and blocks dispatch.
- Reuse the existing inbox, queue, gateway and artifact storage. No second scheduler, tool-outcome ledger or checkpoint engine.
- No generated validator code, shell authority, dependency installation, new sandbox network/credential authority, active-task steering, dynamic nodes, saved-workflow redesign or product-level parallel agents.
- Work in the existing isolated feature worktree. No push, merge, stack recreation, production migration or paid/live calls without separate authorization.
- Every implementation task follows RED → minimal implementation → GREEN → reviewable local commit. Use scanned file-based commit messages under `/tmp/`; never inline `git commit -m`.
- Update this plan's task-local progress with exact commands/results and remaining gates. An unchecked service qualification must never be presented as passed because fixture tests passed.

## Review Focus

- Reused provider call IDs across two runs must not pair a new result with an old call; provider-private state must not cross incompatible bindings — Tasks 3 and 6.
- A lease expires during a saver transaction, before takeover: both checkpoint write paths must roll back, including blobs and accepted-head metadata — Task 4.
- UTF-8/ANSI/secret patterns split across stream frames or capture boundaries must not leak or turn a known nonzero exit into uncertainty — Task 9.
- A continuation is double-clicked while policy narrows or the plan changes: create at most one eligible successor/grant, never resurrect the origin — Tasks 15 and 16.
- A retained filename now has missing bytes, or two tasks use the same display name: bind exact identity/digest, block honestly, and retain the rest of the session — Tasks 8 and 18.

---

## Status and execution order

**2026-12-01 deliverable scope handoff:** Active execution for v6 conversation
continuity is narrowed to 1 conversation = 1 extending `run_id`, anytime
reasoning/planning, full run-scoped context, and all 4 sandbox profiles in
[2026-12-01-v6-deliverable-continuity-plan.md](2026-12-01-v6-deliverable-continuity-plan.md)
(spec: [2026-12-01-v6-deliverable-continuity-scope-design.md](../specs/2026-12-01-v6-deliverable-continuity-scope-design.md)).
Deferred hardening, multi-run grant accounting, legacy deletion, and live
qualification items are tracked in
[2026-12-01-v6-post-mvp-hardening-backlog.md](2026-12-01-v6-post-mvp-hardening-backlog.md).

**Implementation in progress:** the allowance foundation and planning044 compatibility migration exist, but Task 12 remains open pending safe production active-time accounting and dispatch/usage integration. The v6 feature gate remains disabled; no production/service qualification or live acceptance is claimed.

**2026-11-17 evidence-chain sub-plan:** Tasks 9–11 landed reviewed foundations but none has
production callers; the [evidence-chain sub-plan](2026-11-17-evidence-chain-python-failure-journey.md)
(CLOSED 2026-11-18 at `76c7c96`: units E1–E4 accepted, Checkpoint C qualified credential-free,
integrated-PostgreSQL journey recorded as carried open gate) wires typed reports, pre-dispatch
source capture and durable publication/replay. Parent Tasks 9–11 integration work is now
closed at this scope; Task 12/13/14 gates remain open.

**2026-11-18 accounting sub-plan:** the [Task 12 accounting and settlement sub-plan](2026-11-18-task-12-accounting-and-settlement.md)
CLOSED 2026-11-18 at `c511b06` (units 12A–12D accepted; merge-grade subplan review READY TO MERGE):
production charge-before-dispatch/settle-once wiring, crash-charge-once interval recovery,
monotonic DB-clock active-time admission and the credential-free acceptance journey (bounded
repair retry preserved as the Task 14 precondition) now qualify parent Task 12 at this scope.
Carried open gates, not closure: integrated-PostgreSQL Checkpoint-C journey; two pre-existing
PG fixture failures (planning044 seed graph + new_fence seed, owned by earlier v6-allowance
work); gateway-node settlement move owed to Task 14/15; continuation grants (Tasks 15–16)
remain out of scope. Task 14 becomes unblocked; Task 13/14 gates remain open.
Blocker ordering is tracked in-tree in the [master-plan blocker ledger](2026-11-18-master-plan-blocker-ledger.md).

**2026-11-18 verification-gating sub-plan:** the [Task 13 verification-gating sub-plan](2026-11-18-task-13-verification-gating.md)
CLOSED 2026-11-19 at `52a6739` (units 13A–13D accepted; whole-subplan merge-grade review READY TO MERGE,
0 Critical/Important): independent goal-check recomputation now beats model-claimed values, `verify_step_v6 →
VerificationReportV2` binds ONLY published blocker-1 artifacts with byte-snapshot revalidation, skipped/failed
dependencies and failure diagnostics never supply verified input, and task completion on the v6 graph is gated
on all-required-criteria-passed plus verified dependency paths with honest named-criterion blockers — parent
Task 13 is now qualified at this scope. Carried open gates, not closure: the durable v6 completion write is
ABSENT by design (owner Task 14/15; v6 tasks stay `verification_pending` until it lands); verify-node-local
session re-check; rev-2 fixture-seeded plan record; semantic judging needs a reviewed method (Blocker 5);
integrated-PG Checkpoint-C journey. Task 14 (repair loop) is the remaining prereq consumer — next blocker.

**2026-11-19 repair-loop sub-plan:** the [Task 14 repair-loop sub-plan](2026-11-19-task-14-repair-loop.md) CLOSED 2026-11-19 at `60a56c0`
(units 14A `09c3c2e`–14D accepted; whole-subplan merge-grade review READY WITH MINORS, 0 Critical/Important, no fix wave):
a settled failure now re-dispatches the SAME logical step under a FRESH assessment read from PUBLISHED row digests (never model claims),
bounded by `planning_v2_total_attempts_per_cycle` AND every allowance with honest dimension-named stops on two matching fingerprints
(`repeated_failure_pair`) or cycle exhaustion (`cycle_attempts_exhausted`), retained-error publication with zero fresh generation,
no stale-evidence reuse across source revisions, and the durable v6 `completed` write — previously ABSENT by design in blocker 3 —
landing at the verify edge gated on `completion_stop_v6` may-complete plus the gateway settlement move; parent Task 14 is now
qualified at this scope and Checkpoint D is qualified credential-free. Carried open gates, not closure: the graph-level two-matching-fingerprint
exercise (no authorized-reuse capture path exists; `source_versions.py` refusal + v1-only parse intact) → Task 15; which ceiling binds
first under default `LoopLimits` in a real deployment → Task 19 integrated lane. Continuation grants (Tasks 15–16) remain out of scope.
**Blocker 5 (Checkpoints B/C closure + the Tasks 1–14 integration buffer) — CLOSED 2026-11-19** — [blocker 5 sub-plan](2026-11-19-blocker-5-integrated-qualification-and-checkpoints.md) (units 5A–5E: 5A `2e45d09`+`d3e6ea3`, 5B `f7410e4`+`c4daa2f`, 5C `8972c1d`, 5D `0c36e71`, 5E docs close; whole-subplan merge-grade **READY WITH MINORS**, 0 Critical, one Important = a credential-wording fix inside the evidence record itself, applied pre-commit). Credential-free lane at final head **2,740/2/0**; Checkpoint B and both Checkpoint C legs closed as **evidence gates for Tasks 7/11**; ceiling-binding observation recorded; fingerprint gate, cycle-grant authority, public-snapshot projections, cross-run journeys and service lanes carried OPEN. **NEXT: parent Task 15** (046 decision owed first). **Parent Task 19 is deliberately NOT part of it:** its header says `Dependencies: 1–18`, and Tasks 15–18 are absent, so qualifying it now would mean stubbing the doors it exists to qualify. Sequence after blocker 5: Task 15 → 16 → 17A/17B → 18 → Task 19 → Task 20.

**2026-11-14 scope clarification:** reuse v5 planning/execution/backend verification,
not a replacement v6 planner/validator. Add continuity, Python diagnostics/repair
and an output-reading satisfaction check. See the
[scope addendum](../specs/2026-11-14-agent-v6-reuse-v5-scope-addendum.md)
and [Task 8 completion sub-plan](2026-11-14-task-8-v5-reuse-and-input-staging.md)
(draft for review). “One run per conversation” versus one persistent thread over
bounded run records remains an explicit lifecycle clarification; no silent
terminal-run reopening is assumed.

**No legacy-compatibility obligation:** The user subsequently authorized
replacement/rewrite of existing behavior to meet the current plan because
there are no prior deployed users. This supersedes legacy-preservation wording
in the older task text below. Historical-version compatibility tests are not
release gates; current behavior and security tests are. No parallel adapter
layer is required solely to preserve old versions.

The subsystems form one acceptance journey rather than independent deliverables: continuity must survive the same repair/continuation/reload path. Keep one plan, with independently reviewable tasks and staged gates:

```text
1 session identity → 2 task identity → 3 state/transcript → 4 guarded saver
→ 5 admission/ownership → 6 chat continuity → 7 replay → 8 exact artifact bindings
→ 9 diagnostics → 10 source lineage → 11 failed publication
→ 12 task accounting → 13 verification → 14 repair loop
→ 15 task decisions → 16 successor handoff → 17 public API/UI
→ 18 cutover/retention/restore → 19 integrated qualification → 20 live acceptance
```

Do not enable shared-thread admission after only the chat slice works. The production feature gate remains disabled through Tasks 1–19. Tasks 9–11 may be prepared after their prerequisites, but migrations and shared interfaces remain sequential; this document does not select parallel execution.

### File ownership map

Paths below are under `apps/api/src/openship/` unless prefixed otherwise. New directories have ordinary `__init__.py` files, not an extension/plugin framework.

| Unit | New focused files | Existing integration points | Owner |
| --- | --- | --- | --- |
| Session records/ownership | `runs/sessions/models.py`, `contracts.py`, `ownership.py`, `admission.py` | `runs/models.py`, `queue.py`, `service.py`, inbox | 1, 5 |
| Continuing context | `runs/sessions/state.py`, `history.py`, `context.py` | `runs/transcript.py`, provider contracts | 3, 6 |
| Guarded checkpoints | `runs/sessions/checkpointer.py` | `runs/checkpoints.py`, worker lifecycle | 4 |
| v6 execution | `runs/conversation_graph.py`, `runs/sessions/runtime.py`, `stages.py`, `reconcile.py` | dispatch, worker, model runner, publication | 6, 7, 14, 16 |
| Task extensions | `runs/tasks/v6_contracts.py`, `v6_state.py`, `allowances.py`, `v6_clock.py`, `repair.py`, `continuation.py`, `v6_decisions.py`, `v6_projections.py` | task models, routes, inference, budget | 2, 12–16 |
| Input authority | `runs/tasks/inputs.py` | `execution/admission.py`, workspace reads | 8 |
| Python evidence | `sandboxes/reports.py`, `diagnostics.py`, `source_versions.py`; `execution/python_publication.py` | client, Python tool, gateway, definitions, projections | 9–11 |
| Goal validation | `runs/tasks/checks.py`, `v6_verification.py` | outputs, task inference/state | 13 |
| Public presentation | `runs/sessions/projections.py`; `apps/web/src/components/chat/SessionStatus.vue` | event schemas/service, run/task projections, web types/stores/cards | 17 |
| Lifecycle/cutover | `runs/sessions/bootstrap.py`, `restore.py` | retention, chat/project archive/delete, run admission | 18 |
| Qualification | exact test files in tasks below; `docs/operations/planning-v2.md` | `docs/validations.md`, roadmap | 19–20 |

Refactor or rewrite `runs/task_graph.py` and its dependencies as needed for the
current conversation/task flow. Reuse working planning/execution/verification
algorithms; historical transitions need not remain supported. Avoid a second
planner or parallel compatibility framework when a direct replacement suffices.

### Additive migration sequence

The sequence was planned from `inbox038`; the current implementation head is `planning045`. Revisions 039–045 are present in this branch; future migration work begins at planning046. If the base moves, re-number only new files and update this table.

| File under `apps/api/alembic/versions/` | Revision / parent | Contents |
| --- | --- | --- |
| `039_conversation_sessions.py` | `planning039` / `inbox038` | Session, accepted-checkpoint receipts, stable conversation-entry ordering and committed-stage index; nullable run session reference. |
| `040_task_run_bindings.py` | `planning040` / `planning039` | v6 task/run membership, exact task input bindings, repair-cycle records, version-aware task/attempt constraints, task-owned revision uniqueness and dispositions. |
| `041_python_source_lineage.py` | `planning041` / `planning040` | Source series/versions, attempt source binding, diagnostic report reference/digest on operations. |
| `042_harden_python_source_lineage.py` | `planning042` / `planning041` | Normalized immutable series mapping, ready-reference and parent-scope enforcement. |
| `043_task_allowances.py` | `planning043` / `planning042` | Pinned task base, allowance revisions, grants, idempotent reservation indexes and active intervals. |
| `044_task_allowance_clock_ownership.py` | `planning044` / `planning043` | Forward compatibility for committed planning043 variants; fenced clock ownership and run-scoped reservation identity. Refuses legacy rows whose owner provenance cannot be established. |
| `045_task_input_authority.py` | `planning045` / `planning044` | Exact current plan and session identity pins for task input bindings; preserves incomplete legacy rows without granting authority. |
| `046_task_continuation_decisions.py` | `planning046` / `planning045` | Versioned task-owned decisions/commands, origin/resuming run association and successor intent uniqueness. |

Migrations add nullable/versioned fields without manufacturing v6 sessions or rewriting old snapshots. Widen CHECKs only conditionally for v6, preserving legacy attempt 1–3 semantics. Downgrade refuses when it would discard v6 data. Test fresh installation and populated upgrade from `inbox038` on SQLite and real PostgreSQL.

### Contract ownership and accounting vocabulary

Define these names once and import them; do not invent a second shape in downstream tasks:

- `runs/sessions/contracts.py` owns `SessionIdentity`, `SessionOwner` and `SessionConsistencyReport(consistent: bool, blockers: tuple[str, ...])`.
- `runs/sessions/state.py` owns `EntryProvenance(kind: Literal["message","transcript","operation","historical"], record_id: UUID, run_id: UUID | None, operation_id: UUID | None)`, `ConversationEntry`, `ConversationState` and `ExecutionCursor(run_id: UUID, task_id: UUID | None, stage: str, stage_key: str | None, decision_id: UUID | None)`. The graph may use a reducer-annotated TypedDict carrier, but validates strict data models at persistence boundaries.
- `runs/sessions/stages.py` owns `StageKey` and `StageResult(key: StageKey, response_ref: UUID, transcript_refs: tuple[UUID, ...], result_json: str | None)`. Migration 039's `SessionStageRecord` is an idempotent index to committed results, not another physical-attempt ledger.
- `runs/tasks/v6_contracts.py` owns `ExecutionConfigV6`, `TaskPlanV2`, `TaskStepV2`, `TaskAttemptV2`, `TaskProgressV2`, `VerificationReportV2`, decision command/request/result types and typed criterion definitions. Task 2 defines criterion contracts; Task 13 implements their evaluation, avoiding an import of a nonexistent later type. `TaskProgressV2` retains task identity, revision, step/attempt/cycle/evidence refs, verified/skipped sets and pending decision without inherited v5 collection ceilings.
- `runs/tasks/allowances.py` owns `WorkCharge(steps: int, tool_calls: int, model_turns: int, generation_attempts: int, output_tokens: int, active_ms: int)` with nonnegative fields, `WorkReservation(id: UUID, key: str, charge: WorkCharge)`, and `AllowanceAdmission(kind: Literal["allowed","episode","task","hard"], limiting_dimensions: tuple[str, ...])`, plus base/snapshot contracts described in Task 12.
- `runs/tasks/checks.py` owns `VerificationEvidence` (authorized exact input/output refs and bounded decoded data) and `CriterionResult(criterion_id: str, verdict: Literal["passed","failed","needs_input"], evidence_refs: tuple[str, ...], reason: str)`. `repair.py` owns `SettledFailure` (attempt and immutable source/input/report/check refs) and `RepairDisposition` (`repair|revise|needs_input|repair_exhausted|allowance_wait|blocked|uncertain`, step and evidence binding).
- `runs/tasks/v6_projections.py` owns `TaskSummaryV2`; `runs/sessions/projections.py` owns `SessionSummaryV1`; `sandboxes/reports.py` owns `PythonExecutionReportV1`, `PythonProcessObservationV1` and `PythonReportSummaryV1`. A report for ordinary/manual Python work may have null task/plan/step fields; a v6 task report requires every task binding and attempt identity.

Persist allowance counters with wide integer storage and validate multiplication/overflow before grants; never wrap a limit. Plan structure is checked against the effective granted step allowance at admission, not a permanent Pydantic maximum of 32. A new stable logical step consumes one step; editing its plan revision does not consume another, and a new execution attempt still consumes tool/time/generation resources. Pending reservations count toward admission even when observed usage is absent.

## Transaction and API decisions shared by the tasks

### Saver integration (Task 4 is a rollout blocker)

The inspected lock set is LangGraph **1.2.12**, checkpoint **4.2.0**, checkpoint-postgres **3.1.2**, psycopg **3.3.6** (`apps/api/uv.lock`). No dependency upgrade is assumed.

Implement `GuardedPostgresSaver` as a narrow `PostgresSaver` subclass retaining its serializer, SQL, blobs and pending-write codecs. Its cursor integration must:

1. Own a dedicated psycopg autocommit connection per execution adapter and an adapter `RLock`. For each saver call, enter one short explicit `conn.transaction()`. Do not use the upstream pipeline branch: the locked `_cursor(pipeline=True)` can flush separately, and the guard/head update must share the outer transaction.
2. Override `put` and `put_writes` with the locked upstream signatures. Under the adapter lock, attach a runtime-only write intent, then call the maintained superclass implementation. Override `_cursor` to provide the transaction's cursor rather than opening another connection or transaction. Reject an unguarded write intent.
3. In that transaction, lock **project → conversation → session → run → run-job** in the same order used by all v6 claim/cancel/archive paths. Compare session ID/epoch, owner run/fence, graph version, current run/job fence, executable status, cancellation, scope eligibility and live database lease. Use database `clock_timestamp()` for lease checks, including a check after SQL writes before transaction exit.
4. For `put`, require its parent to equal the accepted head, or allow an exact idempotent receipt replay with the same payload digest. Write checkpoint/blobs through superclass methods and update accepted-head/receipt metadata before commit. Conflicting payload or parent rolls everything back.
5. For `put_writes`, require its target to be the accepted checkpoint for that execution boundary. Persist a receipt for checkpoint/task-path/task-ID/write identity and digest in the same transaction. Exact replay is a no-op; conflicting or foreign writes fail. Qualification must exercise the actual graph's pending-write ordering, not just direct saver calls.
6. `get_tuple` for execution resolves only the accepted head using the maintained loader on the same guarded read transaction. Do not choose greatest checkpoint ID, parse checkpoint blobs in application SQL, or expose historical replay as execution. Legitimate pending writes accepted before an owner transfer remain resumable; a stale owner's later writes cannot enter them.
7. Disable graph/admin state mutation APIs through this adapter; maintenance setup/deletion uses a separate explicitly authorized lifecycle path. Setup runs as an install step, not once per request. Fail readiness closed if schema, saver or locked signatures are incompatible.

No lock spans model calls, artifact byte I/O, sandbox I/O or human waits. Checkpoint/app/model/broker commits remain separate; receipts and ledgers reconcile the gaps. If the locked saver cannot satisfy the real graph ordering/transaction tests, stop rollout and revise this integration, not fencing or uncertainty guarantees.

Preserve these upstream method signatures; the guard is runtime-injected, not a new serialized config field:

```python
def put(self, config: RunnableConfig, checkpoint: Checkpoint,
        metadata: CheckpointMetadata, new_versions: ChannelVersions) -> RunnableConfig: ...
def put_writes(self, config: RunnableConfig, writes: Sequence[tuple[str, Any]],
               task_id: str, task_path: str = "") -> None: ...
def get_tuple(self, config: RunnableConfig) -> CheckpointTuple | None: ...
```

### Public v6 payloads (Task 17; server decisions in Task 15)

- Existing inbox message submission and its FIFO contract remain the only composer path; no client-supplied graph update, checkpoint ID, `goto` or raw `Command`.
- Keep `POST /api/runs/{run_id}/task-decisions` and schema 1 responses for legacy v5. Add `POST /api/tasks/{task_id}/decisions` for v6; the URL and principal must match every persisted binding.
- `TaskDecisionCommandV2` has `schema_version=2`, `client_request_id`, `request_id`, `session_id`, `epoch`, `task_id`, `originating_run_id`, `plan_revision`, `expected_digest`, `allowance_revision`, `action`, and optional `answer`. UUIDs parse explicitly at the HTTP boundary; internal contracts remain strict/frozen.
- Actions: existing `confirm|reject|answer|resume_configuration|abort|repeat_step|continue_next`, plus `continue_execution|authorize_repair_cycle|continue_and_repair|stop_task|provide_guidance`. Only `answer` and `provide_guidance` carry text. No numeric client field can grant arbitrary extra allowance.
- New request kinds: `execution_continuation|repair_cycle|combined_continuation`; other v6 request kinds preserve their existing meaning. Request digest covers session/epoch/task/origin, revision, evidence, usage/reservations, limiting dimensions, proposed exact grants, hard caps and expiry.
- `TaskDecisionResultV2`: `schema_version=2`, `request_id`, `task_id`, `originating_run_id`, nullable `resuming_run_id`, nullable `grant_id`, `allowance_revision`, and `task: TaskSummaryV2`. Replay returns the committed result.
- Existing operation reads/snapshots add nullable `python_report: PythonReportSummaryV1`; legacy `result`/`error` semantics stay readable. Failed reports are not successful deliverables.
- Conversation snapshots add nullable `session: SessionSummaryV1` and task summaries keyed by task ID, not only run ID. `SessionSummaryV1` exposes ID/epoch, `idle|executing|waiting|blocked|archived`, active run/task and safe blocker; never accepted checkpoint IDs or owner secrets.
- `TaskSummaryV2` includes task/origin/current-run IDs, plan revision, disposition, step attempt/cycle counts, source/report links, verified outputs, usage/base/effective allowances, hard caps and pending decision. Complete attempt history remains in task/operation reads; never clip persisted context to fit a card.
- Add versioned `session.updated`, `task.continuation_requested`, `task.continued`, `task.repair_exhausted` events. Existing `task.*` events accept schema 2 with the same `TaskSummaryV2` used on reload. Existing operation events carry the same report summary as GET.
- Expected refusals: 404 for foreign scope, 409 for stale/conflicting/superseded/incompatible decisions, 410 for expired requests, 422 for malformed payload. Idempotent retries are checked against the original command/result before expiry/current-state validation, after authorization; a resolved command can replay after expiry but cannot grant again.

## Tasks

### Task 1: Persist session identity and safe retention ownership

**Dependencies:** None. **Deliverable:** additive session records with legacy-safe reads; v6 remains disabled.

**Files:** Create migration 039, `runs/sessions/__init__.py`, `models.py`, `contracts.py`; modify `runs/models.py`, `events/retention.py`, model registration in `apps/api/alembic/env.py`; test `apps/api/tests/test_conversation_session_models.py`.

**Interfaces:** `SessionIdentity(session_id: UUID, conversation_id: UUID, project_id: UUID, epoch: int, graph_version: Literal[6], state_version: Literal[1])`; `ConversationSession` stores unique conversation/current lineage, stable thread UUID, accepted head, input frontier, status and nullable owner run/fence. `SessionCheckpointReceipt` indexes accepted parent/checkpoint and write digests; `SessionEntry` indexes stable ID/order/provenance only, not another message/tool payload. `SessionStageRecord` reserves unique stage-key/digest/result references for Task 7.

- [ ] **1. RED tests:** `test_session_is_not_run_identity` asserts two runs reference one session and distinct fences do not change its thread; `test_session_cleanup_does_not_delete_thread` asserts terminal-run cleanup never calls `delete_thread` for a session reference; `test_upgrade_preserves_legacy_rows` asserts old run snapshot bytes remain identical.
- [ ] **2. Verify RED:** from `apps/api`, `uv run pytest -q tests/test_conversation_session_models.py`; expect missing schema/model or retention-protection failures.
- [ ] **3. Implement:** migration/model fields, indexes and strict identity types; add the retention exclusion immediately, including prevention of run/transcript deletion that would cascade required session evidence. Include database/model metadata registration. No session creation during migration.
- [ ] **4. Verify GREEN:** repeat focused tests; `uv run ruff check src/openship/runs/sessions src/openship/runs/models.py src/openship/events/retention.py tests/test_conversation_session_models.py`.
- [ ] **5. Commit:** reviewed, scanned file-based subject `feat: persist conversation session identity`.

### Task 2: Make v6 tasks span runs without changing v5 contracts

**Dependencies:** 1. **Deliverable:** versioned task contracts and durable task/run lookup.

**Files:** Create migration 040, `runs/tasks/v6_contracts.py`, `v6_state.py`, contract-only `v6_projections.py`; modify task models and `capabilities/contracts.py` version decoder; test `apps/api/tests/test_task_v6_contracts.py`, `test_task_run_bindings.py`.

**Interfaces:** `ExecutionConfigV6` pins session/epoch/frontier, current selected refs, capability/connector/profile catalogs and episode limits; it contains no full historical snapshot. `TaskPlanV2`/`TaskStepV2` use typed criterion references (Task 13), stable step identities and no inherited v5 8-step/24-attempt ceiling. `TaskAttemptV2` has positive monotonic ordinal, cycle ID/ordinal and operation ID. Define the `TaskSummaryV2` response schema here; Task 17A implements its database projection. `task_for_run(db: Session, run_id: UUID) -> TaskRecord | None`; `bind_task_run(db: Session, *, task_id: UUID, run_id: UUID) -> TaskRunBinding`.

- [ ] **1. RED tests:** `test_v6_decodes_without_reinterpreting_v5` asserts schema 6 selects only `ExecutionConfigV6`, unknown versions fail, and `TaskLimits().max_steps == 8` still holds; `test_successor_resolves_same_task` asserts origin `TaskRecord.run_id` is unchanged; `test_v6_attempt_four_requires_new_cycle` rejects attempt 4 in cycle 1 and permits ordinal 4/cycle 2 after a grant.
- [ ] **2. Verify RED:** `uv run pytest -q tests/test_task_v6_contracts.py tests/test_task_run_bindings.py`.
- [ ] **3. Implement:** unique `(task_id, run_id)` membership and unique run membership; unique task/plan revision and task/step attempt ordinal; origin remains historical association. Add exact input-binding rows and `TaskRepairCycle` with positive cycle ordinal, pinned total attempts and grant reference (null only for initial cycle). Conditional graph-version/ordinal CHECKs keep v5 limits; CHECKs cannot query another table, so put a version discriminator on attempts and validate task/version equality transactionally. Define v6 disposition separately, including `verified|partial|blocked|stopped` and `repair_exhausted` reason. Define v6 types, not wider defaults on v5 types.
- [ ] **4. Verify GREEN:** repeat focused tests and `uv run pytest -q tests/test_task_contracts.py`; decoder round-trip assertions must include frozen/extra-field rejection.
- [ ] **5. Commit:** `feat: add versioned task run membership`.

### Task 3: Normalize continuing history with identity-aware reducers

**Dependencies:** 1–2. **Deliverable:** complete deduplicated state deltas from existing audit records.

**Files:** Create `runs/sessions/state.py`, `history.py`; modify `runs/transcript.py`; test `apps/api/tests/test_conversation_state.py`, `test_session_history.py`.

**Interfaces:** strict `ConversationEntry(id: UUID, sequence: int, provenance: EntryProvenance, message: ChatMessage)`; `ConversationState` carries version/identity, entries, task/artifact/stage refs, frontier and nullable `ExecutionCursor`. `merge_entries(left: tuple[ConversationEntry, ...], right: tuple[ConversationEntry, ...]) -> tuple[ConversationEntry, ...]`; `read_session_delta(db: Session, *, session_id: UUID, after_sequence: int, through_sequence: int) -> tuple[ConversationEntry, ...]`.

- [ ] **1. RED tests:** `test_replay_by_id_is_noop` asserts `merge_entries((a,), (a,)) == (a,)`; `test_conflicting_id_is_integrity_error` changes content only and expects refusal; `test_reused_provider_call_id_is_origin_qualified` uses the same provider ID in two runs and proves each result pairs correctly; `test_frontier_excludes_later_queued_message` proves no future input appears.
- [ ] **2. Verify RED:** `uv run pytest -q tests/test_conversation_state.py tests/test_session_history.py`.
- [ ] **3. Implement:** stable entry ordering assigned under scope lock; references point to `Message`, transcript and operation records without copying tool outcomes into a writable ledger. Deduplicate public replies also represented by transcript provenance; retain internal planning records privately, not as public assistant prose. Strict checkpoint serialization contains only JSON/msgpack-safe data and refs, never clients, credentials or callables.
- [ ] **4. Verify GREEN:** repeat focused tests; include complete multi-call pairing, conflicting order/provenance, manual-tool result import and history larger than legacy windows. Legacy transcript tests retain their existing behavior.
- [ ] **5. Commit:** `feat: preserve ordered conversation state deltas`.

### Task 4: Qualify transactionally fenced PostgreSQL checkpointing

**Dependencies:** 1, 3. **Deliverable:** both saver write paths atomically fenced; shared-thread execution remains disabled.

**Files:** Create `runs/sessions/checkpointer.py`, `ownership.py`; modify `runs/checkpoints.py`; test `apps/api/tests/test_guarded_checkpointer.py`, `apps/api/tests/integration/test_session_checkpoints_postgres.py`.

**Interfaces:** runtime-only `SessionOwner(session_id: UUID, epoch: int, run_id: UUID, fence: int)`; `GuardedPostgresSaver(conn: psycopg.Connection, *, owner: SessionOwner)` implements upstream `put`, `put_writes`, `get_tuple`; `get_checkpointer(database_url: str) -> ContextManager[PostgresSaver]` becomes a correctly entered/closed context manager. Maintenance setup is separate from execution readiness.

- [ ] **1. RED tests:** `test_put_and_pending_writes_rollback_with_expired_lease` asserts no checkpoint/blob/pending-write/receipt/head changes after either rejected write; `test_expiry_during_write_rolls_back` advances server-observed lease past expiry before final check; `test_takeover_reads_only_accepted_lineage` asserts an unaccepted higher-ID checkpoint cannot win; `test_serializer_remains_strict` rejects runtime/unsafe values.
- [ ] **2. Verify RED:** `uv run pytest -q tests/test_guarded_checkpointer.py`; separately, with authorized disposable service, `uv run pytest -q -m postgres tests/integration/test_session_checkpoints_postgres.py`. Missing service is a blocked gate, not a pass.
- [ ] **3. Implement:** the saver transaction design above, including exact replay digests, pending-write receipts and rollback. Use maintained superclass SQL/codecs. Add locked-method compatibility assertions and resource-close-once tests. All production reads/writes fail closed if durable storage or accepted state is unavailable.
- [ ] **4. Verify GREEN:** both commands; PostgreSQL tests use two connections/processes for stale owner, cancellation/archive racing each write path, expired lease before takeover, head-update exception, transaction death and actual fixed graph `put_writes` ordering. Assert another session progresses while this one performs external I/O.
- [ ] **5. Commit:** `feat: fence conversation checkpoint transactions`.

**Checkpoint A — mandatory before proceeding to shared-thread execution:** Tasks 1–4 credential-free checks pass; real PostgreSQL saver evidence is recorded or rollout remains blocked. Review transaction boundaries against the installed locked saver; mocks alone cannot close this gate.

### Task 5: Serialize session admission through the existing queue

**Dependencies:** 1–4. **Deliverable:** one session writer for automatic chat, tool-disabled chat and imported manual outcomes.

**Files:** Create `runs/sessions/admission.py`; modify `runs/service.py`, `queue.py`, `runs/inbox/assignment.py`, `promotion.py`; test `apps/api/tests/test_session_admission.py`, `apps/api/tests/integration/test_session_ownership_postgres.py`.

**Interfaces:** `admit_session_input(db: Session, *, user_id: UUID, conversation_id: UUID, message_id: UUID, through_sequence: int) -> Run`; `acquire_session_owner(db: Session, *, claim: Claim) -> SessionOwner`; `release_session_owner(db: Session, *, owner: SessionOwner, disposition: str) -> None`. Callers own commit; outbox intent and admission bindings share that transaction.

- [ ] **1. RED tests:** `test_two_chat_modes_share_one_owner` asserts no concurrent v6 writers; `test_busy_followup_stays_fifo` asserts a second input cannot enter the first run's frontier; `test_typed_yes_cannot_consume_confirmation` preserves the bound-decision boundary; `test_manual_outcome_is_imported_once_under_owner` asserts no bypass.
- [ ] **2. Verify RED:** `uv run pytest -q tests/test_session_admission.py`; PostgreSQL command `uv run pytest -q -m postgres tests/integration/test_session_ownership_postgres.py`.
- [ ] **3. Implement:** v6 branches preserve existing inbox routing/transport generations, lock order and outbox identity. Persist input frontier before invocation, reject active legacy boundaries and archived/foreign scope, serialize ownership transfer. Keep legacy `Claim.checkpoint_ns` behavior only for legacy graphs; v6 owner always selects session thread/root namespace.
- [ ] **4. Verify GREEN:** focused commands plus `uv run pytest -q tests/test_conversation_inbox_admission.py tests/test_conversation_inbox_assignment.py tests/test_conversation_inbox_promotion.py`; race tests prove different conversations can proceed concurrently.
- [ ] **5. Commit:** `feat: serialize conversation session admission`.

### Task 6: Deliver ordinary chat across completed runs and interrupts

**Dependencies:** 3–5. **Deliverable:** v6 worker invocation and continuing ordinary chat, behind a disabled feature gate.

**Files:** Create `runs/conversation_graph.py`, `runs/sessions/runtime.py`, `context.py`; modify `runs/worker.py`, `dispatch.py`, `config.py`; test `apps/api/tests/test_conversation_graph.py`, `test_session_context.py`.

**Interfaces:** `build_conversation_graph(checkpointer: BaseCheckpointSaver, *, runtime_factory: Callable[[], SessionRuntime]) -> CompiledStateGraph` follows the existing graph-factory style. `SessionRuntime` in `runtime.py` holds the injected live owner/claim, pinned execution/model configuration, session factory and invocation clients, never persisted state. `InvocationMode = Literal["new_input", "resume_interrupt", "recover"]`; `build_session_context(state: ConversationState, *, execution: ExecutionConfigV6, model_config: RunModelConfig) -> ModelRequest`. `planning_v2_enabled: bool = False` gates admission independently of compatible readers.

- [ ] **1. RED tests:** `test_end_then_new_input_keeps_messages` asserts identical thread and retained first reply after run 2; `test_interrupt_is_not_final_answer` asserts no empty completed reply; `test_new_episode_clears_cursor_not_history` checks finish/error/draft fields; `test_incompatible_provider_private_state_not_forwarded` asserts complete normalized exchanges survive without incompatible opaque continuation.
- [ ] **2. Verify RED:** `uv run pytest -q tests/test_conversation_graph.py tests/test_session_context.py`.
- [ ] **3. Implement:** fixed entry/reconcile → interpret → ordinary answer → publish → END slice. Invoke dict delta for idle input, `Command(resume=validated_identity)` for a committed decision, `None` only for unfinished recovery; use synchronous durability. Wait node only references a precommitted request and calls `interrupt()`. Persisted cursor never substitutes for live runtime authority.
- [ ] **4. Verify GREEN:** focused tests include context overflow before any generation/tool dispatch, retained rejected message, no history trimming/reset, no title-generation/system-instruction contamination and no provider switching inside an active episode. Production v6 cannot run with a null/in-memory saver; framework unit fixtures may explicitly use an in-memory saver.
- [ ] **5. Commit:** `feat: continue v6 chat on a persistent thread`.

### Task 7: Reconcile paid stages, operations and final responses

**Dependencies:** 3–6. **Deliverable:** checkpoint lag cannot repeat committed effects.

**Files:** Create `runs/sessions/stages.py`, `reconcile.py`; modify `runs/transcript.py`, `providers/attempts.py`, worker publication hooks; test `apps/api/tests/test_session_stage_replay.py`.

**Interfaces:** `StageKey` includes session/epoch/run, purpose, plan revision, step/attempt, input/evidence digest and model binding; `load_committed_stage(db: Session, key: StageKey) -> StageResult | None`; `commit_stage_result(db: Session, *, key: StageKey, result: StageResult) -> StageResult`. Store references to authoritative provider attempts/transcript/operations; only stage-specific assessment data is a stage payload.

- [ ] **1. RED tests:** `test_committed_generation_survives_checkpoint_lag` asserts provider calls remain `1`; `test_operation_commit_before_checkpoint_does_not_redispatch` asserts sandbox dispatch remains `1`; `test_unsettled_dispatch_becomes_uncertain` asserts `0` new automatic executions; `test_final_publication_reconciles_both_commit_orders` asserts one public response identity/event intent in either crash order.
- [ ] **2. Verify RED:** `uv run pytest -q tests/test_session_stage_replay.py`.
- [ ] **3. Implement:** reuse immutable committed stage identity before inference, reconcile missed state deltas, pair failed tool reports, and preserve pending dispatch uncertainty. Commit final response identity/content in the application ledger before checkpoint references it; reconcile public message/outbox materialization without generation. A lost uncommitted model result is not claimed to be recoverable; preserve its charged attempt and explicit disposition.
- [ ] **4. Verify GREEN:** focused tests inject failure after provider response commit, tool publication, checkpoint commit, decision commit and final outbox preparation. Changed evidence/plan/model binding never reuses an old assessment merely because its JSON validates.
- [ ] **5. Commit:** `feat: reconcile committed conversation stage effects`.

**Checkpoint B:** ordinary multi-run chat, wait/resume and replay checks pass; no broad history injection remains in the v6 admission path. Existing v5 graph/worker tests remain green. Feature gate still off.

### Task 8: Admit exact earlier-conversation files as task inputs

**Completion sub-plan:** [Task 8 — V5 reuse and input staging](2026-11-14-task-8-v5-reuse-and-input-staging.md).
Guard hardening through `d9e1d7e` is scoped-review accepted; actual reused-task
integration, durable pins, workspace-to-staging and PostgreSQL acceptance remain
open. The sub-plan tracks these separately and does not require a replacement
planner or validator. Sub-plan units 8A/8A2, 8B, 8C/8D consolidation, 8D1 and
8E-Q1…Q3C are qualification-accepted through `3027c8b`; 8E-Q4 (task-graph
refusal projection) is ACCEPTED at `13b9786` on Terra's round-5 verdict at the
authorized maintained-catch-surface boundary, with the coordinator's independent
lanes on that tree reproducing every gate (chain 16/0, authority 40/0, focused
331/0 with the endpoint, credential-free full lane 2,623 passed / 0 failed). 8E-Q5 is in
round 5: its four rounds landed `b85ee7c`→`8a041d2`→`8955f98`→`42d754d` (test-only, the guard
never changed; the accepted new module `tests/test_task_input_deployed_engine.py` classifies the
deployed engine shape, demonstrates the shared-cache dirty-read hazard with its OR operands
isolated, and refuses exhausted-`QueuePool` acquisition with nothing persisted), Terra's round-4
verdict was NOT YET ACCEPTED on one report-wording item, and 8E-Q5 is now **ACCEPTED at `d0cbd24`**
on Terra's round-5 verdict (no remaining source or report-content blocker) plus my lanes on that tree
reproducing every floor (chain 16/0, PostgreSQL authority 40/0, focused 331/0 with the endpoint,
deployed-engine trio 17/0, credential-free full lane 2,631 passed / 0 failed). Still open:
8E-Q6 is **ACCEPTED at `8353541`** (two rounds: `b895bf6` then the closures round; test-only — the new
`tests/test_task_input_public_binding_saturation.py` proves the acquisition-timeout conversion at the
maintained public entries under a genuinely exhausted `QueuePool`, the call record `TaskRecord.call_bindings_json`
is unchanged across the refusal, and the accepted `"pool capacity"` phrase pin coexists with the source-derived
detail equality; production diff 0 bytes), 8E-Q7 (real connector-credential lookup from a bound
consumer step) is re-dispatched under a coordinator boundary contract after a declined round: bound-input
consumption is `python_execute`-only (`admission.py:347-400`, manifest `schema_version: 1` with
`credential_binding_ref: None`) while the broker branch needs `schema_version in (2,3)` + `connector_kinds`
(`gateway.py:254-255`), so the bound-consumer→broker conjunction is an ABSENT PATH in maintained code; the
authorized qualification is to prove which upstream gate fires for the bound consumer (broker never
constructed) plus the denial family at the furthest maintained call site that does reach the broker
(Luna session `ses_e153443feffeUp90bnTYk6hJaq`), which landed round 2 at `c03ed4d` (the bound
`python_execute` consumer now really consumes the persisted binding — staged bytes and durable pin verified —
with zero broker constructions; credential-state and RED labelling closed); Terra's round-2 verdict found NO
code or report correction left and my lanes reproduced every floor, so 8E-Q7 is **ACCEPTED at `c03ed4d`** and
**8E overall is CLOSED at `c03ed4d`** (Q1–Q7 all qualified; branch floors now: chain 16/0, authority 40/0,
focused 331/0 with endpoint, connectors+Q6 group 161/0, credential-free full lane 2,647 passed / 0 failed);
8F rounds 1-2 landed WITHOUT ATTEMPT on the compiled fixture; the coordinator VERIFIED a compiled-v6 recipe in a
scratch worktree (baseline journey `1 passed in 6.32s`, three compiled refusals `3 passed in 9.93s`; recipe saved in
the 8F brief + `recipe/` artifacts; branch untouched). Round 3 landed `e68eae7` (items 1+2 on the recipe; Terra NOT
ACCEPTED: payload fieldwise vs equality + reload ROW-ID), round 4 landed `d10fdf7` closing both (Terra NOT ACCEPTED
again: the expected payload `model` block must derive from the DURABLE `run.model_configuration` snapshot, not the
in-memory profile); round 5 is AUTHORIZED for exactly that durable-snapshot derivation. Parent Task 8 stays open
until 8F passes with Terra's ACCEPTED verdict PLUS coordinator-reproduced floors (chain 16/0, authority 40/0,
focused 13-module endpoint set ≥331+new, connectors+Q6 group ≥161/0, credential-free full lane ≥2,647 passed /
2 skipped / 0 failed run LAST) on the final head. **8F round 6 landed `283a91f` (scope: module + report only, production
byte-identical to `c03ed4d`); Qwen own-model scoped re-review ACCEPTED (both round-5 Importants ADDRESSED: full primary
pin incl. label/endpoint; `_expected_model_summary` mirrors production `actual_model`/`serving_destination_label`
precedence exactly) and coordinator reproduced ALL floors at `283a91f` (chain 16/0, authority 40/0, group 161/0,
focused+new 336/0 clean, credential-free full lane LAST 2,648 passed / 2 skipped / 0 failed) — parent Task 8 CLOSED at
`283a91f`, with items 3+4 (composition lines, broader gate-off qualification) carried as recorded deferrals.**
the three compiled chat-v6 binding refusals (`task_input_workspace_read_required`/`_ambiguous`/`_changed` at
the compiled surface) as a mandatory requirement plus the recorded fixture diagnostics, the three compiled
chat-v6 refusals as a mandatory carried requirement of 8F, then 8F's
composed journey. Parent Task 8 stays open until 8F passes.

**Dependencies:** 2, 5–7. **Deliverable:** earlier files are genuinely stageable without inheriting producer authority.

**Files:** Create `runs/tasks/inputs.py`; modify `execution/admission.py`, task binding models, workspace-read integration; test `apps/api/tests/test_task_input_bindings.py`.

**Interfaces:** `TaskInputBinding(task_id, plan_revision, step_id, artifact: ArtifactRef, producer_run_id, purpose)` indexes exact ID/digest/provenance in task persistence. `bind_task_input(db: Session, *, claim: Claim, task_id: UUID, plan_revision: int, step_id: str, artifact: ArtifactRef, purpose: str) -> TaskInputBinding`; v6 `resolve_chat_inputs` consumes only approved current bindings or its pinned inputs.

- [ ] **1. RED tests:** `test_prior_run_workspace_read_can_bind_exact_file` asserts actual staged bytes/digest match the old artifact; `test_listing_name_grants_no_input_or_source_authority` rejects filename-only staging/execution; `test_missing_or_changed_bytes_blocks_only_current_work` retains session and old evidence; `test_foreign_scope_and_duplicate_names_do_not_alias` rejects foreign IDs and resolves same-name files independently.
- [ ] **2. Verify RED:** `uv run pytest -q tests/test_task_input_bindings.py`.
- [ ] **3. Implement:** record binding in the task extension schema from Task 2, recheck current scope/readiness/digest/policy at bind and dispatch, and keep source approval distinct from data access. A workspace read produces a candidate ref, not automatic execution authority. Missing bytes return a precise blocker.
- [ ] **4. Verify GREEN:** focused tests plus existing execution-admission and workspace-read tests; consumer config cannot obtain old connectors/profile permissions.
- [ ] **5. Commit:** `feat: bind prior conversation artifacts to task steps`.

### Task 9: Preserve typed sandbox completion and bounded sanitized diagnostics

**Dependencies:** 2. **Deliverable:** client distinguishes known process/output failure from infrastructure failure/uncertainty.

**Files:** Create `sandboxes/reports.py`, `diagnostics.py`; modify `sandboxes/client.py`, `contracts.py`, `outputs.py`; test `apps/api/tests/test_python_execution_reports.py`, `test_sandbox_diagnostics.py`.

**Interfaces:** strict `PythonExecutionReportV1` implements spec §9's identity/outcome/completion/diagnostics/findings/evidence fields. Client-owned `PythonProcessObservationV1` has no model-supplied authority fields; backend binds report identity after dispatch. `DiagnosticCapture.feed(stream: Literal["stdout","stderr"], text: str) -> None`; async `finish(*, source_name: str) -> SanitizedDiagnostics`; `model_failure_envelope(report: PythonExecutionReportV1) -> bytes`.

- [ ] **1. RED tests:** `test_keyerror_retains_exit_and_traceback` asserts observed completion, exit `1`, `python_exception` and `"KeyError"`; `test_sys_exit_two_is_process_failed` asserts exit `2` without requiring an exception; `test_zero_exit_missing_chart_is_output_invalid` names `"chart.png"`; `test_truncated_diagnostics_do_not_erase_completion` preserves exit certainty.
- [ ] **2. Verify RED:** `uv run pytest -q tests/test_python_execution_reports.py tests/test_sandbox_diagnostics.py`.
- [ ] **3. Implement (user-approved redesign):** pass stdout/stderr separately through pinned `rayloc redact` before retaining/exposing diagnostics. Redaction is best effort; it does not guarantee detection of every credential. Install the verified architecture-specific Rayloc asset into the shared API runtime image, covering production and development targets. Keep transient combined input at or below `256 * 1024` UTF-8 bytes and the separate 2 MiB frame cap. If redaction is unavailable, fails, times out, returns incomplete/oversize data, or a line exceeds its bound, discard all diagnostics and set `diagnostics_available=false` without changing known completion/exit status. Preserve v1-v5 behavior, authorization, and the disabled gate; no migration.
- [ ] **4. Verify GREEN:** focused tests include chunk-split Unicode, ANSI/OSC sequences, secrets crossing frame/capture boundaries, huge logs with terminal completion, malformed exit types, transport failure before/after dispatch and valid completion followed by output-fetch failure. A file-fetch infrastructure error preserves known process completion while naming unavailable output evidence; it must not fabricate a program exception or rerun it.
- [ ] **5. Commit:** `feat: use Rayloc for sandbox diagnostics`.

### Task 10: Capture immutable source series and monotonic versions

**Dependencies:** 2, 8–9. **Deliverable:** repaired sources have durable lineage before dispatch.

**Files:** Create migration 041, `sandboxes/source_versions.py`; modify sandbox/task/execution model registration and `sandboxes/python_tool.py`; test `apps/api/tests/test_python_source_versions.py`.

**Interfaces:** `SourceVersionRef(series_id: UUID, version: int, artifact: ArtifactRef, parent_source_id: UUID | None, originating_operation_id: UUID, reason_digest: str)`; `capture_source_version(context, claim: Claim, *, operation_id: UUID, task_id: UUID, step_id: str, source: bytes, parent_source_id: UUID | None, reason_digest: str) -> SourceVersionRef`.

- [ ] **1. RED tests:** `test_repair_allocates_analysis_v2_once` asserts names `analysis_v1.py`, `analysis_v2.py`, parent ID, exact digests and one v2 under replay; `test_identical_authorized_replay_reuses_source` asserts a new attempt references the same source without v3; `test_same_name_other_task_has_distinct_series` asserts separate stable identities.
- [ ] **2. Verify RED:** `uv run pytest -q tests/test_python_source_versions.py`.
- [ ] **3. Implement:** unique task/step series and series/version, operation-idempotent capture, lineage/digest checks and source pointer on attempts. Preserve existing artifact reserve/stage/publish/reconcile behavior. Source allocation/ready state precedes dispatch; interrupted artifact publication blocks/reconciles, never dispatches missing bytes. The migration also adds diagnostic artifact/digest pointers used by Task 11.
- [ ] **4. Verify GREEN:** focused tests include concurrent allocation, mismatched replay bytes, storage failure, user-authorized explicit source reuse and plan revisions preserving the logical step identity.
- [ ] **5. Commit:** `feat: retain immutable Python source lineage`.

### Task 11: Publish and replay failed Python evidence end to end

**Dependencies:** 7, 9–10. **Deliverable:** client → gateway → ledger → transcript/API uses the same versioned failed report.

**Files:** Create `execution/python_publication.py`; modify `sandboxes/python_tool.py`, `capabilities/definitions.py`, `execution/gateway.py`, `publication.py`, `projections.py`; test `apps/api/tests/test_python_failed_publication.py`.

**Interfaces:** `publish_python_report(db: Session, *, claim: Claim, operation_id: UUID, observation: PythonProcessObservationV1, source: SourceVersionRef) -> PublishedToolResult`; report artifact is retained evidence, not `output_artifact_ids` on failure. `decode_python_report(encoded: str) -> PythonExecutionReportV1` handles schema 1; legacy Python success decoder stays available.

- [ ] **1. RED tests:** `test_failed_report_survives_publication_replay_and_reload` asserts equal outcome/exit/source/report digests and excerpt across all projections; `test_failed_outputs_are_not_accepted_deliverables` asserts empty accepted outputs; `test_failed_tool_message_contains_actionable_diagnostic` asserts `"KeyError"` and source ref, not generic unavailable copy.
- [ ] **2. Verify RED:** `uv run pytest -q tests/test_python_failed_publication.py`.
- [ ] **3. Implement:** capture sanitized diagnostic artifact via existing immutable storage, then atomically publish status/report pointer/digest, source ref, task attempt outcome, reservation release and event/outbox intent. The artifact body excludes its own artifact ref/digest; attach that evidence ref in the published envelope after hashing, avoiding a self-referential digest. Add failure codes `python_exception`, `python_process_failed`, `python_output_invalid`; retain `provider_unavailable` only for actual infrastructure failure. Capability result/error mapping must support typed failed payloads without marking them succeeded.
- [ ] **4. Verify GREEN:** focused tests include byte/publication commit gaps, quota/storage blockers, stale lease, malformed persisted report and legacy success reload. Never retain raw provider HTTP bodies or sanitize away the original known process failure.
- [ ] **5. Commit:** `feat: publish failed Python evidence for replay`.

**Checkpoint C:** actual maintained client and gateway with synthetic HTTP transport demonstrate retained failure/source and identical reload, not merely selector stubs. Sanitizer and all unchanged sandbox output safety tests pass.

### Task 12: Charge run and task allowances before dispatch

**Dependencies:** 2, 5, 7. **Deliverable:** task-wide accounting foundation and distinct limits. Production active-time admission remains blocked until elapsed time can be bounded by a monotonic runtime source and crash-recovery lifecycle; current database-wall-clock helpers are experimental and unwired.

**Files:** Create migration 043 and its compatibility successor 044, `runs/tasks/allowances.py`, `v6_clock.py`; modify `runs/budget.py`, `providers/runner.py`, execution-admission hooks, config; test `apps/api/tests/test_task_allowances_v6.py`, `test_task_active_time_v6.py`.

**Interfaces:** `TaskBaseAllowance(steps=32, tool_calls=64, model_turns=128, generation_attempts=256, output_tokens=48000, active_ms=<pinned>)`; `AllowanceSnapshot` carries base/count/revision/usage/reservations/effective limits/hard caps. `evaluate_allowance(snapshot: AllowanceSnapshot, charge: WorkCharge) -> AllowanceAdmission` distinguishes allowed, episode, task and hard blockers. `reserve_task_work(db: Session, *, claim: Claim, task_id: UUID, reservation_key: str, charge: WorkCharge) -> WorkReservation`; `open_active_interval(db: Session, *, claim: Claim, task_id: UUID, now: datetime) -> datetime` returns the active deadline; `close_active_interval(db: Session, *, claim: Claim, task_id: UUID, now: datetime) -> None` charges once.

- [ ] **1. RED tests:** `test_initial_allowances_are_exact` asserts `(32,64,128,256,48000)`; `test_two_runs_cannot_bypass_task_limit` admits each run separately but pauses before their combined 65th tool; `test_reservation_replay_does_not_charge_twice` asserts unchanged counters; `test_wait_does_not_spend_active_time` simulates a 23-hour wait with 24-hour expiry.
- [ ] **2. Verify RED:** `uv run pytest -q tests/test_task_allowances_v6.py tests/test_task_active_time_v6.py`.
- [ ] **3. Implement:** reserve against both episode and task, with immutable keys tied to stage/operation. Count unique logical plan steps once on admission across revisions; repairs do not consume another step but consume tool/generation/time allowances. Charge model turn once and physical generations individually; charge output reservation conservatively even if reported usage is absent. Keep consumed/reserved totals monotonic and expose actual usage separately where available.
- [ ] **4. Verify GREEN:** tests parameterize every dimension at `limit-1`, `limit`, `limit+1`, assert 4,000 request limit and independent hard caps. Do not reuse v5's deployment ceiling 24 for v6 or interpret per-turn provider retry `RunLimits.max_attempts` as the cumulative v6 task ceiling. Keep per-turn retry setting bounded; all physical calls still charge task reservations. Crash intervals charge conservatively once; idle/wait time never uses a run wall deadline.
- [ ] **5. Commit:** `feat: enforce cumulative v6 task allowances`.

### Task 13: Independently verify reviewed completion criteria

**Dependencies:** 2, 7–8, 11–12. **Deliverable:** real goal checks gate progression and task completion.

**Files:** Create `runs/tasks/checks.py`, `v6_verification.py`; modify v6 contracts/inference; test `apps/api/tests/test_task_goal_checks.py`, `test_task_verification_v6.py`.

**Interfaces:** `CompletionCriterion` is a strict tagged union: `json_shape`, `required_keys`, `numeric_value`, `row_count`, `date_coverage`, `image_structure`, `semantic`. Each has criterion ID/required flag, exact evidence bindings and bounded parameters; semantic adds explicit question. `evaluate_criterion(check: CompletionCriterion, *, evidence: VerificationEvidence) -> CriterionResult`; `verify_step_v6(db: Session, *, claim: Claim, task_id: UUID, step_id: str) -> VerificationReportV2`. Semantic stages return `passed|failed|needs_input` plus cited evidence; missing methods cannot pass.

- [ ] **1. RED tests:** `test_valid_chart_wrong_mean_fails` uses zero exit, decodable PNG and reported mean `3.5`, independently recomputed expected mean `1.75`; `test_unsupported_required_check_is_unverified` cannot complete task; `test_skipped_or_failed_dependency_cannot_supply_verified_input` blocks dependents; `test_model_pass_cannot_override_backend_failure` preserves deterministic failure.
- [ ] **2. Verify RED:** `uv run pytest -q tests/test_task_goal_checks.py tests/test_task_verification_v6.py`.
- [ ] **3. Implement:** maintained bounded validators, existing scope/provenance/media/size/byte checks and exact alias findings. Numeric checks can compare a JSON numeric path to a literal reviewed target or a backend-computed CSV `count|sum|mean|min|max` over an exact input ref, explicit column and bounded equality filters. No Python/SQL/expressions/imports from the model. Inspect at most existing admitted artifact-byte limits; oversized unsupported evidence stays unverified.
- [ ] **4. Verify GREEN:** tests include required keys, row count, full date range, numeric absolute tolerance, NaN/infinity rejection, duplicate keys/ambiguous paths, malformed images and forged script assertions. Final verification must cover all required criteria and dependency paths, not merely all operations being settled.
- [ ] **5. Commit:** `feat: enforce evidence backed task completion checks`.

### Task 14: Execute the integrated diagnose-and-repair loop

**Dependencies:** 6–13. **Deliverable:** settled failures repair the same logical step, bounded by evidence and all allowances.

**Files:** Create `runs/tasks/repair.py`; extend `runs/conversation_graph.py`, v6 state/stage inference; test `apps/api/tests/test_python_repair_loop_v6.py`.

**Interfaces:** `RepairAssessmentKey` binds stage to task/plan/attempt/source/input/report/check digests; `select_repair(task: TaskProgressV2, *, failure: SettledFailure, allowance: AllowanceAdmission) -> RepairDisposition`; `failure_fingerprint(report: PythonExecutionReportV1, findings: tuple[CriterionResult, ...]) -> str`. Config setting `planning_v2_total_attempts_per_cycle: int = 3` is positive, operator-validated and pinned per cycle.

- [ ] **1. RED tests:** `test_client_gateway_graph_repairs_same_step_then_verifies` drives actual client/gateway/publication with `httpx.MockTransport`, asserts source v1 failure → fresh assessment → v2 → verified outputs, two dispatches on the same step and no dependent dispatch before verification; `test_no_automatic_fourth_attempt` asserts dispatch count `3`; `test_no_progress_stops_after_two_matching_failures` asserts `2`.
- [ ] **2. Verify RED:** `uv run pytest -q tests/test_python_repair_loop_v6.py`.
- [ ] **3. Implement:** fixed execute → validate → assess → repair-source → same-step execute edges. Separate settled attempts from verified steps; failed attempts never mark a step permanently ineligible. Material goal/data/profile/approach changes create visible revised plans with Copilot approval, not an implementation repair. Invalidate only affected downstream verification.
- [ ] **4. Verify GREEN:** test exhausted inference/failed diagnosis still publishes retained error with “no fresh model diagnosis ran,” zero extra generation to ask, earlier evidence is not reused, unrelated completed steps stay intact, source rename alone is no correction, and uncertain dispatch routes to existing quiescence-backed recovery without automatic repair.
- [ ] **5. Commit:** `feat: repair known Python failures within task bounds`.

**Checkpoint D:** integrated fixture loop proves actual maintained boundaries; wrong-mean and attempt-exhaustion checks pass. Accounting reports the binding dimension truthfully; no product activation yet.

### ~~Task 15: Consume task-owned continuation and repair decisions atomically~~ — **CLOSED 2026-11-20 (blocker 6)**

*Coordinator close 2026-11-20: landed via [task-15 sub-plan](2026-11-20-task-15-task-owned-continuation-decisions.md) — 15A `eea1ffd`, 15B `18af7b5`, 15C `b948720`+fix `e9347ab`, 15D `5730502`+M1 hygiene fix `d9c9655`, docs close this commit; migration landed as the NEW revision `046_task_continuation_decisions` (DECISION D1, 46 revisions, PG-qualified). Credential-free lane 2,760/2/0. The `cycle_grant_unavailable` seam blocker 5 pinned is CLOSED for the task ledger — `runs/tasks/state.py`'s own dispatch door intentionally stays un-widened (Task 16 resumes the recorded successor). Next: parent Task 16.*

**Dependencies:** 2, 12–14. **Deliverable:** explicit independent grants, idempotency and guidance without dispatch.

**Migration dependency:** continuation decisions use `planning046` after task-input authority `planning045` and the Task 12 ownership compatibility migration `planning044`.

**Files:** Create migration 045, `runs/tasks/v6_decisions.py`; modify v6 contracts, task routes; test `apps/api/tests/test_task_decisions_v6.py`.

*Coordinator note 2026-11-19: the number above is stale. The tree already contains `045_task_input_authority.py` (alembic head, 45 revisions, no 046-class), and the migration table above reserves `046_task_continuation_decisions` — so Task 15 creates a NEW revision `046`, not `045`. This is the one place the long-carried "no new Alembic revision" policy reads against the plan; confirm the 046 revision with the user before Task 15 starts.*

**Interfaces:** the exact command/result/request types are defined in the API section above. `apply_task_decision_v2(db: Session, *, principal_id: UUID, task_id: UUID, command: TaskDecisionCommandV2, now: datetime) -> TaskDecisionResultV2`. Caller commits. `prepare_continuation_request(db: Session, *, task_id: UUID, originating_run_id: UUID, kind: Literal["execution_continuation","repair_cycle","combined_continuation"], now: datetime) -> TaskDecisionRequestV2` reads retained usage/evidence, allocates at most one current request and consumes no generation.

- [ ] **1. RED tests:** `test_continue_limits_grow_linearly` asserts turns `[128,256,384]`, generations `[256,512,768]`, unchanged usage; `test_general_continue_does_not_grant_repairs` asserts same exhausted cycle; `test_combined_request_displays_and_grants_both` asserts two explicit grants; `test_guidance_alone_creates_no_run_or_grant` asserts counts `0`.
- [ ] **2. Verify RED:** `uv run pytest -q tests/test_task_decisions_v6.py`.
- [ ] **3. Implement:** atomically consume request, grant/count/revision, task transition, command result and existing dispatch/outbox intent. Add v6 version discriminator and task-level open-request uniqueness without weakening legacy run-scoped constraints. Validate actor/scope/epoch/plan/evidence/allowance revision/current usage/uncertainty/policy/expiry; Stop retains partial outputs. Expiry closes request and task disposition, not conversation identity.
- [ ] **4. Verify GREEN:** duplicate IDs and different client IDs for the same consumed request return one grant; changed payload conflicts. Wrong actor, expired unresolved request, narrowed hard cap, archive, cancel, changed plan and stale evidence dispatch nothing. A previously committed command remains replayable after expiry. Hard caps disable grants rather than reset counters.
- [ ] **5. Commit:** `feat: authorize explicit task continuation grants`.

### ~~Task 16: Resume one successor without reopening a terminal run~~ — **CLOSED 2026-11-20 (Task 16 of 5)**

*Coordinator close 2026-11-20: landed via [task-16 sub-plan](2026-11-20-task-16-successor-handoff.md) — 16A `975dba3`+fix `2927ed7` (`admit_task_successor` once-only + FLAT `ExecutionConfigV6` pin via maintained decode), 16B `0a35668`+fix `c750614` (grant-aware dispatch door per user-approved D2b Option A: fabrication-first byte-identical, truthful prose `no unconsumed repair-cycle grant names that cycle for this task`, witness-first two-leg+replay idempotence, spend-once; the ONE authorized journeys J11 prose-move in range — verified at whole-range level: exactly one relocated assertion line), 16C `b91d5e3`+fix `e25272f` (authority-before-write reconciler, cursor swap onto successor, receipt-before-head-trio, durable `expired` write — **M7 CLOSED here**), 16D `70bb618` (wait-to-END disposition settle-once non-terminal only, eligibility quiescence, OPEN-decision refusal at the maintained entry, PG handoff 3/0 on `openship-sdd-pg`); consented hygiene `4b603a6` widened the pre-existing gateway deadline test 1s→3s (contention flake exposed by shard rebalance; attributed, retired under reproduced contention 8/8, canonical lane green thereafter). Credential-free lane 2,784/2/0; zero new Alembic (D2a). Whole-subplan merge grade READY WITH MINORS. Carried OPEN after Task 16: durable hard-cap carrier → 18, public schema-2 projections → 17A (truthful `expired` projection surfaced), chat presentation → 17B, bootstrap/retain/restore → 18, cross-run journeys → 19, service lanes → authorization. Next: Task 17A.*

**Dependencies:** 4–7, 12, 14–15. **Deliverable:** terminal-origin handoff survives crashes and duplicate commands.

**Files:** Create `runs/tasks/continuation.py`; extend session runtime/reconcile, queue/worker and `messaging/delivery.py`; test `apps/api/tests/test_task_continuation_handoff.py`, `apps/api/tests/integration/test_task_continuation_postgres.py`.

**Interfaces:** `admit_task_successor(db: Session, *, decision_id: UUID, task_id: UUID, principal_id: UUID) -> Run` returns the unique recorded successor; `reconcile_session_resume(db: Session, *, owner: SessionOwner, decision_id: UUID) -> ExecutionCursor` replaces the terminal origin cursor only after validating successor membership and live injected authority.

- [ ] **1. RED tests:** `test_terminal_origin_continues_on_same_thread` asserts same session/task/thread, a different run/fence, original still terminal and monotonic source/attempt/usage; `test_duplicate_commands_and_crash_create_one_successor` asserts one run/grant/outbox intent; `test_policy_change_before_claim_dispatches_nothing` blocks or requires new approval.
- [ ] **2. Verify RED:** `uv run pytest -q tests/test_task_continuation_handoff.py`; authorized service command `uv run pytest -q -m postgres tests/integration/test_task_continuation_postgres.py`.
- [ ] **3. Implement:** persist wait cursor/request/checkpoint before finalizing origin; successor admission pins current configuration without changing old snapshots. A successor interrupt resume first reconciles its cursor under its own owner. Episode-only continuation grants remaining authorized work, not another task block; task exhaustion requires §8 grant; repair exhaustion requires explicit repair grant. No automatic run creation from ordinary guidance.
- [ ] **4. Verify GREEN:** crash before/after decision commit, successor outbox, wait checkpoint and origin termination; command conflicts/expiry/config incompatibility; completed work is not replayed. Add `test_stop_or_expiry_then_new_task_does_not_resume_old_work`: a resolved Stop/expiry is reconciled through a deterministic wait-to-END path under the next eligible live session owner **before** its new input is injected. This path can settle the old cursor only, grants no old task authority, performs no inference/tool work and never reopens the origin; a still-open decision blocks new-input invocation instead. Long waits release capacity and active time. Preserve `abort|repeat_step|continue_next` eligibility: repeat requires quiescence, skip never becomes verified success.
- [ ] **5. Commit:** `feat: hand off task continuation to one successor run`.

### ~~Task 17A: Expose consistent public session, task and Python evidence~~ — **CLOSED 2026-11-20 (Task 17A of 6)**

*Coordinator close 2026-11-20: landed via [task-17A sub-plan](2026-11-20-task-17a-public-projections.md) — 17A1 `63e432e` (shared projections + contracts; run-success≠verified + private-state-absent parent REDs), 17A2 `c0d40c4` (schema-2 event envelopes riding persisted `Event(type,payload-JSON)` — D1 zero new Alembic; unknown-version coded read refusal leak-free), plan amend `9ec1655` (Hy4 Finding 5: emitters REQUIRED, assigned to 17A4), 17A3 `188b21f` (snapshot/stream/run/operations reads via the SAME projections; v6-lane keying an honest fix, v5 46/0 byte-green), 17A4 `25e673a` (parent-mandated subject; MIN-1 `.all()`+coded in the delivery hook + MIN-2 null-owner guard — both owed pointers LANDED; three production emitters at maintained doors authority-first, ZERO rows on refusal/replay-equal paths; decision-result replay byte-equal via shared projection; `task.repair_exhausted` recorded EXPLICITLY OPEN → 18/authorization). Credential-free lane 2,799/2/0; merge-grade READY WITH MINORS (0 Critical/Important). Next: Task 17B.*

*(Carried from the Task 16 merge grade — REQUIRED work in this task's scope, not optional: **MIN-1** harden the delivery hook's decision read at `messaging/delivery.py:97-102` (`.one_or_none()` without a `state` filter vs the disposition's multiplicity guard at `continuation.py:445-449` — a second schema-2 decision row would raise `MultipleResultsFound`; make the read task-scoped/coded). **MIN-2** add the defensive `owner_run_id is None → scope_mismatch` symmetry guard to `reconcile_wait_to_end` (`continuation.py:483-488`), matching `reconcile_session_resume` at :273-276.)*

**Dependencies:** 11–16. **Deliverable:** public API events and reload use the same versioned projections.

**Files:** Create `runs/sessions/projections.py`; extend `runs/tasks/v6_projections.py`; modify `events/schemas.py`, `events/service.py`, `runs/schemas.py`, `runs/routes.py`, `runs/tasks/routes.py`, `main.py`, `execution/projections.py`.

**Tests:** `apps/api/tests/test_planning_v2_public_api.py`.

**Interfaces:** implement the shared public-payload section verbatim. Export one `TaskSummaryV2` and report/session projection for both events and reads; do not independently assemble presentation payloads in each route.

- [ ] **1. RED tests:** `test_event_and_snapshot_report_match` asserts initial/reloaded exit/error/source/report equality; `test_run_success_does_not_imply_task_verified` asserts delivered partial response stays partial; `test_private_state_absent_from_public_payload` checks private continuation/owner/head/planning envelopes are absent.
- [ ] **2. Verify RED:** `uv run pytest -q tests/test_planning_v2_public_api.py`.
- [ ] **3. Implement:** shared projections, authorized task decision route registration and versioned event decoding. Excerpts remain bounded and downloads authorized. Preserve legacy schema-1 payloads and expose task identity on all member-run projections.
- [ ] **4. Verify GREEN:** repeat tests; cover 404/409/410/422, unknown schema refusal, initial event versus snapshot equality and reload without old SSE history.
- [ ] **5. Commit:** `feat: expose durable planning v2 public projections`.

### ~~Task 17B: Present repairs and bound continuation controls in chat~~ — **CLOSED 2026-11-20 (Task 17B of 6)**

*Coordinator close 2026-11-20: landed via [task-17b sub-plan](2026-11-20-task-17b-chat-presentation.md) — 17B1 `27ea168` (wire mirror 8/8 types field-for-field vs authority incl. exact ordered 12-action literal + `taskDecisionV2Api`/`submitTaskDecisionV2` on the maintained door, retry-identity thin wrapper, additive-only), 17B2 `0ad93bc` (schema_version-ONLY fold: schema-2 event payloads + task-id-keyed snapshot → `TaskCardStateV2` with snapshot authority, `chat.ts` task-grouped linkage from NAMED ids only, retry-identity FIFO legs, 17A3 wire fields added additively to `Snapshot`), 17B3 `4cc3d1a` (parent-mandated subject; ALL SIX parent RED names landed: "attempt 2 of 3", failed source/report downloads refused while unverified, both displayed grant types, hard-cap triple-disable with record words, retained `Partial` after successor delivery, hostile `<img onerror=...>` literal with ZERO generated elements — six components grep-zero `v-html`, idle≠completed, unknown-word fail-closed), 17B4 `6adb3d8` (TEST-ONLY strengthening: hostile bytes THROUGH the fold, FIFO distinct-ids, dormant-name chat-path — the three carried 17B2 Minors closed). Web-only: api lane UNCHANGED 2,799/2/0 re-measured at close head, 0 `apps/api` files touched; web lane 43/443 → 45/466 + typecheck + build GREEN. Whole-subplan merge grade READY WITH MINORS (0 Critical/Important; carried 17B-1…17B-4 → Task 18 carrier seam + wiring follow-up). Next: Task 18.*

**Dependencies:** 17A. **Deliverable:** safe live/reloaded cards and task-grouped history.

**Files:** Create `apps/web/src/components/chat/SessionStatus.vue`; modify web `src/types/index.ts`, `services/api.ts`, `stores/chat.ts`, `stores/taskProgress.ts`, `components/chat/PythonOperation.vue`, `TaskDecision.vue`, `TaskPlan.vue`, `TaskTimelineEntry.vue`, `RunCard.vue`.

**Tests:** web `tests/PythonOperation.test.ts`, `TaskDecision.test.ts`, `TaskProgressStore.test.ts`, new `SessionStatus.test.ts`, `PlanningV2Reload.test.ts`.

**Interfaces:** `submitTaskDecisionV2(taskId: string, command: TaskDecisionCommandV2): Promise<TaskDecisionResultV2>` preserves the request ID on retry. Use Task 17A's exact payloads, grouping timeline by task ID and preserving constituent run audit cards.

- [ ] **1. RED tests:** component/store tests assert “attempt 2 of 3,” failed source/report downloads, both displayed grant types, disabled hard-cap continuation, retained partial status after run delivery success and literal hostile `<img onerror=...>` text with no generated element.
- [ ] **2. Verify RED:** `pnpm test:run -- tests/PythonOperation.test.ts tests/TaskDecision.test.ts tests/TaskProgressStore.test.ts tests/SessionStatus.test.ts tests/PlanningV2Reload.test.ts`.
- [ ] **3. Implement:** type/API mirrors, store folding, then presentation. Render diagnostics as text, distinguish running/repairing/waiting/verified/partial/stopped, and keep session idle distinct from completed conversation. Preserve legacy cards and composer FIFO submission.
- [ ] **4. Verify GREEN:** repeat tests, then `pnpm typecheck`, `pnpm test:run`, `pnpm build`; reload reconstructs task/decision/source/report state from snapshot without requiring old events.
- [ ] **5. Commit:** `feat: present durable repairs and continuation controls`.

**Checkpoint E:** API schema/reload parity, task decision races and cross-run handoff pass. Review public payloads for authority leakage and secret/HTML injection. Do not infer backend completion from browser delivery.

### Task 18: Bootstrap, retain and restore sessions safely

*(Carried from the Task 16 merge grade — REQUIRED work in this task's scope: **MIN-3** map the origin's unreadable `execution_configuration` decode at `continuation.py:169-173` to the coded fail-closed `policy_change_before_claim`, mirroring the successor read's `(ValueError, TypeError)` mapping at :188-202. **MIN-4** strengthen the P7 episode pin BEHAVIORALLY — the 16D structural pin (no second task block/grant/lineage, `consumed` byte-uncharged) stands, but remaining SAME-task work being actually dispatched through the successor should get a behavioral leg here — or in Task 19's journey lane.)*

*(Carried from the Task 17A merge grade — pointers owned here (ledger rows 17A-1…17A-7): **17A-1** `task.repair_exhausted` production emitter (contract `events/schemas.py:183`, no maintained site in 17A files — 18/authorization); **17A-2** α v6-discriminator alignment `events/service.py:587` (run-based vs task-based, corrupt-lane seam); **17A-3** O5 pending-decision multiplicity `runs/tasks/v6_projections.py:185-188` (safe under 046 partial-unique today); **17A-4** admit-emitter `landed>0` branch test hardening `runs/tasks/continuation.py:235`; **17A-5** corrupt schema-version event row → coded service refusal but generic 500 at HTTP face — map at `events/routes.py` when in scope; **17A-6** `exit`-word operation-event emitter deferral; **17A-7/M4** durable hard-cap carrier flips the `hard_cap = effective_limit` stand-in at `v6_projections.py:178` AND its equality pin TOGETHER.)*

**Dependencies:** 1–17. **Deliverable:** additive rollout/rollback and lifecycle safety with no legacy reinterpretation.

**Files:** Create `runs/sessions/bootstrap.py`, `restore.py`, `docs/operations/planning-v2.md`; modify `events/retention.py`, `chat/lifecycle.py`, `chat/routes.py`, `workspace/projects.py`, `workspace/maintenance.py`, `runs/sessions/admission.py`; test `apps/api/tests/test_session_bootstrap_retention.py`, `apps/api/tests/integration/test_planning_v2_migration_postgres.py`, `test_session_restore_postgres.py`.

**Interfaces:** `bootstrap_session(db: Session, *, conversation_id: UUID, principal_id: UUID) -> ConversationSession` is idempotent at a legacy-idle boundary; `validate_restored_session(db: Session, *, session_id: UUID, artifact_store, checkpointer) -> SessionConsistencyReport` reports head/frontier/ref mismatch and blocks execution. Rebuild is explicit/audited, not automatic fallback.

- [ ] **1. RED tests:** `test_import_once_only_at_idle_legacy_boundary` excludes active/waiting/uncertain legacy runs; `test_incomplete_legacy_calls_become_history_not_open_calls` never invents tool results; `test_archive_restore_preserves_head_and_artifacts` keeps same identity; `test_missing_restore_bytes_blocks_without_empty_thread` reports exact missing ref.
- [ ] **2. Verify RED:** `uv run pytest -q tests/test_session_bootstrap_retention.py`; separately `uv run pytest -q -m postgres tests/integration/test_planning_v2_migration_postgres.py tests/integration/test_session_restore_postgres.py`.
- [ ] **3. Implement:** deploy schema/readers and saver setup first, with v6 admission off. Bootstrap ordered retained messages, compatible complete transcripts and refs once, recording provenance/frontier; incompatible opaque continuation stays private/unforwarded. Protect required tasks, origin runs, transcripts, sources, diagnostics, checkpoints and pending writes from routine cleanup. Explicit deletion removes the session through policy; archive only suspends.
- [ ] **4. Verify GREEN:** fresh `head` and populated `inbox038 → head` on SQLite/PostgreSQL, no modifications to old migration files/snapshot bytes, downgrade refusal with v6 rows, archive racing a writer, old terminal-run cleanup and coordinated application/checkpoint/artifact backup restore. Gate-off rollback keeps v6 readable and safely blocked unless compatible execution remains deliberately enabled.
- [ ] **5. Commit:** `feat: migrate and retain persistent conversation sessions safely`.

*Coordinator close 2026-11-21: landed via [task-18 sub-plan](2026-11-21-task-18-session-bootstrap-restore.md) — BASE `0b86db3` (test-only clock hygiene: `pin_lane_clock` freezes the lane clock so the three expiry-sensitive fixtures stay pinned, chosen over live-clock seeding), 18A `1f4e93d` (`runs/sessions/bootstrap.py` — `bootstrap_session` imports legacy conversations ONCE at a provably idle boundary, five coded disqualifiers each landing ZERO partial rows, idempotence = zero new rows on re-run, opaque incompatible continuation stays private/UNFORWARDED, legacy bytes byte-untouched; both parent RED names VERBATIM), 18B `f5201e3`+fix `14854e3` (retention protection as POLICY over existing storage — every protected class filtered out of `run_retention`/`dry_run_retention`/workspace sweeps while legacy terminal-run cleanup still prunes; archive suspends, explicit delete removes coherently — the fix round closed the FK-coherence Critical by deleting the RESTRICT `TaskInputBinding` AUTHORITY rows FIRST, then the CASCADE trio, then session rows, and closed the checkpoint-thread predicate gap `~_v6_task_origin_exists(Run.id)` at both sites), 18C `596296c` (`runs/sessions/restore.py` — `validate_restored_session` → frozen leak-free `SessionConsistencyReport`, read-only, reports exact missing public refs + head/receipt and frontier mismatch classes; blocking REAL via `ensure_execution_allowed` + `block_inconsistent_session` onto the MAINTAINED `admit_session_input` door; rebuild explicit/audited with provenance, unauthorized caller writes ZERO rows; both remaining parent RED names VERBATIM, PG-qualified 7/0 on `openship-sdd-pg` incl. the 18B-R1 leg proving the v6 task-origin CHECKPOINT THREAD survives a real `run_retention` sweep while a v5 decoy is pruned), 18D `4f9ce2c`+fix `41b6fab` (PG-marked migration safety: `inbox038 → planning046` re-run GREEN fresh AND populated per-revision over accumulating rows on SQLite + PostgreSQL — later revisions proven against already-populated state, surviving rows named; whole-segment replay claim CONFIRMED true — 039/040/041/043 create tables/columns unconditionally; all 46 revision files + `env.py`/`script.py.mako`/`alembic.ini` sha256 byte-identical vs BASE with tracked-set == on-disk-set catching any added revision; downgrade with v6 rows REFUSES via 046's OWN coded `RuntimeError` BEFORE any `op.drop_*`, stamp + row counts unchanged; gate-off rollback keeps v6 READABLE while maintained doors refuse — the fix round DELETED the unwired `admit_v6_session_input` dead surface and re-pinned the maintained doors: `resolve_graph("chat", 6, None)` → `UnsupportedGraphVersion("planning v2 is disabled")` with the exact-code assert distinguishing gate-on, and a real `promote_next_message` landing the legacy `submit_turn` branch `graph_version == 1` (independently reproduced: gate ON → 6). 18C-N1 ANSWERED: `RESTORE_BLOCKED_REASON` refusal for the restore-audit `blocked` disposition, ahead of the maintained scope door, whose message stays verbatim), 18E `8c905df` (pointer batch, hunk-scoped: MIN-3 origin-config decode → coded `policy_change_before_claim` fail-closed with ZERO writes; 17A-2 α seam pinned + divergence documented, no third discriminator; 17A-3 O5 `.all()` + multiplicity guard (guard proven UNREACHABLE by construction — the 046 conditional-unique predicate is identical to the query filter), 17A-4 source untouched + coverage leg, 17A-5 corrupt schema-version row mapped to a leak-free coded 409 at the HTTP face (no 5xx→4xx laundering), MIN-4 P7 BEHAVIORAL leg (successor really dispatches remaining SAME-task work, `consumed` byte-uncharged); 17A-6 `exit`-word RE-RECORDED EXPLICITLY OPEN — no maintained door, emitter never invented), 18F `4a4e3d1` (parent-mandated subject exactly: M4/17A-7 durable hard-cap carrier `HARD_CAP_CARRIER_KEY="_hard_cap_v1"` written by the maintained first-use door inside `task_allowances.base_json` — payload-level versioning, ZERO storage change, snapshot six-dimension base never poisoned, projection reads the CARRIED value (anti-recompute pin: carried 96 under a +128 grant, `effective_limit > hard_cap`); the `test_planning_v2_public_api.py` equality pin flipped IN THE SAME COMMIT — verified atomic, both files' newest touch is `4a4e3d1` whose parent carries the old pair, no third file still pins the equality (66 passed scan); 17A-1 `task.repair_exhausted` emitter at the REAL cycle-terminal determination (the plan's hinted site was refusal-only — relocated honestly), exactly-once per determination incl. crash-replay landing ONE, ZERO on still-admissible repair and EVERY allowance-refusal path incl. the shared `"allowance_exhausted"` stop word, envelope decodes through 17A's maintained decode, P10 envelope carries ONLY the public projection; `docs/operations/planning-v2.md` new). Credential-free lane **2,844 / 2 / 0** (raised from 2,799; 8 shards exit 0 at every unit head), alembic head `planning046` (46 revisions, 18-D1 honored), `planning_v2_enabled = False` untouched, ZERO `apps/web/**` files, credential grep ZERO at every head. Merge grade **READY WITH MINORS** (0 Critical / 0 Important / 18 Minors with owners). Carried OPEN after Task 18, explicitly NOT closure: 17A-6 `exit`-word emitter (authorization / Task 19), 17B-1/17B-2 web fixture re-pin + v6 presentation mount (integration follow-up — web files not parent-bound here), α corrupt-lane divergence incl. the documented LOSSY shape (run=6/task=5 lands in neither view), MIN-5 cosmetic wording, plus 18F's own hardening notes (broad except conflates expected vs genuine v6 projection faults; no `(conversation, run, type)` unique index behind exactly-once; two ZERO-legs structural/doc-only). Next: **Task 19** (integrated journeys + qualification), then **Task 20** live acceptance behind explicit authorization.*

### Task 19: Qualify integrated continuity, crash recovery and browser journeys

**Dependencies:** 1–18. **Deliverable:** recorded credential-free and explicitly gated service evidence, not live-model acceptance.

**Files:** Create `apps/api/tests/test_planning_v2_journeys.py`, `tests/integration/test_planning_v2_jetstream.py`, `tests/full_stack/test_planning_v2.py`, `tests/fixtures/planning_v2/` deterministic stage/source fixtures; create `apps/web/tests/full-stack/planning-v2.spec.ts`; update runbook and `docs/validations.md`.

**Interfaces:** existing application/worker/gateway doors only. Dedicated lane selectors and commands are below; selected missing prerequisites fail, not skip. Test fixtures may synthesize external model/source transport, never operation records or the result being asserted.

- [ ] **1. RED journeys:** discuss → clarify in FIFO order → confirm exact plan → KeyError → v2 correction → independently verified result → END → restart → blue-bars follow-up using exact old artifact. Assert two tasks share context but not authority. Add exhausted repair, wrong-mean, context overflow, typed-yes, manual-tool serialization and no-inference escalation journeys.
- [ ] **2. Verify RED:** `uv run pytest -q tests/test_planning_v2_journeys.py`; implement the journey fixture transport without stubbing the maintained client, gateway, publication or compiled graph. A broken edge must fail with an observed missing behavior, not be hidden by hand-built success records.
- [ ] **3. Add service fault cases:** execute the PostgreSQL and JetStream selectors below with authorization; kill/restart around each checkpoint/pending write/head/publication/outbox/decision boundary. Full-stack lane uses real app/database/broker and actual sandbox, deterministic model and controlled source. Browser asserts pre-reload/reloaded parity and submits one bound continuation after restart.
- [ ] **4. Verify GREEN:** run all credential-free commands and every authorized selected service lane. Record pass/fail/skipped counts, synthetic boundaries, exact locked versions and blockers. A skipped or unrun lane keeps its gate open.
- [ ] **5. Commit:** `test: qualify persistent planning and repair journeys`.

*Coordinator close 2026-11-23 (Task 19 subplan, demonstrated scopes ONLY — full parent Task 19 qualification stays OPEN): landed via the [task-19 sub-plan](2026-11-21-task-19-integrated-qualification.md) (`status: approved-with-test-database-amendment`, execution baseline `77ae128`, Task 18 code baseline `4a4e3d1`, measured code head `66ea0a3`, docs close `6c5c48a`). Units 19A credential-free lane foundation ACCEPTED (three fix rounds; its PG-regression qualification step stays OPEN for the 19E/19F owners), 19B CLOSED narrower (exhaustion/migration evidence only; item `1b` repeated-fingerprint zero-mint **BLOCKED under 19-D6** — no authorized-source-reuse route invented — item `6b` PG gate stays OPEN, two-process emitter-lock contention deferred to 19F), 19C CLOSED credential-free V2 operation projection/publication, 19D CLOSED narrower (mounted/store presentation at its reviewed scope; its three ordering residuals passed to 19H), 19E FULLY CLOSED at its credential-free static-transport scope, 19F CLOSED narrower (real-PG fences/rollback/restore/pinned render surfaces; item 6 lifecycle cases and credential-hygiene follow-up OPEN; its credential-free `api-tests` hook exit-5 stays an **UNRESOLVED GOVERNANCE EXCEPTION** in `scripts/run_selected_tests.py`), 19G CLOSED narrower (construction-bound provisioner-only lane broker, five real-broker recovery cases through maintained doors with a fixture lane worker; general recorded-only cleanup, maintained-worker scheduling/ACK/lease-expiry and credential-render surfaces OPEN), 19H CLOSED for store/component evidence only — 19D (A) observability + retry behind the existing `decisionPendingRefresh` door closed at store AND real-component level (per-task attribution through the maintained run→task linkage, reload-surviving, honest copy in both door states), (B) single-outcome ordering with an attested gated witness and (C) transition-observed retirement closed AT STORE LEVEL, and 19D fix-round-4's copy/ordering claims REFUTED-then-closed honestly; the `apps/web/tests/full-stack/planning-v2.spec.ts` browser spec was NEVER created and the `planning_v2_*` child-process harness never landed, so parent items 1-3 keep their sandbox/child/browser halves OPEN. Credential-free lane 2,844 (Task 18 close) → **2,890 / 29 / 0** at `66ea0a3` (8 shards, ZERO failures at every unit head; the `2,891` and `2,898` counts each collected uncommitted scratch modules and are recorded as history, never committed-tree evidence); web lane 46 files / **506 tests / 0 failed** with `pnpm typecheck` + `pnpm build` green; Alembic head `planning047` (47 revisions — 19B's single authorized revision, old revision bytes byte-identical), production `planning_v2_enabled = False` untouched, model server `:1212` never touched, PG-REGRESSION exact seven-module run stays `1 failed / 52 passed` with the preserved `plan_invalid` never patched/xfailed/deselected. Whole-subplan merge grade **READY WITH MINORS** for the credential-free scope (0 Critical / 0 Important / 2 Minors, both landed at this close) and **NOT READY** for FULL Task 19 QUALIFICATION. Carried OPEN after Task 19, explicitly NOT closure: the 19E `plan_invalid` PG failure + the `6b` seven-module PG gate, 19B `1b` (needs separately authorized alpha/source-reuse), 19F item 6 + credential hygiene + the exit-5 governance exception, 19G general cleanup rule + maintained-worker recovery + credential surfaces, the actual-sandbox journey (its service start blocked by bind-mount drift; sandbox services never ran) and every Playwright browser journey, plus 18's carried owners (the `exit`-word emitter authorization, the α lossy corrupt-lane shape, the 17B-1/17B-2 web fixture re-pin + v6 presentation mount, 18F optional hardening). Task 20 stays last, behind explicit live/provider authorization. Next: **Task 20** only after these gates are addressed or explicitly deferred.*

### Task 20: Perform authorized live qualification and request acceptance

**Dependencies:** 19. **Deliverable:** one qualified real-provider/sandbox journey and explicit human acceptance, or an honest blocked gate.

**Files:** Create `apps/api/tests/live/test_planning_v2_journey.py`; update `docs/operations/planning-v2.md`, `docs/validations.md`, `docs/roadmap.md` and task-local progress here.

**Interfaces:** `OPENSHIP_LIVE_PLANNING_V2=1` explicitly selects this lane; reuse authorized existing live model/profile/sandbox/source configuration, with fallbacks disabled. No credentials, raw provider payloads or local account paths are committed.

- [ ] **1. Define fail-closed live assertions:** actual traceback retained, immutable corrected source, independently recomputed numbers/decoded image, worker/browser reload, exact prior-artifact follow-up and honest repair exhaustion. A controlled defective source/request can provoke failure, but diagnosis/correction must use the real selected model.
- [ ] **2. Verify selection behavior:** unselected lane skips; selected missing profile/key/service/source fails before paid work. Run selection tests credential-free before requesting service execution.
- [ ] **3. Run only after authorization:** use the live selector below; record actual provider/profile identity, measured usage if supplied, completed evidence and failures without secrets. If prerequisites/authorization are absent, record **not run** and stop at that gate.
- [ ] **4. Request acceptance:** show the real journey and remaining limits to the user. Only after explicit acceptance mark Planning V2 accepted and consider resuming Phase 7B; no automatic roadmap unpause.
- [ ] **5. Commit:** `docs: record planning v2 qualification and acceptance` only with the status the evidence supports.

## Verification commands and gated selectors

Commands run from `apps/api` unless stated otherwise. Use the worktree's locked dependencies (`uv sync --locked` if installation is authorized). Do not borrow an unrelated environment as qualification without recording that limitation.

### Credential-free regression

```bash
uv run ruff check .
uv run pytest -q -m 'not postgres and not provider_live and not full_stack and not jetstream'
```

From `apps/web`:

```bash
pnpm typecheck
pnpm test:run
pnpm build
```

### Real PostgreSQL

Explicit new selector: `OPENSHIP_TEST_PLANNING_V2_POSTGRES=1`, service supplied through `TEST_POSTGRES_URL`. The new fixtures use a uniquely named disposable lane database, bounded connection/lock/statement timeouts and cleanup only of databases they created. Never point them at the Dev Stack or production database. Unselected fixtures skip; selected missing prerequisites fail.

```bash
OPENSHIP_TEST_PLANNING_V2_POSTGRES=1 uv run pytest -q -m postgres tests/integration/test_session_checkpoints_postgres.py tests/integration/test_session_ownership_postgres.py tests/integration/test_task_continuation_postgres.py tests/integration/test_planning_v2_migration_postgres.py tests/integration/test_session_restore_postgres.py
```

Required evidence: two-process ownership, same-transaction fence/head/pending writes, expiry before takeover, cancellation/archive, process death and restore. SQLite/in-memory savers cannot substitute.

### JetStream

New selector: `OPENSHIP_TEST_PLANNING_V2_JETSTREAM=1`; requires disposable PostgreSQL, authenticated `TEST_NATS_URL`, `TEST_NATS_AUTH_FILE` with mode 0600 and a lane-owned installation/stream prefix. No production stream purge or shared-consumer deletion.

```bash
OPENSHIP_TEST_PLANNING_V2_JETSTREAM=1 uv run pytest -q -m jetstream tests/integration/test_planning_v2_jetstream.py
```

Prove duplicate/out-of-order delivery, stale transport generation, final-answer/outbox loss, wait acknowledgement and successor command recovery with no duplicate committed model/tool effects.

### Full-stack with deterministic model and actual sandbox

New selector: `OPENSHIP_FULL_STACK_PLANNING_V2=1`; reuse existing full-stack operator-supplied sandbox profile snapshot/gateway and disposable PostgreSQL/NATS prerequisites, validated in the runbook. The selector never silently synthesizes a sandbox if the real service is missing.

```bash
OPENSHIP_FULL_STACK_PLANNING_V2=1 uv run pytest -q -m full_stack tests/full_stack/test_planning_v2.py
```

The harness provisions only lane-owned accounts/conversations, starts its own app/worker processes, and invokes the browser leg from `apps/web` against those processes:

```bash
OPENSHIP_FULL_STACK_PLANNING_V2=1 pnpm test:e2e:full-stack -- tests/full-stack/planning-v2.spec.ts
```

Supply `OPENSHIP_FULL_STACK_URL` / `OPENSHIP_FULL_STACK_API_URL` and ephemeral browser account/conversation configuration through the environment as in the existing harness. The selected browser test fails if its harness configuration is absent; no quiet skip earns qualification.

### Real model and sandbox

```bash
OPENSHIP_LIVE_PLANNING_V2=1 uv run pytest -q -m provider_live tests/live/test_planning_v2_journey.py
```

Existing v5 live tests are not v6 proof. This lane has no model/source/sandbox transport stubs; independent backend verification is still mandatory. Selected missing prerequisites fail before dispatch.

## Acceptance coverage and rollout gates

| Spec acceptance lane | Owning tasks | Gate |
| --- | --- | --- |
| Session/graph and continuing messages | 3–7, 19 | Credential-free plus PostgreSQL restart |
| Discuss/clarify/approve/follow-up with earlier files | 5–8, 14, 19 | Integrated journey and actual staging |
| Maintained client/gateway/graph repair | 9–11, 14, 19 | Synthetic transport integration, then actual sandbox |
| Independent goal verification | 13–14, 19–20 | Wrong mean cannot pass |
| Attempts/no-progress/deterministic escalation | 12, 14–15 | No automatic fourth or paid escalation |
| Allowances and idempotent linear grants | 12, 15 | Exact base/boundary/multi-run assertions |
| Cross-run terminal-origin handoff | 15–16 | Duplicate/crash/policy race |
| PostgreSQL checkpoint ownership | 4–5, 16, 19 | Real DB, both saver paths |
| Durable waits and long idle time | 6–7, 12, 15–16 | Restart without consent inference |
| Broker/runtime replay | 7, 16, 19 | Authenticated real broker |
| API/UI parity and untrusted text | 11, 17, 19 | Unit/type/build plus browser reload |
| Migration/retention/restore | 1–2, 10, 12, 15, 18 | Populated upgrade and coordinated restore |
| Full context/security/provider privacy | 3, 6, 8–9, 17–19 | Scope denial/context admission/secret checks |
| Qualified provider + real sandbox | 20 | Separately authorized live evidence |

**Cutover order:** schema 039–043 → saver setup and compatible readers → retention protection → gated v6 runtime with all non-live gates evidenced → explicit live qualification in an isolated operator-authorized lane → user acceptance → deliberately enable production v6 admission for eligible conversations. Test/live harnesses explicitly enable their isolated v6 app; that does not enable the production gate. New eligible sessions use v6; legacy bootstrap waits for an idle boundary. Disabling admission is not checkpoint downgrade, session deletion or permission to reopen a v5 cursor.

**Risk stop points:** do not weaken the spec to get a test green. Saver transaction incompatibility blocks shared threads; unsupported validation blocks verified completion; missing bytes/head blocks execution; uncertainty blocks automatic repair; hard caps block continuation; absent live authorization blocks acceptance claims.

## Plan self-review

- [x] Spec §§4–7 mapped to identity, reducers, actual saver transactions, admission, runtime and replay tasks.
- [x] Spec §8 mapped to distinct episode/task/hard limits, active time, exact base values and independent grants.
- [x] Spec §§9–11 mapped to completion certainty, bounded sanitization, failed publication, source lineage, independent checks, same-step repair and successor handoff.
- [x] Spec §§12–14 mapped to payload changes, browser reload, additive migrations, retention/restore and separately selected qualification lanes.
- [x] Review Focus conditions each have an owning test; cross-task interfaces and public version names are explicit.
- [x] No compaction, new scheduler, broader sandbox authority or reinterpretation of legacy configuration included.
- [x] Human implementation-plan review and execution-method choice: subagent-driven, implementation on GPT-6 Luna, review on Beam Free.
- [ ] Product implementation, all qualification gates and user acceptance.

**Execution handoff:** the user selected **subagent-driven** execution, with sequential task implementer/reviewer gates and a final branch review, because stale checkpoint or continuation mistakes could duplicate paid/executable work. Implementation dispatches use GPT-6 Luna; task, fix and final reviews use Beam Free. Native execution is not selected.
