# V6-Native Agent Completion — Integration Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Integrate the original master plan's delivered foundations into one working agentic system: discuss, clarify, plan, approve, execute, inspect, independently verify, repair, continue, reach END, restart and reuse earlier evidence in the same conversation.

**Architecture:** Keep the delivered session, ownership, guarded checkpointer, inbox, queue, relay, gateway, artifact, input-binding, sandbox-report, source-lineage, accounting, decision, successor, verification, repair, projection, retention and restore foundations. Replace only the integration seams that prevent them from forming one agent: the nested in-memory task bridge, the split executable plan contracts, the prompt-only evidence catalog, the assessment-to-task fallback and fixture-seeded continuity tests. Establish a connected walking skeleton first and extend it vertically; every task must leave the highest available connected gate green.

**Tech Stack:** Existing Python, FastAPI, SQLAlchemy/Alembic, LangGraph, PostgreSQL, JetStream, OpenSandbox, Vue/Pinia, Vitest and Playwright. Keep locked dependencies: LangGraph `1.2.12`, checkpoint `4.2.0`, PostgreSQL saver `3.1.2`; no upgrade is required.

**Spec:** [V6-native agent completion](../specs/2026-11-23-v6-native-continuity-completion-design.md), approved for planning (revision 2), together with the [original design](../specs/2026-11-13-planning-v2-conversation-continuity-and-python-repair-design.md), its approved scope amendments and the [master plan](2026-11-13-planning-v2-conversation-continuity-and-python-repair.md). The master requirement is a connected system, not independently accepted subsystems.

**Status:** Revision 5 scope-narrowing handoff (2026-12-01) — Tasks 0–6 remain as the completed/staged foundation; **Tasks 7–12 are superseded on 2026-12-01** by [2026-12-01-v6-deliverable-continuity-plan.md](2026-12-01-v6-deliverable-continuity-plan.md) (active deliverable MVP) and [2026-12-01-v6-post-mvp-hardening-backlog.md](2026-12-01-v6-post-mvp-hardening-backlog.md) (deferred hardening backlog).
Tasks 0 and 1 are the completed foundation; Task 1 completion is recorded per
the user's current direction. Active work starts at **Task 2**, not Task 0.
Tasks 2–12 are not claimed implemented or qualified by this revision.
Original planning baseline `297b30b` and historical evidence remain history.
This revision changes the plan only; it starts no agents, services or product work.

**Evidence handoff:** The detailed [execution ledger](../../../.superpowers/sdd/2026-11-23-v6-native-continuity-completion/progress.md)
records Task 0's close and Task 1's full fix history. Task 1 is now **closed** at
commit `ca615ae` (`fix: keep the remaining PG7 lanes current at the installed
head`): the round-8 staged fixes were reviewed by diff, the controller measured
PG7 on the authorized dev-stack lane at **1 failed / 52 passed** (base parity;
sole red the preserved composed-worker gate owned by Task 2), the credential-free
lane stayed 2926/29/326/0, and natural hooks passed. The ledger carries the
close line. Active work starts at **Task 2** against head `ca615ae`.

Task 2 is **closed** at commit `a2dd5f1` (`refactor: unify the native executable
plan contract`, five fix rounds): the controller measured API 2973/29/0 exit 0,
CGALL(2) 16, PGALL(2) 56/0 on the committed tree. Two narrow residues are recorded
debt, not silent acceptance: **D1** the goal-binding parser mis-binds a false
"named X" output key and truncates hyphenated keys instead of preserving or
abstaining — owner **Task 3**, which must close it in its first fix round while
extending the same inference machinery; **D2** `test_approval_digest_matches_execution`
still aliases `read_plan`'s digest instead of observing approval==executed==verified
through the real doors — owner **Task 6**, which owns the plan-confirmation approval
path and must rewrite that test against the real doors. Task 3's BASE is `a2dd5f1`.

Task 3 is **closed** at commit `2632b43` (`fix: read stage evidence outside the
ownership transaction`, five fix rounds plus one controller-endorsed convergence
round): the controller measured CGALL(3) 35/0, PGALL(3) 56/0, API 3008/29/0 exit 0
on the committed tree. One residue is recorded debt, not silent acceptance: **D3**
the default-ceiling dispatch-charge refusal proof — under the one-attempt-per-step
shape with plan cap equal to the step ceiling no default ceiling is exhaustible, so
the product-observed refusal must be demonstrated through **Task 5**'s repair
accounting; default-episode continuation stays Task 6's and P27 process-restart
evidence Task 7's. Task 4's BASE is the commit carrying this handoff.

**Revision 4 mid-flight review amendment (2026-11-25 — Task 4 onward only):**
Tasks 0, 1, 2, and 3 and their closed records above are **immutable** and
unchanged. Task 4 is currently in progress on disk (round-1 ability matrix
landed in `tests/test_v6_native_abilities.py`, `fixtures/planning_v2/ability_transports.py`,
`v6_verification.py::_committed_observation`, and `sessions/{admission,history}.py`).
A full codebase audit against the master plan's two ultimate goals—(1)
persistent conversation continuity across the entire conversation lifecycle and
(2) automatic, anytime invocation of reasoning and planning to judge evidence
and decide next actions—exposed six concrete integration defects (**D7–D12**,
recorded in [spec revision 3, §12](../specs/2026-11-23-v6-native-continuity-completion-design.md#12-revision-3-amendment-2026-11-25-full-continuity-and-anytime-autonomous-reasoning),
which amends the revision-2 spec cited in the frozen header above).
Revision 4 modifies **only Task 4 and later** (plus Task 4+ shared interfaces,
cumulative gate manifests, crosswalk rows, and close checks) to wire every
missing seam from the branch's 350+ historical commits before Task 4 closes and
Tasks 5–12 proceed. No implementation, service run, or agent dispatch occurs
during this plan/spec update.

**Revision 5 scope-narrowing handoff (2026-12-01):**
Tasks 0–6 delivered the core v6 foundation, but the remaining multi-run,
hardening, and legacy-deletion scope (Tasks 7–12) prevented end-to-end delivery.
Active implementation now moves to the narrowed 1-conversation-1-`run_id`
deliverable plan ([2026-12-01-v6-deliverable-continuity-plan.md](2026-12-01-v6-deliverable-continuity-plan.md),
spec [2026-12-01-v6-deliverable-continuity-scope-design.md](../specs/2026-12-01-v6-deliverable-continuity-scope-design.md)).
All deferred hardening, multi-run grant accounting, legacy removal, and
full-stack/live gates from Tasks 6–12 & 20 are preserved in
[2026-12-01-v6-post-mvp-hardening-backlog.md](2026-12-01-v6-post-mvp-hardening-backlog.md).

**Scope of qualification:** Tasks 2–12 close non-live continuity for newly
created conversations only. Original Task 20 (authorized real-provider
qualification and explicit human acceptance) remains a separate, named gate.
Phase 7B stays paused until that acceptance; no automatic rollout follows.

## Review focus for the remaining integration

- A repaired task must survive its own END, process restart and exact-artifact
  follow-up in **one** journey — Tasks 6/12, not unrelated successful tests.
- A materially changed plan cannot inherit old approval, verification or extra
  budget — Tasks 2/5/6.
- Execution continuation, repair-cycle grants and episode successors are
  independent; guidance and ordinary messages grant none — Task 6.
- Missing bytes, duplicate filenames and manual outcomes preserve identity and
  serialization rather than inheriting producer authority — Tasks 3/4/8.
- A checkpoint/publication race or late pending write must not duplicate
  effects, accept a foreign writer or hide an unqualified residual — Tasks 7/11.

## 1. Strategy: vertical slices behind one connected gate

The previous sequence landed many horizontal layers while the actual
application→worker→planner→gateway→verifier→END→follow-up path stayed broken.
This plan reverses that order. Task 1 supplied the connected G0 spine. The
remaining tasks extend that same application/worker path into the complete
agent rather than adding independently accepted subsystems.

### 1.1 Gate ladder

| Gate | Level | Controlling command / evidence |
| --- | --- | --- |
| G0 | Completed spine; separately labeled CF and guarded-durable evidence | `tests/test_v6_native_connected.py` plus `tests/integration/test_v6_native_durable_g0_postgres.py`: two turns, one root thread, no nested task graph, invalid interpretation no dispatch |
| G1a | Connected CF plan → real gateway → verify → verified `END` | Same connected module: product-created task/plan/attempt/operation/verdict; no seeded success rows |
| G1 | G1a plus restart → earlier-artifact follow-up and inspected-evidence answer | Same connected module plus the follow-up cases |
| G2 | Connected CF ability matrix | `tests/test_v6_native_abilities.py`: every model-selectable capability through one path; operator/manual abilities through their doors |
| G3 | CF plus owned PostgreSQL: each G3 property's connected/service-adjacent cases as they land | PG connected/replay/continuation/lifetime modules; repair/waits/accounting/replay/lifecycle/secrecy |
| G4 | Owned real services and mounted browser | `tests/integration/test_v6_native_jetstream.py`; `tests/full_stack/test_planning_v2.py`; `apps/web/tests/full-stack/planning-v2.spec.ts` |

The ladder is cumulative. A task is **GREEN** only when its unit RED/GREEN is
satisfied **and** every connected case that already exists at its level or below
is rerun green. A task may add connected cases; it may not remove, skip, deselect
or replace one. A red existing case leaves the task **OPEN**, even if every unit
test passes. `G1a` is not a substitute for `G1`, and no lower gate closes a
property whose required level is higher.

The only predeclared transition is Task 2's retirement of the temporary
`task_path_not_ready` assertion after its reviewed verified-END replacement
passes. That is not permission to remove any retained safety assertion or
later connected case. CF G0's explicitly disclosed in-memory stand-in is not
durability proof; keep its production `GuardedPostgresSaver` companion selected.

### 1.2 What every connected test may and may not do

Allowed setup data: test users/accounts, projects, conversations, uploaded
input artifacts, static model scripts and maintained transport doubles.

Forbidden substitutes: `TaskRecord`, `TaskPlanRecord`, attempts, operations,
source versions, verification reports, decisions, grants, successor runs, or a
`TaskSummaryV2` composed as a fixture success. A connected test must observe
these rows/effects being created by the real planner, dispatcher, publisher and
verifier.

A capability transport double may replace only external I/O (model SDK, HTTP,
connector, sandbox process). It may not replace admission, graph routing, plan
validation, gateway dispatch, publication or verification.

### 1.3 Why this plan will not repeat the last failure

- Task 1's completed G0 and bridge removal remain regression gates.
- Task 2 makes the real
  writer→executor→verifier→END path green; Task 3 makes restart and
  earlier-artifact continuity green.
- No task closes a property whose required level has not been observed.
- The parent close explicitly enumerates the never-landed Task 19 harness,
  process and browser files and cannot call the work complete without them.
- The progress ledger records `implemented`, `connected at G0-G4`, and
  `service/live` separately. A lower state never implies a higher one.

### 1.4 Controlling original-master journey

Task 6 first proves this as connected CF with external transports only;
Task 12 repeats it on the owned real stack and authenticated browser:

```text
fresh conversation → discuss → clarify replies in FIFO order
→ review and approve exact canonical plan
→ actual Python KeyError → retained report → fresh diagnosis
→ immutable corrected source → independently verified result → graph END
→ terminate/restart worker and reload browser
→ same conversation, new task: blue bars using exact retained data
→ independently inspect the changed output → verified END
```

At an episode boundary, the user submits a bound authenticated continuation;
there is no silent renewal or widened default. All task/plan/attempt/operation/
verdict/decision/successor rows are product-created. The one case records the
same session/root thread throughout, terminal origins unchanged, monotonic
usage/source/attempt history, distinct follow-up task authority, no repeated
completed operations and exact staged artifact digests. Separate chart,
repair, continuation and reload successes cannot replace this case.

## 2. Reuse and replacement map

| Existing component | Plan treatment |
| --- | --- |
| `runs/sessions/{models,ownership,admission,checkpointer}.py` | Reuse. Bind the single graph to the session owner/fence and guarded saver. |
| `runs/sessions/{stages,reconcile}.py` | Reuse. Extend input receipts and replay reconciliation; do not add another persistence layer. |
| `runs/inbox/`, `runs/queue.py`, `messaging/relay.py` | Reuse. Add new-generation exclusion and successor delivery through the maintained doors. |
| `execution/{gateway,publication,python_publication}.py`, `artifacts/` | Reuse as the only dispatch/publication path. |
| `workspace/`, `runs/tasks/inputs.py`, `execution/admission.py`, `sandboxes/tool.py` | Reuse exact artifact discovery, binding, staging and dispatch checks. |
| `sandboxes/{client,reports,diagnostics,outputs,source_versions}.py` | Reuse typed reports, bounded diagnostics and source lineage. |
| `runs/tasks/{allowances,v6_clock,clock}.py`, `runs/budget.py` | Reuse cumulative allowance/active-time semantics. |
| `runs/tasks/{v6_decisions,continuation}.py` | Reuse typed decisions, grants and successor admission. |
| `runs/tasks/{checks,v6_verification}.py` | Reuse criterion evaluators and byte/provenance checks. |
| `runs/tasks/{v6_projections,repair}.py`, `runs/sessions/projections.py` | Reuse projections and repair algorithms. |
| `events/retention.py`, `workspace/maintenance.py`, `runs/sessions/restore.py`, `chat/lifecycle.py` | Reuse retention/restore policy and consistency reporting. |
| Existing tests | Keep current safety tests; retire only compatibility-only tests with a reviewed replacement map. |

Do not rebuild these. Replace only:

- `runs/task_graph.py` as a nested runtime engine (extract algorithms).
- `Clients.task_turn` / `invoke_task_lifecycle` bridge.
- Split `TaskPlan` / `TaskPlanV2` executable contracts.
- Prompt-only evidence list.
- Fixture-seeded task/plan/verdict journeys.
- Per-ability graph nodes or a second planner/dispatcher.

## 3. Global constraints

- V6 only for the new agent runtime: no v5 fallback, no run-local in-memory task
  graph, no checkpoint conversion, no compatibility adapter that executes v5.
- Initial qualification uses **new conversations only**; preserve old
  conversations, jobs, checkpoints and artifact bytes unchanged.
- Runtime generation is `v6-native-1`, graph version `6`, state version `2`;
  older graph-6 state is not compatible.
- Keep `planning_v2_enabled=False` in source and ordinary deployment defaults.
  Disabled admission blocks; it never chooses an older graph.
- Reuse the maintained model runner, gateway, queue, outbox, artifact store and
  authority/accounting ledgers. No second scheduler, gateway or tool-outcome
  store.
- Preserve the original non-goals: no generated host validators, shell
  authority, dependency installation, added sandbox network/credential
  authority, active-task steering, dynamic nodes or product parallel agents.
- Full admitted history, normalized tool exchanges and provenance; no last-N
  window, summary, silent clipping or provider fallback on context overflow.
- Current context/evidence is not an execution grant. Recheck scope, readiness,
  digest and current policy at reads/dispatch; missing bytes stay missing.
- One canonical plan writer/reader/verifier; backend-assigned task IDs, exact
  revision/digest approvals and immutable historical revisions.
- Base task allowances remain `(32 steps, 64 tool calls, 128 model turns, 256
  generation attempts)` with `48,000` output-token reservation and `4,000`
  per-request output. Default repair cycle remains **three total automatic
  attempts**. Repair attempts, episode limits and per-turn provider retries are
  independent dimensions; never substitute one for another.
- Preserve the current default `LoopLimits` episode sizing unless an operator
  admits a larger episode. Multi-generation mechanics use an explicitly pinned
  scenario; default-sized work that exceeds an episode continues only through an
  authenticated bound continuation.
- No automatic replay of uncertain work, inferred consent, terminal-run
  reopening, duplicate grants or paid escalation after exhausted work.
- Renewable allowances are `base × (1 + approved_continuations)`, never
  compounded or reset. Episode-only continuation spends remaining authorized
  work; it adds no task block. General Continue adds no repair cycle.
- Keep 24-hour decision expiry, 256 KiB combined diagnostic capture and 16 KiB
  model-visible failed envelopes including references. Failed/timeout/oversize
  Rayloc redaction discards diagnostics, not known completion/exit facts.
- Test model responses are static, with live SDK construction poisoned. No
  credential-free or service qualification contacts the manual model server at
  `127.0.0.1:1212`; live-provider acceptance is separately authorized. No
  service start, live call, dev migration or activation is authorized by plan
  approval alone.
- Existing user authorization (ledger R13/R14) permits the Dev Stack's
  PostgreSQL 15, JetStream and OpenSandbox service lanes using static model
  transport. Use the root `.env` and maintained
  `./scripts/openship-stack -e dev --sandbox start` only within that scope.
  Never print/copy secrets, migrate manual-QA `openship`, alter its running
  services or treat this authorization as live-provider/activation permission.
  Rewriting this plan starts none of those services.
- PostgreSQL tests use process-env `TEST_POSTGRES_URL`, existing `openship_test`,
  and owned `planning_v2_test_<32 hex>` schemas via
  `tests/fixtures/planning_v2/pg_scope.py`; never CREATE/DROP databases or target
  manual-QA `openship`.
- Every pytest invocation inherits
  `PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py'`;
  ordinary lane discovery must not touch services.
- Never run two full API lane sweeps concurrently; allow at least 600000 ms for
  a sweep. Web measurements use `pnpm test:run`, never watch mode.
- New migrations only; applied revision bytes remain unchanged. Task 1 alone
  owns the initial schema revision; later schema needs require a recorded plan
  amendment.
- Explicit-path staging and fresh scanned message files; natural hooks and
  staged secret scan must pass. Do not bypass a broken test gate or suppress an
  observed failure.
- Preserve historical results, including the PG `plan_invalid` failure and the
  exit-5 hook exception, until their owning units produce replacement evidence.
- Update this plan with each unit's commit, RED/GREEN evidence, gate level,
  review verdict, blockers and remaining criteria. Partial progress never closes
  P01-P28.
- No push, merge, unrelated work deletion or cleanup of the user's old
  conversations.

## 4. Shared interfaces

Define each name once and import it. Do not create interchangeable dictionaries.

### 4.1 Task 1: runtime boundary and spine

- `RUNTIME_GENERATION = "v6-native-1"`; `STATE_VERSION = 2` in
  `runs/sessions/eligibility.py`.
- `require_native_conversation(db: Session, *, conversation_id: UUID) -> Conversation`;
  `native_conversation_predicate() -> ColumnElement[bool]`. The former validates
  and refuses; it never imports or creates a session.
- `ExecutionConfigV6` gains required `runtime_generation: Literal["v6-native-1"]`;
  a native session must have graph 6/state 2 and match its eligible conversation.
  Update every current `ExecutionConfigV6` constructor in source and tests
  (Task 1's own search; Task 0's inventory lists the affected test modules);
  legacy graph-6 fixtures that represent old sessions use a non-native value and
  are covered by the exclusion proof, never admitted.
- `build_conversation_graph(checkpointer: BaseCheckpointSaver, *, runtime_factory: Callable[[], SessionRuntime]) -> CompiledStateGraph`
  remains the sole current agent factory.
- `Interpretation` in `runs/nodes/interpretation.py`:
  `classification: Literal["informational","clarification","task","blocked"]`,
  explanation, citation tokens, missing-information fields. Invalid envelopes are
  refusals, never `Interpretation("task")`.
- Each node module exports
  `build_nodes(*, runtime_factory: Callable[[], SessionRuntime]) -> dict[str, Callable[[ConversationGraphState], dict]]`.
  Nodes perform owned ledger transitions, then return serializable deltas.
- `SessionRuntime` keeps the existing claim/execution/model config/session
  factory/scoped clients. Task 2, not the completed Task 1, adds
  `run_stage(context: StageContext, *, key: StageKey) -> StageResult`.

### 4.2 Task 2: canonical plan

- `TaskPlanV2` is extended in place; no `TaskPlanV3`:
  `schema_version=2`, `task_id`, `revision`, `goal`, `summary`, `constraints`,
  `steps`. Canonical digest is SHA-256 over canonical JSON excluding any computed
  digest field. Status lives in the ledger.
- `TaskStepV2`: `id`, `title`, `intent`, `dependencies`, optional
  `capability: CapabilityRef | None`, optional `profile_id`, `input_bindings`,
  `output_aliases`, `completion_criteria`. A step that selects a capability must
  select a model-selectable admitted one; a result-only step declares no
  capability and must derive its verified outputs from declared inputs.
- `PlannedInput` has backend-derived `binding_id`, artifact citation token and
  nonempty reason. Derive the binding ID from task/revision/step/artifact/digest;
  materialize authority through the existing binding door before dispatch.
- `StepOutputRef(step_id: str, alias: str)` is a tagged selector, not an artifact
  UUID. Criterion evidence accepts existing `EvidenceBinding` or a
  `StepOutputRef`; the verifier resolves selectors to committed outputs.
- `ArtifactInputDraft(kind="artifact", artifact_token: str, reason: str)` is
  the model's existing-artifact selector; validation produces `PlannedInput`.
  `StepOutputInput(kind="step_output", output: StepOutputRef, reason: str)` is
  the strict alternative retained in canonical `TaskStepV2.input_bindings`.
  Both require a nonempty reason. `StepDraft.input_bindings` accepts the two
  draft alternatives; canonical bindings accept `PlannedInput|StepOutputInput`.
  A future-output selector carries no artifact/binding UUID: resolve it only
  after its earlier dependency is committed and verified, then materialize the
  exact consumer authority row. Do not rewrite canonical plan bytes/digest
  when materializing that row. Forward/self/cyclic, undeclared-alias or failed/
  skipped producer selectors refuse.
- `PlanDraft` / `StepDraft` mirror model-controlled fields but exclude task IDs,
  digests, ledger status and binding IDs; capability selection is an admitted,
  model-selectable ID. Reject unknown fields, cyclic/unordered dependencies,
  duplicate IDs/aliases, foreign inputs, operator-only capabilities and
  unsupported criterion kinds.
- Draft criteria select evidence by catalog token or `StepOutputRef`; the
  validator resolves known tokens to backend-owned `EvidenceBinding` values.
  A future output remains a selector until verification. Never require or
  accept a model-minted output UUID, authority row or verdict.
- `validate_plan_draft(draft: PlanDraft, *, task_id: UUID, revision: int, execution: ExecutionConfigV6, catalog: EvidenceCatalog) -> TaskPlanV2`
  in `runs/tasks/inference.py`.
- `canonical_plan_bytes(plan: TaskPlanV2) -> bytes` in
  `runs/tasks/v6_contracts.py` supplies the one encoding. Store exactly those
  bytes; hash those bytes for approvals, reads and verification.
- `resolve_step_outputs(db, *, task_id: UUID, plan_revision: int, step_id: str) -> dict[str, EvidenceBinding]`
  in `runs/tasks/v6_verification.py`; only committed owned outputs resolve.
- Reuse the existing revision writer and progression algorithms. A revision
  preserves stable executed step IDs, immutable earlier canonical bytes and
  task-wide usage. Changed inputs/goal/profile/approach require visible revision
  and applicable approval; invalidate affected descendants' verification only.
  Task 2 owns revision data/invalidation; Task 6 owns graph approval/resume.

### 4.3 Tasks 2 → 3: one stage context and evidence contract

Task 2 creates these shared types, `build_stage_context`, `commit_stage_input`
and `SessionRuntime.run_stage` for the initial admitted upload → result path.
Task 3 extends the same implementation to earlier tasks, all scoped evidence,
manual results and exact receipt reconstruction. No Task 2 import may depend
on a nonexistent Task 3 implementation or a fixture-built production catalog.

- `StagePurpose = Literal["interpret","answer","plan","execute","verify","diagnose"]`.
- `StageContext` in `runs/sessions/context.py` is frozen and contains
  `request: ModelRequest`, `catalog: EvidenceCatalog`, `input_digest: str`,
  `evidence_digest: str`, `model_binding: str`, `entry_ids: tuple[UUID, ...]`,
  `input_frontier: int`.
- `build_stage_context(db: Session, *, state: ConversationState, runtime: SessionRuntime, purpose: StagePurpose, input_ref: str | None = None) -> StageContext`.
  The request has already passed context-size admission.
- `EvidenceRef` in `runs/sessions/evidence.py`: `token`, kind
  `artifact|operation|message|report`, record UUID, optional digest,
  availability `metadata|inspected|missing`, producer run/operation IDs. Tokens
  are typed and origin-bound; artifact/report tokens include the immutable
  digest; operation tokens include the result digest; message tokens include the
  message UUID.
- `EvidenceCatalog.refs: tuple[EvidenceRef, ...]` with unique token identity;
  `EvidenceCatalog.require(token: str, *, inspected: bool = False) -> EvidenceRef`
  raises typed `EvidenceReferenceError` for unknown/stale/foreign/insufficient
  evidence.
- `commit_stage_input(db: Session, *, key: StageKey, context: StageContext) -> str`
  in `runs/sessions/stages.py` appends an immutable input receipt to the existing
  stage ledger. It records entry/evidence references, digests, frontier, plan
  identity and model binding, not credentials or a second transcript. The
  receipt is distinct from a completed generation result.
- `build_stage_context(..., input_ref=...)` reconstructs exactly that admitted
  snapshot and checks its digests before reuse.

### 4.4 Tasks 4–7: unified runtime stage, anytime reasoning/re-planning, repair, waits, replay

- **Task 4 — generalized canonical planning & unified stage/history continuity:**
  - `validate_plan_draft` in `runs/tasks/inference.py` supports drafting and
    validating **all seven maintained criterion families** (`json_shape`,
    `required_keys`, `numeric_value`, `row_count`, `date_coverage`,
    `image_structure`, `semantic`) over both published artifacts (`StepOutputRef`)
    and committed observation payloads (`operation`), without requiring an
    artificial `"under key X"` regex or fake sidecar CSVs for non-CSV criteria.
    CSV-derived `numeric_value` expectations still recompute from admitted bytes
    (never a model-supplied target), unsupported semantic predicates still
    abstain (`needs_input`), `validate_plan_draft` directly enforces
    `definition.model_selectable`, and `SemanticCriterion._bounded_reviewed_predicate`
    deduplicates evidence bindings by `(binding.kind, binding.ref, binding.selector)`
    so two future `StepOutputRef` bindings (`ref=None`) do not collide.
    `TaskStepV2` gains optional `intent: str | None = None` (omitted from
    `canonical_plan_bytes` when `None` so existing canonical plan digests stay
    byte-identical).
  - `SessionRuntime.run_stage(context: StageContext, *, key: StageKey, ...) -> StageResult`
    in `runs/sessions/runtime.py` becomes the single model-invocation door for
    every reasoning/planning/execution/diagnosis/synthesis stage: wires
    `RunBudget` and `model_turn_ordinal` into `run_model_turn`, enforces
    post-prompt `require_request_within_limits` and
    `loop_limits.max_output_tokens_per_request`, runs
    `mark_uncommitted_generation_dispositions`, and handles distinct input vs
    result stage keys via `load_committed_stage` / `commit_stage_result`
    (staged boundary: Task 4 wires `run_stage` over existing `stages.py`
    receipts; Task 7 compacts `commit_stage_input` to drop serialized
    `ModelRequest` payloads and hardens post-response replay reconstruction).
  - `EvidenceCatalog` (`runs/sessions/evidence.py`) includes prior-run admitted
    messages/operations, observation-only succeeded operations
    (`output_artifact_ids == []`), failed operations and `report` refs, and
    marks missing/unreadable prior artifacts `availability="missing"` without
    aborting unrelated work; `sessions/admission.py` removes the silent
    16-artifact truncation; `render_stage_prompt` preserves `[inspected]` on
    message refs.
  - `runs/nodes/execution.py` persists normalized assistant tool calls and
    committed tool results to `RunTranscriptRecord`, `SessionEntry`, and
    `ConversationGraphState.entries`, passes `StageContext` (with prior tool
    outputs, `EvidenceCatalog`, `step.title`/`intent`, bindings, aliases, and
    connectors) to `task_step`, wires `bind_workspace_reads_for_step` and
    `_project_gateway_refusal`, enforces live tool policy (`_policy_enabled_ids`)
    and `task_tool_definitions`, and fixes v6 `profile_id` selection in
    `sandboxes/python_tool.py` and `execution/admission.py`.
  - `runs/sessions/history.py::read_session_delta` preserves assistant
    `tool_calls` messages paired with origin-qualified `tool` results and strips
    provider-private `continuation` safely outside checkpoint state.
    `runs/sessions/context.py::build_session_context` separates inbox
    `input_frontier` from `SessionEntry.sequence` (`applied_entry_sequence`) so
    active-episode tool outputs stay included while later queued user messages
    stay excluded without sequence-space collisions, and callers pass
    `active_run_id=runtime.run_id` explicitly.
  - Terminal run completion/failure/timeout (`worker.py`), cancellation
    (`service.py::request_cancel`, also updated to resolve bound tasks via
    `task_for_run`), and terminal lease expiry (`queue.py::reconcile_expired`,
    distinct from non-terminal undispatched re-queue) release the live
    `SessionOwner` to `disposition="idle"` in canonical lock order
    (`project -> conversation -> session -> run -> job`) **before** any fence
    bump (no-op when `owner_run_id != run.id`). `import_manual_outcome` is
    invoked from production under session ownership and supports multi-operation
    and failed manual runs.
- **Task 5 — anytime post-step reasoning, dynamic re-planning, synthesis and bounded repair:**
  - `assess_next` (and `switch` router) in `runs/nodes/reasoning.py` (or
    `runs/nodes/repair.py`) runs after `verify` over `StageContext` and
    deterministic v6 `select_action` to choose `execute | repair | revise | wait | finish | stop`.
    Extend `StagePurpose` in `runs/sessions/context.py` with `"assess"` and
    `"synthesize"`.
  - `revise` routes back into `draft_plan` at `revision = current_revision + 1`
    using a fresh `StageContext` (never replaying `interpret`'s stale
    `stage_input_ref`) and `classify_revision` adapted to `TaskPlanV2`
    (`repair | material | expanded_scope`), preserving unaffected verified
    steps in `publish_plan` (`task.verified_steps_json`), invalidating only
    affected descendants, and gating `material` (Copilot) and `expanded_scope`
    (Auto and Copilot).
  - `synthesize_answer` produces an evidence-backed final answer over committed
    tool outputs (replay-guarded via `StageKey`), replacing `finish_task`'s
    canned template. Unverified stops use `completion_stop_v6` (`TaskStopV6`).
  - Bounded envelope correction (`_correction_prompt`, bounded by `corrections`
    and task/run budget) applies to `interpret`, `draft_plan`, and `assess_next`,
    with distinct truthful refusal codes (`interpretation_invalid`,
    `evidence_reference_invalid`, `plan_invalid`).
  - `_emit_repair_exhausted` and `_settled_failure_repair` are extracted out of
    `runs/task_graph.py` into maintained v6 modules before Task 10 deletes
    `task_graph.py`.
  - Cursor vocabulary in `runs/sessions/state.py` names `run_id`, optional
    `task_id`, `plan_revision`, `step_id`, `attempt`, `stage_key`, `decision_id`,
    `stage`, `stage_input_ref`; no permission grants or database/client objects.
  - `RepairDisposition` in `runs/tasks/v6_contracts.py` covers
    `repair | revise | needs_input | repair_exhausted | repeated_failure_pair | allowance_wait | blocked | uncertain`.
  - `no_progress_signature(report: PythonExecutionReportV1, *, input_digests: tuple[str, ...]) -> str | None`
    in `runs/tasks/repair.py`. Hash task/step, input digests, outcome, exit
    code, exception type and sanitized exception message; exclude source/version
    IDs, filenames, line numbers and per-attempt identities. Missing diagnostic
    facts return `None`. Use only for early stop, never for evidence reuse or
    authority. Keep `failure_fingerprint` source-aware for freshness/integrity.
- **Task 6 — full waits, 6-dimension grants, and real-checkpoint successor handoff:**
  - Waits use extended `TaskDecisionRequestV2` (all 7 kinds:
    `plan_confirmation | clarification | configuration | recovery | execution_continuation | repair_cycle | combined_continuation`,
    plus optional safe `prompt`/`diagnosis`), `TaskDecisionCommandV2` (all 12
    actions handled in `apply_task_decision_v2`), and `TaskDecisionResultV2`.
    Resume supplies only the validated committed identity via `Command(resume=...)`.
  - `runs/tasks/allowances.py` and `v6_clock.py` preserve the anti-tamper guard
    against ungranted `row.count` mutation (rejecting any `row.count` exceeding
    `1 + execution_continuation_grant_count` so `test_persisted_allowance_count_cannot_grant_continuations`
    stays protected), compute effective execution capacity from
    `TaskGrantRecord`s filtered strictly to `kind == "execution_continuation"`
    (and stop `v6_decisions.py` from writing execution-dimension increments onto
    `repair_cycle` grants), expand `GRANT_DIMENSIONS` to all 6 renewable
    dimensions (`steps`, `tool_calls`, `model_turns`, `generation_attempts`,
    `output_tokens`, `active_ms`), and separate pinned base allowances from
    operator hard caps. Pre-task stages (`interpret`, revision-1 `draft_plan`)
    charge `RunBudget`/episode limits only; every post-task stage (revision>1
    `draft_plan`, `task_step`, `assess_next`, `diagnose_failure`,
    `synthesize_answer`) also charges cumulative `TaskAllowance`.
  - Keep `admit_task_successor`, `reconcile_session_resume`, and
    `reconcile_wait_to_end`, but **never** write synthetic `accepted_checkpoint_id`
    strings (`task-resume:...`, `task-wait-to-end:...`) lacking real LangGraph
    `checkpoints` rows: `ConversationSession.accepted_checkpoint_id` advances
    strictly through `GuardedPostgresSaver`. `admit_task_successor` preserves
    `task_context.root_run_id == task.run_id` (passing `active_run_id=runtime.run_id`
    to `build_session_context`), pins current `model_configuration`, and
    enforces native generation, `session.status not in {"blocked", "archived"}`,
    and unarchived conversation/project; `worker.py`, `evidence.py`, `inputs.py`,
    `clarification.py`, `inbox/assignment.py`, and `messaging/delivery.py`
    resolve tasks via `task_for_run` (`TaskRunBinding`) and handle successor runs
    without requiring a new `user_msg`.
- **Task 7 — fenced checkpointer and compact replay-safe receipts:**
  - `GuardedPostgresSaver._inflight_put` is written and cleared strictly under
    `self._guard_lock` with `try/finally` reset on error.
  - `commit_stage_input` stores compact entry/evidence references, digests,
    frontier, plan identity, and model binding (never a second serialized
    `ModelRequest` transcript); `build_stage_context(..., input_ref=...)`
    reconstructs exactly that admitted snapshot, excluding the stage's own later
    response/operation on replay, with one canonical `evidence_digest` across
    all stages.

### 4.5 Tasks 9–11: public projections, web recovery, and native service stack

- `TaskSummaryV2` (`runs/tasks/v6_projections.py` and `apps/web/src/types/index.ts`)
  projects canonical plan goal/summary/steps/per-step statuses and verdicts from
  `read_canonical_plan()` (verifying canonical digest and raising coded refusal
  on corruption) alongside all 7 `TaskDecisionRequestV2` wait kinds.
- `NativeStack` exposes `api_url`, `web_url`, `scope`, `broker`,
  `artifact_root`, `call_log`; methods `start()`, `restart_worker()`,
  `run_browser() -> CompletedProcess`, `stop()`. Only lane-owned resources are
  affected.
- `planning_v2_process.py --role api|worker|relay` parses only the declared role
  and constructs the lane's known environment before startup.

## 5. Execution, review and evidence protocol

The user-selected execution method remains sequential subagent-driven via
`se-swarm` isolated-context workers (never `fork`; exactly one implementer or
reviewer in flight). Per the user's 2026-11-26 `/se-swarm` configuration
(supersedes the prior Revision 3 pins, Terra reviewer pin, and interim
`inherit`/Qwen pins), role models are governed by `se-swarm/models.json`:
`@coordinator` = `Gemini 4 Hydrogen High`, `@architect` = `Gemini 4 Neon High`
(exclusive), `@implementer` = `Qwen3.8 Next Coder`
(`custom-qwen3-8-flash-next-coder-iq1-m`), `@reviewer` = `OpenRouter Free`
(`custom-openrouter-free`), and `@advisor` = `OpenRouter Free`
(`custom-openrouter-free`, per the user's 2026-11-26 `/swarm update`;
`se-swarm/models.json` `defaults` unchanged). Check quota availability via `swarm{action:"models", all:true}`
before dispatch; stop and ask rather than silently substitute
a model (and hot-swap `waiting` workers via `swarm{action:"model"}`, never
`kill` + `add`). Do not launch agents while preparing or reviewing this plan. Keep
temporary slice briefs under `docs/superpowers/working/` unstaged and
uncommitted, and compact (`/compact`) the parent conversation before 90% of the
context window (180,000 of 200,000 tokens).

Each task is a review boundary. Its implementer reads the spec, Global
Constraints, shared interfaces, predecessors' verified evidence and its own
task. A fresh reviewer checks spec scope, test reach/non-vacuity, replacement
coverage and credential/resource safety before the next dependent task starts.
Controller measurements are distinct from implementer claims. Final review
covers the entire range, not a stack of inferred unit approvals.

For every task, record three different states: implemented, connected at the
named gate, and required service/browser evidence. A blocked service gate can
leave a commit landed but the task/property OPEN. Do not exhaust a fix budget and
relabel a missing acceptance leg as optional.

At every Task 2–12 close, update the task's evidence here and the execution
ledger together: commit/tree, exact commands/counts, connected and service
levels, review verdict, open rows from §8.4 and remaining acceptance criteria.
Task completion prose below is conditional, never an instruction to check off
P-properties automatically. Higher-level halves stay OPEN until their owners
produce evidence. Task 2 may start only after this rewrite is reviewed; no
implementation agent is dispatched while writing it.

Every commit step means: update this plan's verified evidence; stage only the
task's explicit paths; scan staged changes; write a fresh message file in
`/tmp/opencode`; scan that exact file immediately before `git commit --file`.
Hooks run normally. Never use `git add -A`, amend or `--no-verify`.

### 5.1 Verification commands

Run API commands from `apps/api`. Define these shell helpers in the execution
shell; every direct/subprocess pytest also inherits the same ignore option:

```bash
export PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py'
cf() {
  env -u TEST_POSTGRES_URL uv run pytest -q \
    -m 'not postgres and not provider_live and not full_stack and not jetstream' "$@"
}
cg() {
  env -u TEST_POSTGRES_URL uv run pytest -q tests/test_v6_native_connected.py "$@"
}
cgall() {
  local task="${1:?supply the current task number}"; shift
  local files=(tests/test_v6_native_connected.py)
  (( task < 3 )) || files+=(tests/test_v6_native_followups.py)
  (( task < 4 )) || files+=(tests/test_v6_native_abilities.py)
  (( task < 5 )) || files+=(tests/test_v6_native_repair.py)
  (( task < 6 )) || files+=(tests/test_v6_native_waits.py tests/test_v6_native_continuation.py)
  (( task < 7 )) || files+=(tests/test_v6_native_replay.py)
  (( task < 8 )) || files+=(tests/test_v6_native_lifetime.py tests/test_v6_native_secrecy.py)
  (( task < 9 )) || files+=(tests/test_v6_native_public_projection.py)
  (( task < 10 )) || files+=(tests/test_v6_native_dispatch_removal.py)
  (( task < 11 )) || files+=(tests/test_v6_native_stack_preflight.py)
  env -u TEST_POSTGRES_URL uv run pytest -q "${files[@]}" "$@"
}
pg() {
  OPENSHIP_TEST_PLANNING_V2_POSTGRES=1 uv run pytest -q -m postgres "$@"
}
pgall() {
  local task="${1:?supply the current task number}"; shift
  local files=(
    tests/integration/test_session_checkpoints_postgres.py
    tests/integration/test_session_ownership_postgres.py
    tests/integration/test_task_continuation_postgres.py
    tests/integration/test_task_continuation_decisions_postgres.py
    tests/integration/test_planning_v2_migration_postgres.py
    tests/integration/test_session_restore_postgres.py
    tests/integration/test_v6_composed_worker_postgres.py
    tests/integration/test_v6_native_generation_postgres.py
    tests/integration/test_v6_native_durable_g0_postgres.py
  )
  (( task < 5 )) || files+=(tests/integration/test_v6_native_repair_postgres.py)
  (( task < 6 )) || files+=(tests/integration/test_v6_native_continuation_postgres.py)
  (( task < 7 )) || files+=(tests/integration/test_v6_native_replay_postgres.py)
  (( task < 8 )) || files+=(
    tests/integration/test_v6_native_lifetime_postgres.py
    tests/integration/test_planning_v2_qualification_postgres.py
  )
  pg "${files[@]}" "$@"
}
```

- `CF`: `cf <the unit's listed credential-free modules>`; zero failures.
- `CG0`/`CG1a`/`CG1`: `cg` (the same file grows as gates are added); zero
  failures, nonzero executed tests, no skipped mandatory case.
- `CG2`: `cg tests/test_v6_native_abilities.py`; zero failures, every
  parameterized capability case collected and executed.
- `CGALL(N)` (every Task 2–12): `cgall N`; the explicit manifest above grows
  with each owner, including repair/waits/replay rather than only G0–G2.
  Pass the actual task number; never an earlier number to reduce selection.
- `API`: `env -u TEST_POSTGRES_URL uv run python scripts/run_selected_tests.py --full-lane`;
  zero failures, nonzero executed tests, counts reconciled through Task 0's
  inventory.
- `LINT`: `uv run ruff check .` from `apps/api`; keep root's seven pre-existing
  findings separately attributed, never call root lint clean.
- `WEB`, from `apps/web`: `pnpm test:run`, `pnpm typecheck`, `pnpm build`; zero
  failures and no watch process left behind.
- `PG7`: `pg` followed by these exact modules, preserving their identity:
  `tests/integration/test_session_checkpoints_postgres.py`,
  `test_session_ownership_postgres.py`, `test_task_continuation_postgres.py`,
  `test_task_continuation_decisions_postgres.py`,
  `test_planning_v2_migration_postgres.py`, `test_session_restore_postgres.py`,
  `test_v6_composed_worker_postgres.py` (all under the same integration
  directory). Baseline is 1 failed/52 passed. Task 2 must make the real composed
  path pass; do not xfail, deselect or silently replace that test.
- New PG modules use `pg <module>` only after service permission and safe
  process-env `TEST_POSTGRES_URL` preflight.
- `PGALL(N)` (every Task 2–12): `pgall N` after that preflight. This includes
  PG7, native-era preservation, durable G0 and every later connected PG module.
  A missing required file, skipped mandatory selected case or any failure keeps
  the task OPEN. Never use existence filtering, `-k`, `--ignore`, xfail or an
  older task number to shrink this manifest. The one standing tool-admission
  ignore remains unchanged. All new PG files use the owned-scope marker.
- Broker: `OPENSHIP_TEST_PLANNING_V2_POSTGRES=1 OPENSHIP_TEST_V6_NATIVE_JETSTREAM=1
  uv run pytest -q -m jetstream tests/integration/test_v6_native_jetstream.py`;
  Task 11 defines/preflights the new selector explicitly.
- Full stack: `OPENSHIP_FULL_STACK_PLANNING_V2=1 uv run pytest -q -m full_stack
  tests/full_stack/test_planning_v2.py`. The harness launches the dedicated web
  full-stack command, never the manual dev UI.
- Schema: from `apps/api`, `uv run alembic --config alembic.ini heads`. After
  Task 1 expect exactly `planning048 (head)` and 48 revision files.

These are future verification commands, not claims that they ran during
planning. In service fixtures, an unselected lane may skip; once selected,
missing configuration fails before migration, connection or process launch.

For every remaining task, its GREEN step means focused CF + `CGALL(N)` +
`PGALL(N)` + LINT + API, plus WEB wherever required below. From Task 11 also
rerun the selected broker lane; Task 12 adds full-stack/browser. No later
task's shorter command list waives this cumulative floor. Add any newly
introduced mandatory connected module to these manifests in its owning change;
compare collected node IDs with the predecessor so a disappearing case fails
the close even when pytest exits zero.

Task 2's entry preflight records the actual Task 1 handoff and reproduces PG7's
single known composed-worker failure, with no other regression. Task 2 must
remove that last red through product integration. From its GREEN onward all
PGALL cases pass; the historical `1 failed / 52 passed` is never a continuing
permission for a red gate.

Executable PG7 command from `apps/api`, after defining `pg` above:

```bash
pg tests/integration/test_session_checkpoints_postgres.py \
  tests/integration/test_session_ownership_postgres.py \
  tests/integration/test_task_continuation_postgres.py \
  tests/integration/test_task_continuation_decisions_postgres.py \
  tests/integration/test_planning_v2_migration_postgres.py \
  tests/integration/test_session_restore_postgres.py \
  tests/integration/test_v6_composed_worker_postgres.py
```

## 6. Phases and tasks

**Completed foundation:** Tasks 0 and 1 below retain their original scope and
RED/GREEN checklists as historical instructions, not a new execution queue.
Their current status is completed; Task 1 completion follows the user's
2026-11-24 update. Reconcile its final evidence via the handoff above without
rewriting prior failure history. The first active implementation unit is Task 2.

### Phase 0 — Make the gate real

#### Task 0: Test selection executes real tests and the retirement map is frozen

**Files**

- Modify `apps/api/scripts/run_selected_tests.py`, `apps/api/scripts/testselect.py`.
- Extend `apps/api/tests/test_run_selected_tests.py`, `apps/api/tests/test_testselect.py`.
- Create `docs/testing/v6-native-test-transition.md`.
- Read `.pre-commit-config.yaml`; change it only if the tested selector repair
  requires the hook to invoke a different already-defined command.

**Interfaces**

- Keep `run(argv, *, repo_root, changed, runner, plan, shard_runner, cpus) -> int`
  and `testselect.map_files(...)`; no new undocumented CLI arguments.
- Distinguish a genuinely irrelevant markdown `Skip` from selected modules with
  zero credential-free tests. For an all-service selection, choose an affected
  credential-free guard module when known, otherwise the full credential-free
  lane.
- An entire selected/sharded run with no executed tests fails. Empty individual
  shards are harmless only when another shard executed tests and all real exits
  succeeded.
- The inventory maps old node IDs to retain, rewrite-current or
  retire-compatibility-only, with a replacement node ID, owning task and
  retained safety assertion for every retirement.

- [ ] **1. RED:** add `test_service_only_selection_runs_credential_free_guard`,
  `test_all_empty_shards_fail`, `test_one_empty_shard_with_real_passing_tests_succeeds`,
  `test_markdown_only_skip_is_explicit`, and
  `test_selection_maps_node_paths_to_their_tests` (using a temporary fixture
  repository, because the product `runs/nodes/` package is created in Task 1).
  Assert subprocess arguments and exit outcomes, not only printed text:
  `assert all_empty_exit != 0`; `assert executed_test_count > 0` for a test gate.

  ```python
  assert all_empty_exit != 0
  assert service_selection_executed_tests > 0
  assert markdown_skip.reason
  ```

- [ ] **2. Verify RED:** `cf tests/test_run_selected_tests.py tests/test_testselect.py`.
  Capture the existing exit-5/empty-success behavior before changing it.
- [ ] **3. Implement:** repair selection/reporting without weakening markers or
  treating collection failure as success. Populate the transition inventory with
  exact collected node IDs and classifications: retain, rewrite-current, or
  retire-compatibility-only; each proposed retirement names a replacement node
  ID, owning unit and retained safety assertion. Review inventory before any
  removal. Never retire the real composed-worker `plan_invalid` regression.
- [ ] **4. GREEN:** CF modules, LINT, and one API sweep; reproduce the hook on a
  service-only staged change in a disposable test repository using the real
  launcher entry point. The launcher deliberately resolves its own index, so do
  not assume an inherited temporary `GIT_INDEX_FILE` overrides that behavior.
  Prove the ordinary index is unchanged. Record real gate success as the
  resolution of the old governance exception, preserving its history.
- [ ] **5. Commit/review:** `fix: make native agent test gates execute real checks`.
  Accept only if no production behavior changed and the selection guard is real.

### Phase 1 — One conversation spine

#### Task 1: New-conversation boundary, one v6 graph and the connected walking skeleton

**Files**

- Create `apps/api/alembic/versions/048_v6_native_runtime_generation.py`.
- Create `apps/api/src/openship/runs/sessions/eligibility.py`.
- Create `apps/api/src/openship/runs/nodes/{__init__,interpretation,publication}.py`.
- Rewrite `apps/api/src/openship/runs/conversation_graph.py`.
- Modify `apps/api/src/openship/chat/{models,routes,schemas}.py`.
- Modify `runs/sessions/{models,admission,ownership,checkpointer,state,context,runtime}.py`,
  `runs/inbox/{admission,promotion}.py`, `runs/{routes,service,queue,worker,dispatch}.py`,
  `execution/admission.py`, `messaging/relay.py`, `events/retention.py` under
  `apps/api/src/openship`.
- Modify `apps/api/src/openship/runs/tasks/v6_contracts.py` for
  `runtime_generation` and `apps/api/src/openship/runs/tasks/inference.py` only
  for the existing interpretation/plan prompt helpers the new node reuses; leave
  citation validation and task fallback for Task 3.
- Create `apps/api/tests/fixtures/planning_v2/native_journey.py`,
  `apps/api/tests/test_v6_native_connected.py`,
  `apps/api/tests/test_v6_native_graph.py`,
  `apps/api/tests/test_v6_native_worker.py`,
  `apps/api/tests/test_v6_native_eligibility.py`,
  `apps/api/tests/integration/test_v6_native_generation_postgres.py`.
- Adapt only the current-admission test families listed in Task 0's inventory.
- Extend `apps/api/tests/conftest.py` so new PG modules own their schema and do
  not trigger the global SQLite Alembic subprocess.
- Register `owned_planning_v2_scope` in `apps/api/pyproject.toml`; mark native
  service modules with it. `conftest.py` skips its global SQLite setup only for
  that explicit owned-scope marker, not for an unchecked naming convention.

**Interfaces**

- Migration `revision="planning048"`, `down_revision="planning047"`: nullable
  `conversations.agent_runtime: String(32)`, **no server default or
  UPDATE/backfill**; widen the session state-version CHECK to allow 1 and 2
  without changing old values. ORM matches. New native sessions use 2 only.
- Server-created new conversations receive `agent_runtime="v6-native-1"`; never
  accept that marker as an unchecked client update. Creating a conversation while
  execution is disabled remains allowed; agent submission then blocks.
- `require_native_conversation` raises HTTP 409 code
  `conversation_runtime_unavailable` for null/unknown generation. With the
  rollout gate off, new agent submission returns HTTP 503 code
  `planning_v2_disabled`. Both precede Message/inbox writes.
- Native execution configuration is derived directly as v6, not via an
  `ExecutionConfigV5` temporary object. Until Task 2 wires planning, a valid
  `task` or `clarification` interpretation returns an explicit truthful
  `task_path_not_ready` response with zero dispatch; it never calls the old
  bridge. Informational answers work.
- The worker constructs the single graph with its guarded saver, root session
  thread, new-input delta and synchronous durability. `Clients.task_turn` and
  `invoke_task_lifecycle` are removed.
- `NativeJourney` fixture: authenticates through existing test auth, creates a
  project/conversation through application HTTP, submits messages through real
  inbox admission and runs `Worker.process_job` over the resulting command. It
  may replace SDK/external-data transport only. Expose `create_conversation()`,
  `upload_csv(name, data)`, `submit(text)`, `drain()`, `snapshot()`,
  `restart_worker()`, `requests`, `live_factory_calls`, `ledger()`.
- `NativeJourney` defaults to unmodified admitted deployment limits. For later
  multi-stage mechanics, `scenario="pinned-episode"` explicitly supplies an
  admitted `TaskLimits` (max 8 steps, 16 tool calls, 16 model turns, 16
  generation attempts, 4000 per-request/48000 total output tokens, 1800-second
  episode) and a resolved model/loop snapshot whose caps admit them, because
  admission intersects task ceilings with the provider snapshot. These values are
  at or below the base task allowance 32/64/128/256 and never enlarge it; the
  repair-cycle total remains 3. Assert those exact pinned values. Label these
  tests as non-default-episode evidence.
- The pinned scenario builds the admitted configuration before the run is
  claimed. It must not reuse the legacy `_widen_v6_loop_limits` helper, which
  edits the `Run` row after admission, and it must not seed task, plan, attempt,
  operation or verdict rows. If admission cannot express the pinned values, that
  is a product/admission gap to record, not a fixture edit.

- [ ] **1. RED — boundary:**
  `test_new_conversation_gets_server_generation`,
  `test_old_submission_writes_nothing`, `test_old_graph6_session_is_not_native`,
  `test_disabled_new_submission_has_no_v5_fallback`,
  `test_old_pending_jobs_are_not_claimed_relayed_or_expired`,
  `test_migration_preserves_old_rows_and_checkpoint_bytes`.
  Seed old data only for this exclusion proof; fingerprint before/after all
  related rows and files. Assert `after == before`, zero new Message/inbox/job/
  session rows, and unchanged existing leases/status/outbox attempt fields.

  ```python
  assert old_rows_after == old_rows_before
  assert old_artifact_hashes_after == old_artifact_hashes_before
  assert response.status_code == 409
  assert response.json()["error"]["code"] == "conversation_runtime_unavailable"
  ```

- [ ] **2. RED — spine and G0:**
  `test_new_conversation_two_turns_share_one_thread`,
  `test_first_answer_appears_in_second_request`,
  `test_native_worker_never_builds_inmemory_saver`,
  `test_worker_never_calls_task_turn`,
  `test_invalid_interpretation_never_mints_task_or_dispatch`,
  `test_task_path_is_explicitly_not_ready_without_dispatch`,
  `test_new_episode_clears_transients_not_entries`,
  `test_gate_off_never_calls_legacy_factory`,
  `test_native_state_version_is_two`.
  Drive two HTTP turns; assert the same root thread, the first public answer in
  the second request, zero task rows/operations for informational replies, zero
  live factory calls and zero nested graph constructions.

  ```python
  assert first_thread_id == second_thread_id == str(session_id)
  assert first_public_answer in second_request_text
  assert invalid_interpretation_task_count == invalid_interpretation_dispatches == 0
  assert live_factory_calls == []
  assert nested_graph_constructions == 0
  ```

- [ ] **3. Verify RED:** CF eligibility/graph/worker modules; PG generation
  module; `cg` G0 must fail on the current bridge. Missing service leaves the PG
  leg OPEN. `test_task_path_is_explicitly_not_ready_without_dispatch` is a
  transitional test: Task 2 retires it with
  `test_real_planner_to_verified_end_without_seeded_rows` as its reviewed
  replacement; it is not evidence that the task path is complete.
- [ ] **4. Implement:** enforce generation at public submission before
  persistence, inbox promotion, exact claims, worker, relay selection and
  background recovery/retention, with matching native state-version guards. Do
  not create a session merely because none exists. Keep manual non-agent tool
  APIs functional on eligible new conversations; requests/jobs targeting old
  conversations must still refuse without writes, not become a back door to
  modifying them. Remove the bridge now.
- [ ] **5. GREEN:** CF, `cg` G0, PG generation module, LINT, API; verify one head
  048 and byte-identical applied revisions 001-047. Run a populated owned-schema
  upgrade from 047, without mutating old row values. Never migrate the dev DB.
- [ ] **6. Commit/review:** `feat: run new conversations on one v6 graph`.
  P01/P02/P04/P25 are green at G0; P03 is provisional until later scans.

### Phase 2 — Plan, execute, verify and continue

#### Task 2: Complete the real planning → execution → verification vertical slice

**Depends on:** completed Task 1 and its reconciled handoff.
**Exit:** G1a through the real worker, green PG composed path, one usable
canonical contract/context boundary for every subsequent task. No new planner,
gateway or verification subsystem.

**Files**

- Modify `apps/api/src/openship/runs/tasks/{v6_contracts,contracts,inference,state,v6_state,v6_verification,verification,inputs,v6_decisions,v6_projections}.py`.
- Modify `apps/api/src/openship/runs/tasks/task_context.py` for current plan
  identity, and `apps/api/src/openship/sandboxes/source_versions.py` only for
  canonical plan reads.
- Create the strict evidence types in `apps/api/src/openship/runs/sessions/evidence.py`
  and modify `runs/sessions/{context,runtime,stages}.py` under
  `apps/api/src/openship`. Task 2 populates real admitted message/upload/result
  records; synthetic catalogs are permitted only in validator unit tests.
- Modify `apps/api/src/openship/runs/sessions/admission.py`,
  `runs/service.py::_chat_tool_authority` and `runs/tasks/clock.py` only for the
  reached R10 admission gap. Extend `apps/api/tests/test_session_admission.py`.
- Create `apps/api/src/openship/runs/nodes/{planning,execution}.py`; wire them
  in `conversation_graph.py`.
- Modify `runs/{conversation_graph,worker}.py`, `execution/admission.py`,
  `sandboxes/tool.py::prepare_execution` under `apps/api/src/openship`.
- Extend `apps/api/tests/fixtures/planning_v2/native_journey.py`.
- Create `apps/api/tests/test_v6_native_plan.py`,
  `apps/api/tests/test_v6_native_plan_verification.py`,
  `apps/api/tests/test_v6_native_tasks.py`,
  `apps/api/tests/fixtures/planning_v2/data/wages.csv`,
  `apps/api/tests/fixtures/planning_v2/responses/native-wages.json`.
- Update `apps/api/tests/integration/test_v6_composed_worker_postgres.py` only to
  use the current contract/runtime fixture; preserve its tested production-worker
  door and strengthen its original assertions rather than deleting the failing
  leg.

**Interfaces**

- Nodes: `draft_plan`, `publish_plan`, `select_step`, `prepare_attempt`,
  `dispatch`, `inspect_result`, `verify`, `finish_task`; canonical revisions use
  this same path, not a second executable engine.
- A new task gets server candidate identity
  `uuid5(session_id, "task:" + str(admitted_message_id))`. Replaying that input
  reuses the identity; only publication of a validated canonical plan creates its
  `TaskRecord`/membership through the maintained writer. Informational or invalid-
  interpretation turns create no task. Existing-task continuation is selected
  solely by Task 6's validated command, not a model-supplied task UUID.
- `planning.py` uses the canonical draft validator and the same StageContext/
  citation catalog as interpretation. `execution.py` uses the current
  `TaskExecutionContext`, maintained `bind_workspace_reads_for_step`, gateway
  dispatch/publication and verifier.
- Implement §4.3's initial context/catalog and immutable input receipt here.
  Read actual admitted message/upload identities and committed result evidence;
  render and validate the same tokens, enforce context admission, then call the
  maintained model runner via `run_stage`. Do not defer G1a's real catalog to
  Task 3 or fill it from a success script.
- Resolve R10 here before any pinned multi-stage consumer starts. Admit
  `scenario="pinned-episode"` through the real pre-claim server resolution with
  exact 8/16/16/16 step/tool/turn/generation ceilings, 4000 per-request,
  48000 total output and 1800 seconds, bounded by a lane-owned operator/profile
  snapshot that admits them. Tests configure only validated operator inputs,
  not a replaced authority/admission function or already-created Run. Keep
  ordinary defaults unchanged and reject any proposed cap above the admitted
  provider/operator ceiling. If this cannot be expressed safely, Task 2 stays
  OPEN for an explicit admission amendment; do not pass the gap to Task 3.
- A step that selects a capability selects only a model-selectable admitted
  one. The backend rebuilds the `CapabilityRef`; a foreign, operator-only or
  non-admitted capability is refused at plan validation. A result-only step
  declares no capability and must derive its verified outputs from declared
  inputs.
- `wages.csv` columns `city,wage`; rows Alder/10, Birch/20, Cedar/30,
  Dogwood/40, Elm/50, Fir/60. Expected descending top five: Fir, Elm, Dogwood,
  Cedar, Birch. Mean is 35.0. Tests parse the stored CSV independently, not a
  scripted model assertion.
- Task 2 uses auto mode for the first connected path; copilot approval waits are
  Task 6's scope. A failed step produces a truthful `repair_not_ready` stop until
  Task 5 wires repair; it is not a success and not a bridge fallback.
  - PLAN AMENDMENT (fix round 1, finding 10): the composed-worker PG case keeps
    its frozen node ID and covers the auto path to a verified end plus the
    Copilot stop (no operation, attempt or input binding). The v5-era
    waiting-plan/approval/re-claim/post-approval execution legs cannot be
    restored here: the durable plan-confirmation wait and its graph resume are
    Task 6's doors, so this round's composed coverage ends at the stop, and the
    transition doc's "every original assertion stays" claim is corrected to
    say so.
- Replace Task 1's transitional
  `test_task_path_is_explicitly_not_ready_without_dispatch` with
  `test_real_planner_to_verified_end_without_seeded_rows` in the Task 0 map. The
  replacement must be observed green before the transitional test is removed.
- The first connected execution uses `python_execute` with the maintained
  synthetic sandbox transport to write `result.json` containing the mean; the
  verification criterion is `numeric_value` on the resolved `StepOutputRef`.
  This exercises the real planner, writer, gateway, publication and verifier
  without needing the actual OpenSandbox service. Task 12 repeats it with the
  actual sandbox.
- Preserve all seven criterion families and the reviewed cited-evidence
  deterministic semantic judge (`equal_normalized`, `contains`,
  `set_inclusion`, `field_match`, `numeric_agree`); unsupported meaning abstains
  to `needs_input`. No new live/model-as-judge method is authorized. Numeric
  expectations derive from the user-approved goal/exact input bytes, not an
  arbitrary model-selected target that happens to match its own output.
- A result-only step resolves declared verified inputs without inventing an
  operation; a capability step's output references resolve only after committed
  publication. Model-selected capabilities/profiles/inputs remain bounded by
  the admitted snapshot. Charge unique logical steps once across revisions.

- [ ] **1. RED:**
  `test_draft_roundtrips_through_writer_executor_verifier`,
  `test_writer_and_verifier_share_canonical_plan`,
  `test_output_alias_requires_no_future_uuid`,
  `test_approval_digest_matches_execution`,
  `test_referenced_step_cannot_disappear`,
  `test_unsupported_check_cannot_pass`,
  `test_empty_required_checks_do_not_verify_output`,
  `test_plan_draft_rejects_foreign_capability`,
  `test_plan_draft_rejects_cyclic_dependencies`,
  `test_plan_draft_rejects_operator_only_capability`,
  `test_task_identity_derives_from_admitted_message`,
  `test_initial_catalog_uses_real_admitted_upload_and_same_prompt_tokens`,
  `test_pinned_episode_is_admitted_before_claim_without_run_rewrite`,
  `test_default_episode_configuration_is_unchanged`,
  `test_dependency_output_binds_only_after_producer_verification`,
  `test_result_only_step_requires_verified_declared_evidence`,
  `test_revision_preserves_history_and_invalidates_only_affected_descendants`,
  `test_model_selected_target_cannot_change_requested_goal`,
  `test_required_semantic_without_reviewed_method_stays_unverified`.
  Assert stored `schema_version == 2`, loaded plan equals validated plan and
  exact digest equality through approval/verification; tamper bytes and expect
  the specific integrity refusal.
  For revisions, assert old canonical bytes and task usage unchanged, stable
  step IDs retained, affected descendant verdicts no longer current and
  unaffected verified outputs retained. Require fresh applicable approval
  before any changed revision dispatch; Task 6 proves its UI/interrupt path.

  ```python
  assert json.loads(stored_plan_json)["schema_version"] == 2
  assert loaded_plan == validated_plan
  assert approved_digest == executed_digest == verified_digest
  assert output_selector.alias == "result"
  ```

- [ ] **2. RED — connected G1a (verified `END` only; full G1 is Task 3):**
  `test_real_planner_to_verified_end_without_seeded_rows`.
  Upload `wages.csv`; submit "Compute the mean wage and write result.json"; run
  the real worker; assert the task/plan/attempt/operation/verdict were created
  by the product, the graph reached its own verified `END`, the stored plan is
  canonical, the staged input digest matches the uploaded CSV, and the verified
  mean is 35.0. Assert no `TaskRecord`/`TaskPlanRecord`/`TaskAttempt` seed exists
  before submission.

  ```python
  assert ledger.count("tasks") == 0 and len(journey.ledger().plans) == 0
  assert stored_plan.schema_version == 2
  assert task_status == "completed" and required_verdicts == {"passed"}
  assert actual_mean == 35.0
  assert staged_input_sha256 == uploaded_csv_sha256
  ```

- [ ] **3. Verify RED:** CF plan/verification/task modules and the authorized PG
  composed-worker module; capture the original `plan_invalid` before replacing
  the incompatible product path. Run the pinned-admission assertions through
  `cf tests/test_session_admission.py`; preserve R10's observed refusal until
  the real admission path replaces it.
- [ ] **4. Implement:** canonical plan/draft/output selectors; the v6 writer
  branch stores `canonical_plan_bytes` and hashes those; every v6 reader and the
  verifier consume the same type. Preserve the existing deterministic/semantic
  evaluators over backend-resolved bytes. Do not add a universal validation
  framework or change source replay authority. Keep a v5 writer branch only for
  inventoried maintained non-agent manual callers, never as agent fallback;
  Task 10 removes obsolete callers/branches, not shared manual functionality.
- [ ] **5. GREEN:** CF, `CGALL(2)` G1a (verified `END`), `PGALL(2)` (the real
  composed worker now passes with zero bypasses), LINT, API. Re-run current
  criterion/allowance suites against the canonical writer, including every
  criterion family, unsupported/oversize/forged evidence and boundary tests.
  If the PG composed path or pinned admission still
  fails, Task 2 and P05 remain OPEN. G1 remains not-yet-built until Task 3's
  restart and follow-up cases land.
- [ ] **6. Commit/review:** `refactor: unify the native executable plan contract`.
  P06 and P05's auto/canonical execution leg may close at G1a; P05's connected
  Copilot approval leg remains Task 6. P07–P09 remain Task 3/6; P26/P27 remain
  Task 3/7. Record all three implementation/connected/service states.

#### Task 3: Complete context/evidence and the restart follow-up journey

**Depends on:** Task 2's real catalog, receipt API, canonical plan and admitted
pinned scenario. **Exit:** G1 across earlier-task evidence and worker restart;
not default-episode continuation or final process qualification.

**Files**

- Extend `apps/api/src/openship/runs/sessions/evidence.py` with scoped record
  resolution.
- Modify `runs/sessions/{state,context,history,stages}.py`,
  `runs/transcript.py`, `execution/{publication,python_publication}.py` under
  `apps/api/src/openship`.
- Modify `runs/tasks/inference.py` to replace `_allowed_refs`/assessment
  fallback with catalog validation and truthful no-dispatch failure.
- Create `apps/api/tests/test_v6_native_context.py`,
  `apps/api/tests/test_v6_native_evidence.py`,
  `apps/api/tests/test_v6_native_history.py`,
  `apps/api/tests/test_v6_native_followups.py`.
- Adapt `apps/api/tests/test_session_context.py` and current session-history tests
  through Task 0's map.
- Extend `native_journey.py` with chart/follow-up helpers and static responses.

**Interfaces**

- `StageContext` is built for every model-assisted stage; the prompt and the
  validator consume the same `EvidenceCatalog`.
- Extend Task 2's implementation, not a second context builder or catalog.
  Add prior task/revision/report/operation evidence, origin-qualified tool
  pairs, scoped reads and receipt reconstruction through the existing ledgers.
- Transcript/operation commits index normalized messages into `SessionEntry` in
  the same owned transaction, with replay-safe IDs. Extend the existing
  append/read functions; do not create another writable transcript.
- `ConversationState` uses state version 2, retains task/artifact/stage refs and
  the admitted frontier, and has one current `ExecutionCursor`. Projection must
  not strip tool calls/results to a role/content history string.
- Keep inbox `input_frontier` distinct from `applied_entry_sequence` (initially
  -1). A tool result committed after a later user message was queued is included
  for the active admitted episode; that later message is not.
- Commit a stage-input receipt before a paid stage. Reconstructing from that
  receipt excludes the stage's own subsequently appended response; otherwise a
  checkpoint-lag replay would change its own input digest and pay again.
- `EvidenceCatalog.require(token, inspected=False)` distinguishes metadata from
  inspected evidence; capability names are not tokens; unknown/foreign tokens
  refuse.
- Interpretation uses the catalog for citations. If it remains invalid after the
  bounded correction, publish `interpretation_invalid` or
  `evidence_reference_invalid` with zero dispatch. Remove
  `evidence_only_assessment`'s `classification="task"` fallback.
- History overflow raises `context_limit_exceeded` before provider dispatch,
  preserving the input and session.

- [ ] **1. RED — context/evidence/history:**
  `test_prior_artifact_prompt_token_validates_in_same_catalog`,
  `test_metadata_is_not_inspection`, `test_capability_name_is_not_evidence`,
  `test_foreign_or_changed_digest_token_is_refused`,
  `test_complete_tool_pairs_survive_end_and_provider_change`,
  `test_replayed_entry_is_noop_conflict_is_integrity_error`,
  `test_later_queued_input_is_excluded`,
  `test_tool_result_after_queued_input_is_included`,
  `test_stage_input_receipt_excludes_its_own_later_response`,
  `test_overflow_has_zero_model_calls`,
  `test_reused_provider_call_ids_pair_by_origin_after_restart`,
  `test_duplicate_names_bind_distinct_artifact_digests`,
  `test_all_reasoning_stages_receive_the_same_admitted_history`.
  A metadata-only chart can satisfy `require(token)` but must fail
  `require(token, inspected=True)`; a full request exceeds a deliberately tiny
  limit without dropping the first message.
  Inspect captured interpret/plan/execute/verify/diagnose requests as each
  stage becomes reachable; later Task 5/6 cases must satisfy the same history
  assertion. A title-generation prompt or internal envelope is not a public
  user/assistant entry, and a provider change is allowed only between episodes.

  ```python
  assert rendered_tokens == frozenset(ref.token for ref in context.catalog.refs)
  with pytest.raises(EvidenceReferenceError):
      metadata_catalog.require(chart_token, inspected=True)
  assert overflow_model_calls == 0
  assert normalized_call_ids == normalized_result_ids
  ```

- [ ] **2. RED — connected G1:**
  `test_chart_task_reaches_verified_end_after_real_execution`,
  `test_restart_then_style_follow_up_uses_exact_prior_chart_and_csv`,
  `test_top_five_reads_exact_prior_csv_and_ranks_independently`,
  `test_axis_answer_uses_inspected_evidence_without_plan`,
  `test_missing_axis_evidence_is_read_or_reported_missing`,
  `test_new_task_shares_context_not_authority`,
  `test_changed_bytes_between_plan_and_dispatch_refuse`.
  Start a new conversation; create a real chart; let the graph reach its own
  verified `END`; restart the worker; ask for the top five; ask what the X axis
  represents; ask for a style change. Assert exact old artifact staging bytes,
  no re-upload, zero follow-up download requests, different task IDs, the
  expected top five, and an inspected-evidence axis answer with no dummy plan.

  ```python
  assert top_five == ["Fir", "Elm", "Dogwood", "Cedar", "Birch"]
  assert followup_task_id != chart_task_id
  assert staged_input_sha256 == producer_csv_sha256
  assert followup_download_requests == 0
  assert axis_task_count == 0 and axis_dispatch_count == 0
  assert chart_task_status == "completed"
  ```

  Use the explicit `scenario="pinned-episode"` episode for this multi-stage
  mechanism proof. Add
  `test_default_episode_stops_before_its_fourth_model_call` using untouched
  deployment defaults. Completion of default-sized ranking via authenticated
  continuation remains Task 6's scope; Task 3 alone does not close P09's
  default-episode leg.

- [ ] **3. Verify RED:** CF new modules plus `tests/test_session_context.py`.
  Pin the observed fresh-task/artifact citation mismatch with synthetic IDs, not
  private payloads copied from the dev conversation.
- [ ] **4. Implement:** assemble stage-specific instructions over one full
  normalized context/evidence projection. Preserve origin-qualified tool-call
  pairing, private continuation binding and unavailable byte markers. Short
  ownership transactions must not span artifact/model I/O. Ensure the chart and
  follow-up use the maintained gateway/publication/verification path, not a
  fixture result.
- [ ] **5. GREEN:** CF, `CGALL(3)` G1, `PGALL(3)`, LINT, API. Assert identical
  catalog tokens in rendered requests and validators, no bare-UUID acceptance,
  no SDK/client creation on overflow.
- [ ] **6. Commit/review:** `feat: share native context and evidence across stages`.
  P07/P08/P26 and the G1 halves of P02/P09/P27 may close on their evidence.
  P03 still needs later sweep/delivery proofs, P09 default-episode continuation
  is Task 6 and P27 process-restart evidence remains Task 7.

#### Task 4: Every model-selectable ability, generalized canonical planning, and multi-step tool context through the one path

**Depends on:** Task 3's complete context/evidence path.
**Exit:** G2 with all 7 criterion families draftable over artifacts and
observations, full normalized tool-exchange continuity, unified `run_stage` +
`RunBudget`, idle session release, and serialized once-only production import
of maintained manual outcomes.

*Completed (2026-11-26):* Closed across Slices 4A–4C and cumulative lane
convergence:
- **Implemented:** generalized `validate_plan_draft` to all 7 maintained
  criterion families over artifacts and committed observations with
  `(kind, ref, selector)` semantic deduplication and optional
  `TaskStepV2.intent` (Slice 4A); wired `SessionRuntime.run_stage`, `RunBudget`,
  and post-prompt context-size admission across all v6 stages (Slice 4B-1);
  persisted paired origin-qualified (`run:{run_id}:{logical_call_id}`) tool
  exchanges, separated `input_frontier` from `SessionEntry.sequence`, expanded
  `EvidenceCatalog` to prior-run, observation-only, failed/`report`, and
  `missing` refs, and removed the 16-artifact cap (Slice 4B-2); wired live
  policy checks, dynamic workspace-read binding (`_bind_workspace_inputs_for_step`),
  reservation settlement, v6 `profile_id` admission/publication, canonical lock
  order (`Project -> Conversation -> ConversationSession -> Run -> RunJob`) with
  idle `release_session_owner` across all terminal doors and `"idle"` session
  claimability (`queue.py`, `sessions/admission.py`), production
  `import_manual_outcome` (single-op, multi-op `sandbox_analysis`, and failed
  outcomes), native-scoped `messaging/outbox.py::check_submission_capacity`, and
  `monkeypatch`-scoped `_runtime_catalog` test isolation (Slice 4C).
- **Controller-measured gates:** `FOCUSED CF` (`142 passed, 0 failed`),
  `CGALL(4)` (`87 passed, 0 failed` across `test_v6_native_{connected,followups,abilities}.py`),
  `PGALL(4)` (`56 passed, 0 failed` across all 9 PG modules on isolated
  `openship_test`, plus post-isolation PG sanity `2 passed, 0 failed`),
  `API --full-lane` (`3093 passed, 29 skipped, 0 failed` across 8 shards),
  `LINT` (`uv run ruff check .` -> `All checks passed!`), schema
  (`planning048 (head)`).
- **Adversarial review verdicts:** `rev-4c-1` `APPROVE` (`#16`), `rev-4c-2`
  `LGTM` (`#23`), `rev-4c-3` `LGTM` (`#26`).
- **Service/live boundary:** `brave_web_search`, `tavily_web_search`,
  `http_download_artifact`, `aws_read_catalog`, `aws_s3_read_object`, and
  `python_execute` sandbox transport are qualified at **G2 CF-with-double only**;
  real sandbox/browser G4 (Task 12) and live-provider Task 20 / P28 remain
  **OPEN**.

**Files**

- Extend `apps/api/tests/test_v6_native_abilities.py`,
  `apps/api/tests/fixtures/planning_v2/ability_transports.py`,
  `apps/api/tests/fixtures/planning_v2/native_journey.py`, and
  `apps/api/tests/fixtures/planning_v2/responses/ability-*.json`.
- Update `apps/api/tests/test_v6_native_connected.py` (re-pinning the post-END
  `session.status == "active"` assertion to `"idle"` with an explicit entry in
  `docs/testing/v6-native-test-transition.md`).
- Modify `apps/api/src/openship/runs/tasks/{inference,v6_contracts,v6_verification}.py`
  to generalize `validate_plan_draft` to all 7 maintained criterion families
  over artifacts and committed observations, fix
  `SemanticCriterion._bounded_reviewed_predicate` to deduplicate by
  `(binding.kind, binding.ref, binding.selector)` (preventing `ref=None`
  collisions on two `StepOutputRef` bindings), add optional
  `TaskStepV2.intent: str | None = None` (omitted from `canonical_plan_bytes`
  when `None` so existing digests stay unchanged), enforce
  `definition.model_selectable`, and replace the brittle literal substring goal
  check with admitted-turn/context grounding.
- Modify `apps/api/src/openship/runs/sessions/{evidence,context,history,state,runtime,stages,admission}.py`
  to implement `SessionRuntime.run_stage` (staged boundary: uses distinct
  input/result stage keys over current `stages.py`; Task 7 compacts receipts),
  separate inbox `input_frontier` from `SessionEntry.sequence`, pass
  `active_run_id=runtime.run_id` into `build_session_context`, preserve paired
  origin-qualified assistant `tool_calls` and `tool` results (stripping private
  continuation safely), expose prior-run/observation-only/failed/`report`/
  `missing` refs in `EvidenceCatalog`, remove the 16-artifact silent
  truncation, and wire production `import_manual_outcome` (including multi-op
  and failed manual runs).
- Modify `apps/api/src/openship/runs/nodes/{interpretation,planning,execution}.py`,
  `apps/api/src/openship/runs/{worker,service,queue}.py`,
  `apps/api/src/openship/execution/{admission,gateway,publication}.py`,
  `apps/api/src/openship/sandboxes/python_tool.py`, and
  `apps/api/src/openship/capabilities/{catalog,definitions}.py` for:
  - `RunBudget` + `model_turn_ordinal` + post-prompt `require_request_within_limits`
    + `loop_limits.max_output_tokens_per_request` across all v6 stages;
  - persisting normalized tool call/result entries in `RunTranscriptRecord`,
    `SessionEntry`, and `ConversationGraphState.entries`, and feeding
    `StageContext` (with prior tool outputs, `EvidenceCatalog`, step intent,
    bindings, aliases, and connectors) into `task_step`;
  - migrating `_selected_task_input_ids` / `bind_workspace_reads_for_step`,
    `_project_gateway_refusal`, live policy check (`_policy_enabled_ids`),
    `task_tool_definitions`, and `try/finally` interval-close + reservation
    settlement (including prose-only stops) into `execution.py`;
  - fixing v6 `profile_id` selection in `sandboxes/python_tool.py` and
    `execution/admission.py`;
  - releasing live `SessionOwner` to `disposition="idle"` on terminal END,
    failure, timeout, cancellation (`service.py::request_cancel`, also resolving
    tasks via `task_for_run`), and terminal lease expiry
    (`queue.py::reconcile_expired`, distinct from non-terminal re-queue) in
    canonical lock order (`project -> conversation -> session -> run -> job`)
    **before** any fence bump (no-op when `owner_run_id != run.id`), and
    honoring `session.status` plus `archived_at` in `submit_tool_run`.
- Do not modify capability handler business logic merely to make the matrix
  pass.

**Interfaces**

- Model-selectable IDs: `brave_web_search`, `tavily_web_search`,
  `workspace_list_files`, `workspace_read_file`, `download_file`,
  `python_execute`, `aws_read_catalog`, `aws_read`.
- Operator/manual IDs: `sandbox_analysis`, `aws_check_connection`,
  `aws_s3_bucket_metadata`, `aws_s3_bucket_storage`.
- Plan validation accepts only model-selectable admitted capabilities (checked
  both at admission and inside `validate_plan_draft`); operator abilities remain
  reachable through their maintained manual/operator doors.
- `validate_plan_draft` accepts all 7 maintained criterion families
  (`json_shape`, `required_keys`, `numeric_value`, `row_count`, `date_coverage`,
  `image_structure`, `semantic`) over artifacts and observation payloads.
  CSV-derived `numeric_value` checks keep byte-recomputed expectations (never
  model-supplied targets); unsupported semantic predicates keep abstaining to
  `needs_input`.
- No graph node calls a capability handler directly. Capability-specific test
  doubles are allowed only as external transport.
- Every v6 model call routes through `SessionRuntime.run_stage` with `RunBudget`
  and post-prompt context-size admission.

- [x] **1. RED — model-selectable matrix & generalized 7-criterion planning:**
  `test_each_model_selectable_capability_is_plan_selectable` (parameterized over
  the eight IDs),
  `test_each_selected_capability_dispatches_through_gateway`,
  `test_capability_result_publishes_evidence_token_and_is_citable`
  (parameterized over **all eight** model-selectable capabilities, including
  observation-only `workspace_list_files`, `workspace_read_file`, and
  `aws_read_catalog`),
  `test_each_capability_verifies_its_declared_result_kind` (all eight earn real
  evidence-backed witnesses over their actual artifact or observation payload
  using `json_shape`/`required_keys`/`numeric_value`/`image_structure`/`semantic`
  without fake sidecar CSVs),
  `test_draft_plan_supports_all_seven_criterion_families_and_abstains_unsupported`,
  `test_unadmitted_capability_refused_at_plan_time`,
  `test_operator_only_capability_refused_as_plan_step`,
  `test_no_graph_node_dispatches_a_handler_directly`,
  `test_python_execute_selects_admitted_v6_sandbox_profile`,
  `test_multistep_workspace_read_binds_and_feeds_python_step_with_tool_pairs`,
  `test_session_owner_releases_to_idle_after_end_and_failure`,
  `test_evidence_catalog_retains_prior_ops_reports_and_missing_without_16_cap`,
  `test_all_v6_stages_enforce_run_budget_and_post_prompt_context_limits`.
  For search/download/AWS use the maintained static HTTP/connector doubles; for
  workspace use the real store; for Python use the genuine `PythonArguments` and
  maintained publication path (synthetic sandbox transport only).

  ```python
  assert plan_step.capability.id == capability_id
  assert gateway_dispatches == 1
  assert published_evidence_token in context.catalog.tokens
  assert direct_handler_calls == 0
  assert session_after_end.status == "idle" and session_after_end.owner_run_id is None
  assert paired_assistant_tool_calls == paired_tool_results
  ```

  For every capability choose an actually supported reviewed criterion over
  its real result kind: stored artifact bytes or the exact committed operation/
  observation payload. Assert verifier provenance/digest checks and an
  independently expected value, not merely a settled operation. Future
  operation evidence is resolved by the backend, never a scripted UUID.
  Keep a dedicated case proving an observation with no/unsupported criterion
  still abstains honestly (`needs_input`) and never fabricates a deliverable.

- [x] **2. RED — operator/manual abilities & production serialization:**
  `test_sandbox_analysis_remains_reachable_through_manual_door`,
  `test_aws_readiness_abilities_remain_operator_only`,
  `test_operator_observation_evidence_is_citable_when_published`,
  `test_manual_tool_api_keeps_maintained_gateway_path`,
  `test_manual_outcome_joins_native_history_once_under_session_owner`
  (exercised through the real production import path—not a fixture helper—for
  single-op, multi-op `sandbox_analysis`, and failed manual outcomes),
  `test_tool_disabled_chat_and_manual_import_cannot_race_native_writer`,
  `test_manual_tool_refuses_restore_blocked_or_waiting_session`,
  `test_observation_only_capability_cannot_fabricate_verified_deliverables`.
  Drive the actual manual API, then native chat on the same new conversation;
  duplicate delivery adds one normalized evidence entry, no foreign authority,
  and no concurrent session writer. Use the maintained session import door.
- [x] **3. Verify RED:** CF ability module plus `tests/test_v6_native_plan.py`,
  `tests/test_v6_native_context.py`, `tests/test_v6_native_evidence.py`,
  `tests/test_v6_native_history.py`, and `tests/test_session_admission.py`; take
  the collected node-ID snapshot before touching capability definitions.
- [x] **4. Implement:** resolve capability manifest schema versions 1/2/3 for
  plan selection, preserve `model_selectable=False`, generalize
  `validate_plan_draft` to all 7 criterion families, implement
  `SessionRuntime.run_stage` with `RunBudget` and post-prompt size checks,
  persist paired origin-qualified tool exchanges into `SessionEntry` and
  `ConversationGraphState.entries`, fix the `input_frontier` vs
  `SessionEntry.sequence` mismatch, expand `EvidenceCatalog` to prior-run,
  observation-only, failed/`report`, and `missing` refs without the 16-artifact
  cap, wire `bind_workspace_reads_for_step`, live policy checks, v6 `profile_id`,
  production `import_manual_outcome`, and idle `release_session_owner`. Add no
  per-ability graph branches.
- [x] **5. GREEN:** CF, `CGALL(4)` (G1 and G2), `PGALL(4)`, LINT,
  API. Record any capability whose real service requires credentials as
  CF-with-double only; its real service leg is G4/authorization, not a closure
  claim.
- [x] **6. Commit/review:** `feat: route every model-selectable ability through one plan path`.
  P10 is green at G2, and D7–D8 plus D9's stage/binding half are closed.

### Phase 3 — Repair, waits, recovery and lifecycle

#### Task 5: Bounded evidence-backed repair, anytime post-step reasoning, dynamic re-planning, and answer synthesis

**Depends on:** Task 4's unified ability path, 7-criterion planner, normalized
tool history, and Task 2's admitted pinned scenario.
**Exit:** evidence-backed same-step repair AND automatic post-step reasoning,
dynamic canonical plan revision (`J02` at CF), evidence-grounded answer
synthesis, and debt **D3** (default-ceiling dispatch-charge refusal) through
the real worker, with a connected PostgreSQL companion; no automatic grant or
paid escalation.

*Completed (2026-11-27):* Closed across Slices 5A–5C-2 and cumulative
CF/PG/full-lane verification:
- **Implemented:** extended `ExecutionCursor` (`plan_revision`, `step_id`,
  `attempt`), `StagePurpose` (`"assess"`, `"synthesize"`), and
  `RepairDisposition`, implemented `no_progress_signature`, adapted
  `RepairAssessmentKey`/`assessment_is_current_for_claim`, extracted
  `_emit_repair_exhausted` & `_settled_failure_repair` into `runs/tasks/repair.py`,
  adapted `classify_revision` & `partition_revision_steps` to `TaskPlanV2`, and
  added bounded `_correction_prompt` (`corrections=1`) + distinct
  `interpretation_invalid`/`plan_invalid`/`evidence_reference_invalid` refusals
  (Slice 5A); created `runs/nodes/{reasoning,repair}.py` (`assess_next`/`switch`
  keyed strictly off contractual step/artifact state with zero `capability_id`
  branches, `diagnose_failure -> prepare_repair -> task_step`, early
  `repeated_failure_pair` stop with 0 exhaustion events, `repair_stop` over
  retained diagnostics with 0 extra model calls, `revise -> draft_plan` rev+1
  preserving unaffected `verified_steps_json`, `synthesize_answer` replay-guarded
  via `StageKey(purpose="synthesize")` + `finish_reason="verified"`,
  `completion_stop_v6`, and D3 default-ceiling dispatch-charge refusal under
  repair accounting), wired `worker.py` `Clients` hooks, and updated static
  fixtures + `docs/testing/v6-native-test-transition.md` (Slice 5B); added
  connected G3 (`KeyError` + real PNG `ImageStructureCriterion`, zero-exit
  wrong-result, repeated-failure-pair, 3-attempt exhaustion) + **J02 CF**
  (`test_connected_discovery_automatically_revises_plan_and_synthesizes_answer`)
  in `tests/test_v6_native_repair.py` (Slice 5C-1), real PG companion
  `tests/integration/test_v6_native_repair_postgres.py` (**J02 PG** + G3 PG over
  `openship_test` and `GuardedPostgresSaver`, Slice 5C-2), and aligned
  `test_task_continuation_postgres.py`, `test_v6_native_tasks.py`,
  `test_v6_checkpoint_b_qualification.py`, plus `test_task_graph.py` expired-lease
  cleanup (`impl-5-pgfix`, `impl-5-lane`, `impl-5-shard5`).
- **Controller-measured gates:** `FOCUSED CF` (`100 passed, 0 failed`),
  `CGALL(5)` (`111 passed, 0 failed` across
  `test_v6_native_{connected,followups,abilities,repair}.py`), `PGALL(5)`
  (`60 passed, 0 failed` across all 10 PG modules on isolated `openship_test`),
  `API --full-lane` (`3117 passed, 29 skipped, 0 failed` across 8 shards),
  `LINT` (`uv run ruff check .` -> `All checks passed!`), `alembic heads`
  (`planning048 (head)`), and `rayloc scan --staged` (`CLEAN`).
- **Adversarial review verdicts:** `rev-5a` `LGTM` (`#36`), `rev-5b` `LGTM`
  (`#44`), `rev-5c-cf` `LGTM` (`#50`), `rev-5c-pg` `LGTM` (`#55`), `rev-5-pgfix`
  `LGTM` (`#59`), `rev-5-lane` `LGTM` (`#63`), `rev-5-shard5` `LGTM` (`#68`).
- **Boundary:** CF/PG legs of P12, P13, P14 (repair/stop half), **D3**, **D9**,
  and **J02** are closed; P14's authorized new-cycle/execution-grant half stays
  Task 6, and real sandbox/browser G4 (Task 12) + live Task 20 / P28 remain **OPEN**.

**Files**

- Create `apps/api/src/openship/runs/nodes/repair.py` and
  `apps/api/src/openship/runs/nodes/reasoning.py` (or colocate `assess_next`,
  `switch`, and `synthesize_answer`); wire all fixed edges in
  `conversation_graph.py`.
- Modify `runs/nodes/{interpretation,planning,execution}.py` under
  `apps/api/src/openship` for bounded envelope correction (`_correction_prompt`),
  truthful distinct refusal codes (`interpretation_invalid`,
  `evidence_reference_invalid`, `plan_invalid`), dynamic revision drafting
  (`revision = current_revision + 1` with a fresh `StageContext` rather than
  replaying `interpret`'s stale `stage_input_ref`, and `publish_plan` preserving
  unaffected `verified` steps from `task.verified_steps_json` instead of
  resetting `verified: []`), `completion_stop_v6` stop reporting, and routing
  into `assess_next` / `synthesize_answer`.
- Modify `runs/tasks/{repair,routing,v6_contracts,v6_clock,clock}.py`,
  `runs/sessions/{state,context}.py` (extending `StagePurpose` with `"assess"`
  and `"synthesize"`), `sandboxes/{source_versions,reports}.py`,
  `execution/python_publication.py` under `apps/api/src/openship`.
- Extract BOTH `_emit_repair_exhausted` and `_settled_failure_repair` out of
  `runs/task_graph.py` into `runs/tasks/repair.py` (re-exporting temporarily
  from `task_graph.py` until Task 10 removes `task_graph.py`).
- Create `apps/api/tests/test_v6_native_repair.py`; extend `native_journey.py`
  and static response/source fixtures only as needed for reached error,
  discovery/re-plan, and synthesis paths.
- Create `apps/api/tests/integration/test_v6_native_repair_postgres.py` using
  NativeJourney with its owned PG session factory and production guarded saver,
  not hand-seeded task/attempt/report rows.
- Adapt current `apps/api/tests/test_python_repair_loop_v6.py` and
  `apps/api/tests/test_planning_v2_exhaustion.py` through the reviewed test map.

**Interfaces**

- Nodes: `assess_next` (post-step reasoning + deterministic v6 `select_action`),
  `diagnose_failure`, `prepare_repair`, `repair_stop`, `synthesize_answer`.
- **Anytime automatic reasoning & re-planning (Ultimate Goal #2):**
  - After every settled step (`dispatch -> verify -> assess_next`), invoke
    bounded reasoning over `StageContext` (committed tool outputs, diagnostic
    reports, verification outcomes, and prior history) paired with deterministic
    v6 `select_action` to decide what to do next:
    - `execute` -> next eligible `task_step`;
    - `repair` -> `diagnose_failure -> prepare_repair -> task_step` (same
      logical step, bounded by cycle attempts, `no_progress_signature`, and
      allowances);
    - `revise` -> route back to `draft_plan` at `revision = current_revision + 1`
      when exploratory output (`workspace_list_files`, `workspace_read_file`,
      search, AWS discovery) or a material obstacle requires updating steps,
      inputs, capabilities, or approach. Adapt `classify_revision` in
      `runs/tasks/routing.py` to `TaskPlanV2` (`repair | material | expanded_scope`),
      preserving unaffected verified steps, invalidating only affected
      descendants, gating `material` in Copilot and `expanded_scope` in **both**
      Auto and Copilot (truthful approval stop until Task 6 wires the durable
      wait interrupt);
    - `wait` / `clarify` -> truthful stop until Task 6 wires `prepare_wait -> wait`;
    - `finish` -> `synthesize_answer` (migrating `task_graph.py::_synthesize_answer`,
      replay-guarded via `StageKey` and `SessionRuntime.run_stage`), producing
      an evidence-grounded answer over committed outputs rather than a canned
      template string;
    - `stop` -> honest `completion_stop_v6` (`TaskStopV6`) naming the exact
      blocking step, criterion, and evidence.
- Restore bounded envelope correction (`_correction_prompt`, bounded by
  `corrections` and run/task budget) in `interpret`, `draft_plan`, and
  `assess_next`. Never mislabel a `draft_plan` refusal as
  `interpretation_invalid`; emit `plan_invalid` or `evidence_reference_invalid`.
- Extend `ExecutionCursor` (`runs/sessions/state.py`) with `plan_revision`,
  `step_id`, `attempt`, `stage_key`, `decision_id`, `stage`, `stage_input_ref`
  and `RepairDisposition` (`runs/tasks/v6_contracts.py`) with `repair | revise |
  needs_input | repair_exhausted | repeated_failure_pair | allowance_wait |
  blocked | uncertain`.
- Preserve the source-aware `failure_fingerprint`, `RepairAssessmentKey` and
  `assessment_is_current_for_claim` as freshness/integrity checks, adapted to
  the canonical plan identity and the evidence digest.
- Add `no_progress_signature(...)` as specified in §4.4. For a settled Python
  exception with parsed diagnostics, hash task/step, input digests, outcome, exit
  code, exception type and sanitized message; exclude source/version IDs,
  filenames, line numbers and per-attempt identities. Missing facts return
  `None`.
- Two distinct source byte strings with the same normalized `KeyError` prove the
  early stop. Do not add an identical-source replay mechanism.
- A repair stop publishes retained structured diagnostics and its exact limiting
  dimension without another model call.
- Known `sys.exit(2)`, missing output and output-fetch failure keep their exact
  known completion category. Unavailable/redaction-failed diagnostics do not
  become infrastructure uncertainty or authorize another execution.

- [x] **1. RED — repair, bounds, D3, and anytime reasoning/re-planning:**
  `test_keyerror_fresh_diagnosis_corrected_source_same_step`,
  `test_zero_exit_wrong_mean_stays_unverified`,
  `test_default_three_attempts_no_fourth_generation_dispatch_or_source`,
  `test_second_matching_failure_stops_before_exhaustion_event`,
  `test_no_inference_budget_uses_retained_report_without_model_call`,
  `test_uncertain_dispatch_never_enters_automatic_repair`,
  `test_material_change_requests_revision_not_automatic_repair`,
  `test_expanded_scope_revision_gates_even_in_auto_mode`,
  `test_failed_satisfaction_blocks_dependent_dispatch`,
  `test_unavailable_diagnostics_preserve_known_completion_and_bounds`,
  `test_default_ceiling_dispatch_charge_refusal_under_repair_accounting` (**closes debt D3**),
  `test_bounded_envelope_correction_and_truthful_plan_refusal_code`,
  `test_verified_task_synthesizes_evidence_grounded_answer_not_template`,
  `test_unverified_stop_reports_exact_completion_stop_v6_criterion`.
  Assert default pinned total equals 3, source ancestry/digests, fresh stage
  evidence key, exact counts and no broad alternative refusal accepted.
  Assert changed-source evidence fingerprints differ while equal known
  no-progress signatures match; changed input or exception message does not
  match; unavailable diagnostics cannot manufacture a match.

  ```python
  assert default_cycle_attempts == 3
  assert exhausted_dispatches == 3 and fourth_source_count == 0
  assert evidence_fingerprint_v1 != evidence_fingerprint_v2
  assert no_progress_signature_v1 == no_progress_signature_v2
  assert early_stop_dispatches == 2 and exhaustion_events_after_early_stop == 0
  ```

- [x] **2. RED — connected G3 & J02 (autonomous discovery -> re-plan -> verify -> synthesize):**
  `test_connected_keyerror_repair_same_step` (including a real PNG chart via
  `ImageStructureCriterion` as well as numeric JSON);
  `test_connected_discovery_automatically_revises_plan_and_synthesizes_answer`
  (**J02 CF leg**: Step 1 `workspace_list_files` / `workspace_read_file`
  discovers exact data -> `assess_next` automatically invokes `draft_plan` at
  `revision=2` -> unaffected Step 1 stays verified -> Step 2 binds discovered
  artifact via `bind_workspace_reads_for_step` and executes `python_execute` ->
  independent verification -> `synthesize_answer` produces an evidence-backed
  answer, zero seeded task/plan/verdict rows).
  Add the wrong-result and exhaustion variants. Multi-generation mechanics use
  the explicitly pinned episode; default-sized work is tested at its stop and
  continued in Task 6.
  The new PG companion runs the same product-created KeyError/correction,
  wrong-result/exhaustion, and discovery/re-plan cases, reading actual
  persisted source/report bytes, revision rows, attempt charges and verdicts
  back after worker replacement. It is not a synthetic report inserted into a
  real database.
- [x] **3. Verify RED:** CF new repair and existing repair/exhaustion modules;
  selected `pg tests/integration/test_v6_native_repair_postgres.py`.
- [x] **4. Implement:** wire `assess_next` / `switch`, `draft_plan` revision
  loop (`classify_revision` on `TaskPlanV2`), `synthesize_answer`,
  `completion_stop_v6`, bounded envelope correction, truthful refusal codes,
  and extracted `_emit_repair_exhausted`; diagnose published failed report bytes
  through the shared catalog; version corrected source and retry the same
  logical step inside existing reservations/clock limits. Supported verification
  gates dependencies. Preserve redaction and honest unavailable diagnostics
  without altering known exit facts.
- [x] **5. GREEN:** CF (including `tests/test_v6_native_repair.py`),
  `CGALL(5)`, `PGALL(5)`, LINT, API. Count attempts, paid calls, source versions,
  plan revisions, and exhaustion events from their own ledgers.
- [x] **6. Commit/review:** `feat: repair native failures and invoke anytime reasoning`.
  P12/P13, P14's repair/stop half, **D3**, **D9**, and **J02** (CF leg) may
  close on their evidence. P14's authorized new cycle/execution-grant behavior
  remains Task 6. Retain exactly-once `task.repair_exhausted` publication
  without conflating early stop with cycle exhaustion.

#### Task 6: Connect clarification, revisions, waits, 6-dimension grants, and real-checkpoint successors

**Depends on:** Task 5's repair, anytime reasoning/re-planning, and prior complete history.
**Exit:** the original-master journey in §1.4 (`J01`) at connected CF (with real
PNG chart, FIFO clarification, plan approval, KeyError repair, END, restart,
and exact-data follow-up without user re-attachment), actual PG wait/restart/
continuation on real `GuardedPostgresSaver` checkpoints, all 7 wait kinds / 12
actions, all 6 grant dimensions, and debt **D2** closed.

**Files**

- Create `apps/api/src/openship/runs/nodes/waits.py`; wire fixed wait/resume
  edges in `conversation_graph.py`.
- Modify `runs/tasks/{v6_contracts,v6_decisions,decisions,clarification,continuation,allowances,v6_clock,inputs,recovery,routes}.py`,
  `runs/{worker,queue}.py`, `runs/inbox/{assignment,promotion}.py`,
  `runs/sessions/{runtime,admission,evidence}.py`, and
  `messaging/delivery.py` under `apps/api/src/openship`.
- Extend `runs/nodes/{planning,execution}.py` and
  `runs/tasks/{state,v6_state,inference}.py` for pre-plan clarification
  ownership, replacing `plan_gate`'s terminal stop with durable `prepare_wait ->
  wait (interrupt)`, and the canonical revision/approval path defined below.
- Create `apps/api/tests/test_v6_native_waits.py`,
  `apps/api/tests/test_v6_native_continuation.py`.
- Create `apps/api/tests/integration/test_v6_native_continuation_postgres.py`
  as the product-created companion; extend `test_v6_native_connected.py` with
  the full original-master journey (`J01`) and revision branch; rewrite
  `tests/test_v6_native_plan.py::test_approval_digest_matches_execution`
  (**closes debt D2**) against real approval → execution → verification doors.
- Adapt `apps/api/tests/test_task_allowances_v6.py`,
  `apps/api/tests/test_task_decisions_v6.py` (updating 2-dimension
  `GRANT_DIMENSIONS` pins to 6 dimensions),
  `apps/api/tests/test_task_continuation_handoff.py`, and
  `apps/api/tests/integration/test_task_continuation_postgres.py` (re-pinning
  the synthetic `task-resume:`/`task-wait-to-end:` checkpoint-ID assertions to
  real `GuardedPostgresSaver` accepted checkpoints with explicit entries in
  `docs/testing/v6-native-test-transition.md`), while preserving PG7 ownership
  boundaries and `test_task_allowances_postgres.py::test_persisted_allowance_count_cannot_grant_continuations`.

**Interfaces**

- Nodes: `prepare_wait`, `wait`, `resume_decision`; preparation allocates a
  durable request identity before the wait. `wait` calls
  `interrupt({"request_id": ...})` only; no inference, ID allocation,
  publication or execution before the interrupt.
- Public commands retain the existing authenticated `TaskDecisionCommandV2`
  binding and all 12 actions. Implement handlers in `apply_task_decision_v2` for
  **all 12 actions** (`confirm`, `reject`, `answer`, `resume_configuration`,
  `abort`, `repeat_step`, `continue_next`, `continue_execution`,
  `authorize_repair_cycle`, `continue_and_repair`, `stop_task`,
  `provide_guidance`). Resume supplies only the validated committed decision
  identity through real `Command(resume=committed_identity)` in `worker.py`
  (replacing the broken `disposition == "interrupt"` re-park loop, wiring
  `Clients.validate_decision`, supporting `resume_interrupt` in
  `entry_reconcile`, and setting the exact `waiting_plan | waiting_input |
  waiting_config` run status in `_park_v6_interrupt`).
- Extend `TaskDecisionRequestV2` in place to represent all 7 kinds:
  `plan_confirmation|clarification|configuration|recovery` as well as
  `execution_continuation|repair_cycle|combined_continuation`, plus optional
  safe `prompt`/`diagnosis` summary fields. Reuse the durable request records
  and normalized open/expired/consumed projection; do not introduce another
  decision ledger or schema-1 adapter.
- **Fix grant & allowance wiring (D10):**
  - Keep the anti-tamper guard in `runs/tasks/allowances.py` and
    `runs/tasks/v6_clock.py` rejecting any `row.count` exceeding
    `1 + execution_continuation_grant_count` (preserving
    `test_persisted_allowance_count_cannot_grant_continuations`), and compute
    effective execution capacity from `TaskGrantRecord`s filtered strictly to
    `kind == "execution_continuation"` (note: minted with `state="open"`; stop
    `runs/tasks/v6_decisions.py` from writing execution-dimension increments
    onto `repair_cycle` grants so repairs never expand execution allowance and
    `continue_and_repair` never double-grants).
  - Expand `GRANT_DIMENSIONS` in `runs/tasks/v6_decisions.py` to all 6
    renewable dimensions (`steps`, `tool_calls`, `model_turns`,
    `generation_attempts`, `output_tokens`, `active_ms`), and separate pinned
    `TaskBaseAllowance` from operator hard caps (`HARD_CAP_CARRIER_KEY`) so
    initial base values never masquerade as hard caps blocking continuation.
  - Charge pre-task turns (`interpret`, revision-1 `draft_plan`) against
    `RunBudget`/episode limits only (since no `TaskRecord` exists yet), and
    charge every post-task model turn (revision>1 `draft_plan`, `task_step`,
    `assess_next`, `diagnose_failure`, `synthesize_answer`) against BOTH
    `RunBudget` and cumulative `TaskAllowance`.
- **Fix successor & real-checkpoint reconciliation (D10):**
  - Keep `admit_task_successor`, `reconcile_session_resume`, and
    `reconcile_wait_to_end`, but **eliminate synthetic `accepted_checkpoint_id`
    writes** (`task-resume:...`, `task-wait-to-end:...`): `accepted_checkpoint_id`
    must reference only real `GuardedPostgresSaver` checkpoints so `get_tuple()`,
    `put()`, and `restore.py` stay consistent on real PostgreSQL! Fix
    `reconcile_wait_to_end` to accept parked (`owner_run_id is None`) sessions
    under the newly claimed live owner and transition `session.status` back to
    `"idle"`.
  - Update `admit_task_successor` to pin current `model_configuration` (never
    `None`), keep `execution_configuration.task_context.root_run_id == task.run_id`
    unchanged (so idempotency, `state.py`, and `task_context.py` stay intact;
    context callers pass `active_run_id=runtime.run_id`), and enforce
    `agent_runtime == RUNTIME_GENERATION`, `state_version == STATE_VERSION`,
    `session.status not in {"blocked", "archived"}`, and unarchived
    `Conversation.archived_at is None` / `Project.archived_at is None`.
  - Update `worker.py` (no-`user_msg` / no-`input:{user_msg.id}` path for
    successor and resumed waiting runs), `evidence.py` (resolve origin admitted
    messages for successor runs), `runs/tasks/inputs.py::require_current_plan_step`
    (validate `TaskPlanRecord.run_id` via `TaskRunBinding`, not `!= task.run_id`),
    `runs/tasks/clarification.py`, `runs/inbox/assignment.py`, and
    `messaging/delivery.py` (`durable_task_wait` + `resolved_wait_reconciliation`
    covering all 7 wait kinds, `task_for_run`, and multi-wait tasks with >1
    historical schema-2 decision row).
  - Fix `runs/inbox/promotion.py` so transient `SessionAdmissionError`s (writer
    busy, rollout gate off, restore blocked) keep inbox entries `queued` instead
    of permanently marking them `failed`.
- Clarification before a first valid plan must be reachable. Extend Task 2's
  publication-only initial-task rule narrowly here: for genuine actionable
  missing intent, the maintained backend writer may create the deterministic
  task shell to own its clarification request, with **no plan revision or
  executable authority yet**. Migrate `task_graph.py`'s FIFO clarification
  assessment loop (`assess_clarification`, `apply_clarification_assessment`,
  `release_clarification_claim`); FIFO replies bind that same request/task and
  complete the draft. Informational/invalid turns still create no task; never
  manufacture an empty executable plan to park a wait. Ordinary conversational
  clarification without task intent remains ordinary chat.
- For pre-plan clarification, revision 1 is the task's reserved first revision,
  not a stored/approved plan. The request digest binds an explicit no-plan
  marker, admitted goal/frontier, current evidence, task/session/actor and
  expiry through the maintained request payload. Only a bound clarification
  answer or stop may resolve it; confirmation/grant/dispatch is refused until
  a real canonical plan exists. Publication supersedes that clarification
  request. Plan-confirmation requests always bind real canonical bytes/digest.
- `resume_decision` validates the committed command, reconciles successor owner
  and current plan digest, then selects the exact unfinished step. A plan
  revision in Copilot (or an `expanded_scope` revision in Auto or Copilot)
  returns to approval; the old digest cannot release it.
  Guidance alone is retained without allocation of a successor/grant or paid
  work; it is assessed only under independently valid authority.
- Preserve the existing distinction among episode, task, repair-cycle and hard
  limits. Reserve before each physical model/tool call, settle once and retain
  pending reservations across runs. Revisions do not charge the same stable
  step again. Display/name the actual limiting dimension.
- Stop/expiry deterministically settles an old parked cursor through
  `reconcile_wait_to_end` before new input is injected. That settlement grants
  no old work and performs no inference/tool dispatch; an unresolved decision
  blocks new-input invocation. The session remains available (`idle`) afterward.
- Preserve `abort|repeat_step|continue_next` through maintained uncertainty
  decisions (migrating `task_graph.py`'s `capture_recovery_evidence`,
  `prepare_task_recovery`, and `_close_interrupted_calls` for closing dangling
  assistant tool calls before `repeat_step`): repeat requires proven quiescence
  and distinct authorized operation identity; skip is never verified success.

- [x] **1. RED:**
  `test_copilot_plan_approval_executes_exact_reviewed_digest`,
  `test_approval_digest_matches_execution` (**rewritten for debt D2** to prove
  approved == executed == verified through real approval/execution/verifier
  doors),
  `test_clarification_fifo_wait_survives_worker_restart`,
  `test_typed_yes_cannot_grant_continuation`,
  `test_duplicate_ack_loss_creates_one_successor_and_grant`,
  `test_stale_expired_wrong_actor_command_dispatches_nothing`,
  `test_episode_successor_preserves_usage_and_source_history`,
  `test_successor_runs_without_new_user_message_and_binds_revised_plan_inputs`,
  `test_reconcile_resume_and_wait_to_end_preserve_real_pg_checkpoints`,
  `test_multi_wait_task_delivery_reconciliation_succeeds`,
  `test_transient_admission_refusal_keeps_inbox_entry_queued`,
  `test_long_wait_charges_no_active_time`,
  `test_default_sized_ranking_completes_via_bound_episode_continuation`,
  `test_preplan_clarification_creates_no_executable_plan`,
  `test_every_wait_kind_roundtrips_through_one_native_request_projection`,
  `test_preplan_clarification_cannot_be_confirmed_or_grant_execution`,
  `test_material_revision_requires_new_approval_and_preserves_unaffected_work`,
  `test_stop_or_expiry_then_new_task_does_not_resume_old_work`,
  `test_quiescence_bound_repeat_closes_dangling_tool_call_and_skip_stays_unverified`.
  Compare counters and live owner identity before/after actual commands; replay
  returns the same successor/grant IDs, not merely the same count.

  ```python
  assert replay.successor_id == first.successor_id
  assert replay.grant_id == first.grant_id
  assert origin_status_after == origin_status_before
  assert consumed_after_wait == consumed_before_wait
  assert typed_yes_dispatches == 0
  assert session_after_wait_to_end.status == "idle"
  ```

- [x] **2. RED — connected grant/accounting matrix:** in the continuation
  module, add product-created task cases
  `test_connected_continue_limits_grow_linearly` (proving all 6 dimensions grow
  linearly `base * (1 + approved_continuations)` and actually admit work beyond
  base without hitting a `count != 1` refusal or base-as-hard-cap block),
  `test_connected_general_continue_does_not_grant_repairs`,
  `test_connected_repair_grant_does_not_expand_execution_allowance`,
  `test_connected_combined_request_displays_and_grants_both`,
  `test_connected_guidance_alone_creates_no_run_grant_or_paid_call`,
  `test_connected_two_runs_cannot_bypass_task_allowance`,
  `test_connected_each_dimension_reserves_before_dispatch`,
  `test_connected_hard_cap_or_policy_narrowing_cannot_be_overridden`.
  Assert turn limits `[128,256,384]`, generation limits `[256,512,768]`,
  unchanged prior usage, preserved base 32/64/128/256/48000, request output
  4000, one grant per consumed request and no new task block for episode-only
  continuation. Reach `limit-1/limit/limit+1` for steps/tools/turns/generations/
  output/active time through maintained charging, with admitted test clocks
  and bounded static transports. Do not mutate counters to manufacture an
  exhausted connected task; lower-level arithmetic tests remain separate.
- [x] **3. RED — original journey (`J01`):** add
  `test_original_master_discuss_clarify_approve_repair_end_restart_followup`
  to `tests/test_v6_native_connected.py`, implementing the entire §1.4 sequence
  in one new conversation. Task 2's six-row CSV supplies the independent
  expected mean/ranking; the chart step produces a real PNG verified by
  `ImageStructureCriterion`, and the follow-up discovers/reuses the exact prior
  CSV without user re-attachment and proves decoded blue bars (not only a PNG
  filename or model claim). Add a default-episode variant whose bound command
  resumes exact remaining work after restart. Scripts bind only runtime-produced
  IDs; the fixture cannot invoke task lifecycle functions out of graph order to
  stitch together success.
- [x] **4. Verify RED:** CF waits/continuation and `cg`; selected PG
  continuation modules including the new connected companion (proving real
  `GuardedPostgresSaver` `get_tuple()`/`put()` across interrupt → resume →
  successor → wait-to-END). Kill/restart a real child at
  approval/clarification/repair waits, consume through the authenticated API
  with no browser, then inspect resumed product effects. Freeze/advance an
  injected clock for expiry tests; never sleep.
- [x] **5. Implement:** wire `Command(resume=committed_identity)` on the same
  root thread for a valid interrupt; `None` only for unfinished recovery; dict
  delta only at idle new input. Reconcile successor ownership without synthetic
  checkpoint IDs before resuming the interrupted node; unlock 6-dimension
  linear grant enforcement; preserve current decision-expiry and hard-cap
  semantics; fix successor worker/catalog/input/delivery/promotion paths.
- [x] **6. GREEN:** CF (including waits/continuation and retained allowance/
  active-time/decision suites), `CGALL(6)`, `PGALL(6)`, LINT, API;
  assert request-before-interrupt durability, nonterminal parked runs
  release workers, stop preserves partial output, and a browser-independent
  duplicate command cannot add work.
- [x] **7. Commit/review:** `feat: resume native waits with task-owned authority`.
  P05 approval, **D2**, **D10**, P09 default-episode continuation, P14 grants,
  and P15 may close at their required levels; P16's G3 half closes here, real
  delivery is Task 11. The original journey's actual sandbox/browser proof
  remains Task 12.

  **Progress 2026-11-27 (working tree, uncommitted; no box is ticked until its
  own gate is green).** Landed: the `waits.py` node (7 wait kinds / 12 actions,
  `Command(resume=committed_identity)`), 6-dimension grant enforcement,
  pre-plan FIFO clarification, successor + real-checkpoint reconciliation
  (D10), and the new RED modules `test_v6_native_waits.py`,
  `test_v6_native_continuation.py`, the connected grant matrix and the J01
  pair. Verified credential-free from `apps/api`:
  `tests/test_task_continuation_handoff.py` + `tests/test_task_allowances_v6.py`
  green, `tests/test_sandbox_diagnostics.py` 21 passed. Two worker patches were
  REVERTED on security grounds and must not be re-applied: an unredacted
  redaction-fallback in `sandboxes/diagnostics.py` and the flipped
  fail-closed assertions in `tests/test_sandbox_diagnostics.py`.
  Still OPEN: the two J01 legs in `tests/test_v6_native_connected.py`, four
  `test_v6_native_waits.py` nodes red in the same sweep (a snapshot taken while
  `worker.py`/`conversation_graph.py` were being edited, not yet a verdict),
  `CGALL(6)`, `PGALL(6)`, LINT, the full credential-free lane, and the
  §8.3 D10 / §8.4 row amendments, which wait on the committed tree. The
  `test_stop_or_expiry_then_new_task_does_not_resume_old_work` re-pin and the
  `_create_successor_run` fix are recorded in the Task 6 addendum of
  `docs/testing/v6-native-test-transition.md`.

  Progress 2026-11-27 (credential-free trio sweep, verified from `apps/api`):
  `tests/test_v6_native_waits.py` + `tests/test_v6_native_connected.py` +
  `tests/test_v6_native_plan.py` now print **69 passed, 0 failed**, so the five
  RED nodes of the successor/approval lane are closed at that level. Two changes
  carry it. (1) Product, the claim door: `runs/queue.py::_claim_run_exact` now
  admits an approval-recorded v6 successor through the MAINTAINED door
  `continuation.py::admit_task_successor` while that successor still reads
  ``queued`` - immediately before the fence/lease writes and the ``queued`` ->
  ``running`` flip, so the door's own ``successor_started`` guard holds - guarded
  by ``graph_version == 6 and execution_configuration is None`` and resolved
  through the decision row's ``resuming_run_id``. A refusal writes nothing and
  leaves the claim exactly as HEAD had it, so an inadmissible successor still
  settles through the worker's pinned ``configuration_error`` and dispatches
  nothing. The pin is NOT written at the approval door: `_create_successor_run`
  keeps HEAD's shape, because
  `tests/test_task_continuation_handoff.py::test_admission_refuses_an_unreadable_lane_configuration`
  pins the successor NULL AND zero `task.continuation_requested` rows right
  after `apply_task_decision_v2`, so any approval-time pin or emission
  contradicts that node outright. (2) Product, the reader:
  `runs/tasks/task_context.py::current_task_context` resolves a member run that
  records no snapshot of its own through its task's root snapshot - the same
  payload the admission door writes at claim time, re-rooted by construction -
  which is what the two pre-claim reads (`tests/test_v6_native_waits.py:186`,
  `tests/test_v6_native_plan.py:567`) need; the reader writes nothing. (3)
  Fixture, the only fixture-side change in this slice: the J01 pair's follow-up turn restates the
  account's own preference door
  (`tests/test_v6_native_connected.py::_master_journey_run`,
  `journey.set_agent_mode("auto", expected_revision=1)` before the follow-up
  `submit_turn`). §1.4 names ONE approval in the sequence and the follow-up is a
  NEW task, so under `mode=copilot` `publish_plan` has no `previous_plan`,
  classifies nothing and parks an approval wait the leg never answers - the leg
  reaches its verified blue-bar END only outside a gating mode. The restatement
  compares against revision 1 because the account's creation default is already
  `copilot` at revision 1, and the maintained compare-and-swap does not advance
  a same-value write. `native_journey.py::submit_turn` stays unchanged: a lane
  states its own mode through the preference door, the shared door never moves it
  for lanes that do not restate.

  **Progress 2026-11-28 (staged tree, gates re-measured unsandboxed; no box is
  ticked until its own gate is green).** Every credential-free and PostgreSQL
  Task 6 gate is green on the staged index (42 paths, 0 unstaged): LINT
  `uv run ruff check src tests` from `apps/api` -> **All checks passed** (the
  root `ruff check .` still reports 7 pre-existing findings outside Task 6's
  files, attributed separately); the credential-free trio
  `test_v6_native_waits.py` + `test_v6_native_connected.py` +
  `test_v6_native_plan.py` -> **69 passed / 0 failed**; `CGALL(6)` (the credential-free
  gateway manifest at plan L588-601 for task 6: `test_v6_native_connected.py` +
  `test_v6_native_followups.py` + `test_v6_native_abilities.py` +
  `test_v6_native_repair.py` + `test_v6_native_waits.py` +
  `test_v6_native_continuation.py` - the manifest grows one owner per task, so
  `CGALL(7)`..`CGALL(12)`, which add replay/lifetime/secrecy/public-projection/
  dispatch-removal/stack-preflight, stay deferred to their owning tasks and are
  not part of this gate) ->
  **139 passed, 18 warnings in 121.30s**; `PGALL(6)` (the 11 PostgreSQL-marked
  modules through the dev-stack `TEST_POSTGRES_URL` door, `-m postgres`) ->
  **64 passed, 122 warnings in 566.22s** after the exited dev-stack container
  was restarted (`docker start openship-dev-postgres-1`, the existing
  `openship_test` database reused, nothing created or dropped); the API
  credential-free lane `uv run python scripts/run_selected_tests.py --full-lane`
  -> **lane total: 29 skipped, 3187 passed in 542.1s across 8 shards** (0 failed,
  every shard exit 0). The lane's two reds were partition artifacts of the new
  Task 6 modules and are re-pinned in the Task 6 close of
  `docs/testing/v6-native-test-transition.md`: the J01-adjacent FIFO node in
  `tests/test_planning_v2_integration_journeys.py` (its scripted post-confirmation
  answer and paid turn are unreachable once the wait is durable - a resumed wait
  pays `stop_task`'s settlement, never `clients.answer`) and the two
  `reconcile_expired` count assertions in
  `tests/test_v6_native_abilities.py::test_session_owner_releases_to_idle_after_end_and_failure`
  (installation-wide reconciliation over one shared per-process sqlite database,
  now pinned `>= 1` beside a direct pin of each leg's own lease and fence).
  Environment note recorded there: lanes run UNSANDBOXED (`umask 0022`); a
  `umask 0000` session makes
  `tests/test_sandbox_image_stack.py::test_opt_in_builds_only_selected_profile_then_matching_start_reuses`
  write its profile destination world-writable, which
  `scripts/sandbox_image_lib/profiles.py` `_check_destination` then refuses - the
  check is correct, the sandbox is not gate evidence.
  Still OPEN for Task 6: the commit itself (§Task 6 step 7) and the §8.3 D10 /
  §8.4 row amendments, landed with it; and the plan-level obligations Task 6
  hands on - real delivery is Task 11, the journey's actual sandbox/browser proof
  Task 12, and `J02`'s autonomous discovery -> re-plan -> verify -> synthesize
  journey is required at CF before the range closes.

  **Progress 2026-11-28 (lane-infra teardown round, staged tree re-measured
  unsandboxed; 45 paths, 0 unstaged).** The pre-commit hook's own selection
  lane (210 modules, 4 shards) - not the `--full-lane` sweep - turned three
  nodes in `tests/test_v6_native_abilities.py` red before this round landed:
  `test_manual_outcome_joins_native_history_once_under_session_owner`,
  `test_tool_disabled_chat_and_manual_import_cannot_race_native_writer` and
  `test_manual_tool_refuses_restore_blocked_or_waiting_session`, each
  `assert 503 == 202` on the `POST /api/runs/{conversation_id}/tools` door.
  Root cause, shared durable state rather than a product defect (and not import-order or
  module-global pollution): shared durable outbox rows crossed the 300s age
  threshold across tests/modules in the same pytest process, so `check_submission_capacity`
  (`src/openship/messaging/outbox.py:192`) raises `MessagingBacklogError` - a
  503 `messaging_unavailable` - once the oldest pending publishable `Outbox`
  row reaches `OUTBOX_MAX_AGE_SECONDS` = 300s (`outbox.py:232`); the lane
  shares one sqlite DB per pytest process (`tests/conftest.py:18`) and runs no
  transport publisher, so a module whose wall clock passes five minutes carries
  its own queued publications into the next module's doors. The minimal repro
  is a single co-resident pair, `tests/test_planning_v2_operation_outcomes.py`
  + `tests/test_v6_native_abilities.py`: the <300s bands were green (248s) and
  every >300s band red (454s / 551s / 605s). Fix at the lane root, one place:
  an autouse `close_durable_backlog(setup_db)` teardown in `tests/conftest.py`
  that deletes exactly the rows that gate counts - `destination.in_(_PUBLISHABLE)`,
  `processed_at.is_(None)`, and the `conversation_id IS NULL` OR
  `agent_runtime == RUNTIME_GENERATION` disjunction - with both predicates
  imported from `src.openship.messaging.outbox` and
  `src.openship.runs.sessions.eligibility` so they cannot drift; no product
  source and no assertion was touched, and a scratch-only boundary proof shows
  a non-native `legacy`-destination pending row survives the teardown while a
  native `command` row is closed. Re-measured on this tree: the hook's selection
  lane `29 skipped, 3187 passed, 0 failed` across 8 shards (550.0s) and
  `--full-lane` `29 skipped, 3187 passed, 0 failed` (604.2s), identical to the
  pre-fix baseline, so the teardown removes the poison without hiding a
  regression; the Task 6 focused CF set (`test_v6_native_waits.py`,
  `test_v6_native_continuation.py`, `test_task_continuation_handoff.py`,
  `test_task_allowances_v6.py`, `test_task_decisions_v6.py`,
  `test_task_wait_delivery.py`, `test_task_continuation_decisions_models_v6.py`)
  -> **151 passed, 2 warnings in 72.28s**; the credential-free trio -> 69/0;
  `CGALL(6)` -> **139 passed, 18 warnings in 156.02s**; `PGALL(6)`, the same
  11 PostgreSQL-marked modules (the autouse fixture runs in those tests too)
  through the dev-stack `TEST_POSTGRES_URL` door with
  `openship-dev-postgres-1` already running and the existing `openship_test`
  database reused -> **64 passed, 122 warnings in 547.11s**, 0 failed. Every
  Task 6 gate (CF, `CGALL(6)`, `PGALL(6)`, LINT, API) is therefore green on the
  staged index, which is why the seven Task 6 boxes tick with this commit.

#### Task 7: Crash reconciliation and actual PostgreSQL ownership

**Depends on:** Task 6's connected master journey, decisions and successors.
**Exit:** G3 process-boundary replay and ownership across that real path, with
compact replay-safe stage receipts and locked `_inflight_put` cleanup.

**Files**

- Modify `runs/sessions/{stages,context,reconcile,checkpointer}.py`,
  `runs/nodes/{interpretation,planning,execution,reasoning,repair}.py`,
  `runs/{worker,transcript,checkpoints}.py` only at current runtime boundaries.
- Modify `execution/{publication,python_publication}.py` only if the reached
  contention/settlement tests expose a current-path once-only defect.
- Create `apps/api/tests/test_v6_native_replay.py`,
  `apps/api/tests/integration/test_v6_native_replay_postgres.py`.
- Extend `apps/api/tests/integration/test_session_checkpoints_postgres.py` and
  `test_session_ownership_postgres.py`; reuse owned-schema/per-child attestation
  and barrier helpers from `apps/api/tests/fixtures/planning_v2/`.

**Interfaces**

- Existing `StageKey` fields remain exact replay identity; canonical input and
  evidence digests originate in `StageContext` (`catalog.digest`), unified
  across every stage (`interpret`, `answer`, `draft_plan`, `task_step`,
  `assess_next`, `diagnose_failure`, `synthesize_answer`)—never three divergent
  handwritten digest functions.
- **Compact replay-safe stage receipts (D11):**
  - `commit_stage_input` (`runs/sessions/stages.py`) persists compact entry IDs,
    evidence refs, digests, frontier, plan identity, and model binding—**never**
    a second serialized `ModelRequest` transcript.
  - `build_stage_context(..., input_ref=...)` (`runs/sessions/context.py`)
    reconstructs exactly that admitted snapshot from the receipt's bound entry
    and evidence IDs (excluding the stage's own subsequently appended response
    or operation), verifying digests cleanly across checkpoint-lag replay.
  - Every paid stage—including `task_step`, `assess_next`, `diagnose_failure`,
    and `synthesize_answer`—commits its stage-input receipt, runs
    `mark_uncommitted_generation_dispositions`, checks `load_committed_stage`
    before calling the model, and commits `commit_stage_result` before
    advancing.
- **Unsettled call-binding uncertainty guard:** `task_step` checks durable
  `TaskCallBinding` rows (`_bound_step` migrated from `task_graph.py`) before
  asking the model, routing any unsettled binding directly to uncertainty
  recovery instead of repeating a potentially dispatched call;
  `worker.py::_v6_committed_operation_ids` reconciles against the operation
  entries persisted in `ConversationGraphState.entries`.
- **Fenced checkpointer `_inflight_put` safety (D11):**
  `GuardedPostgresSaver.put` (`runs/sessions/checkpointer.py`) assigns and
  clears `self._inflight_put` strictly inside `self._guard_lock` with a
  `try/finally` reset so a rejected or failed `put()` can never leave a stale
  `_inflight_put` allowing a later `put_writes()` to bypass the accepted-head
  check.
- Retain `load_committed_stage`/`commit_stage_result` and public response
  identity/outbox intent. Every side-effect boundary commits evidence before a
  checkpoint references it. Lost uncommitted output remains a charged explicit
  disposition, not a fabricated recoverable result.
- Recovery validates accepted checkpoint/head/receipt and current claim/epoch
  before loading cursor or pending writes.
- Explicitly adjudicate the existing pending-write fan-in residual noted in
  `checkpointer.py` and Task 19F: a different LangGraph task identity against a
  lagging parent is accepted under the current live owner. Do not confuse that
  framework task identity with a product TaskRecord or automatically call it
  a stale-writer breach. Prove the legitimate fixed-graph ordering and foreign/
  stale-owner refusal; record a task-local safety disposition and reviewer
  verdict. If required isolation needs new durable fields, stop for the §8.2
  schema amendment before coding. An unresolved safety obligation blocks P18;
  an optional stricter per-parent budget needs an explicit rationale/owner.

- [ ] **1. RED:** parameterize
  `test_kill_after_commit_before_checkpoint_does_not_repeat_effect` over model
  stage (`interpret`, `draft_plan`, `task_step`, `assess_next`,
  `diagnose_failure`, `synthesize_answer`), tool publication, wait record and
  final response/outbox;
  `test_stage_input_receipt_is_compact_and_replays_after_response_commit`;
  `test_failed_put_clears_inflight_put_and_blocks_stale_put_writes`;
  `test_unsettled_call_binding_blocks_duplicate_task_step_generation`;
  `test_changed_evidence_or_model_binding_cannot_reuse_stage`;
  `test_stale_put_and_put_writes_after_lease_expiry_have_zero_effect`;
  `test_unsettled_dispatch_remains_uncertain_without_replay`;
  `test_checkpoint_first_and_response_first_crashes_publish_one_final_answer`;
  `test_actual_graph_fanin_never_admits_foreign_or_stale_owner_writes`;
  `test_recovered_active_interval_and_publication_settle_once`;
  `test_unrelated_conversation_progresses_during_model_and_artifact_io`.
  Two real child processes attest their own DB/schema connections and reach
  barriers; identify the losing writer and inspect pending writes as well as
  final rows. Thread-only competition does not close P18.
  Exercise lease expiry before takeover and during the transaction, epoch
  change, cancellation and archive on both saver paths. Compare blobs,
  receipts, pending writes and accepted-head fields, not only checkpoint count.
  Repeat publication with two distinct operations in one run: once-only by
  operation identity must not collapse legitimate separate outcomes.

  ```python
  assert child_database == "openship_test"
  assert child_schema == scope.schema
  assert committed_effect_count == 1
  assert stale_writer_pending_writes == 0
  assert uncertain_dispatch_count_after == uncertain_dispatch_count_before
  ```

- [ ] **2. Verify RED:** CF replay; selected new PG module plus current
  checkpoint/ownership modules. Attribute the earlier intermittent pending-write
  `OwnershipError`; do not rerun it until green without preserving evidence.
- [ ] **3. Implement:** reconcile authoritative committed deltas before any paid
  call; fix `_inflight_put` locking/cleanup, compact replay-safe stage receipts,
  unified `evidence_digest`, and `_bound_step` uncertainty guard; guard both
  saver write paths transactionally. Use the already locked saver interfaces,
  not a different checkpoint engine. Keep transactions short and no row locks
  across network calls.
- [ ] **4. GREEN:** CF (including `tests/test_v6_native_replay.py`),
  `CGALL(7)`, `PGALL(7)`, LINT, API. Demonstrate one accepted lineage, exactly one
  committed effect per identity, unchanged uncertain dispatch count and no fresh
  model call for an already committed stage.
- [ ] **5. Commit/review:** `fix: reconcile native stages under fenced ownership`.
  P17/P18/P27's restart leg and D11's checkpointer/receipt half are green at G3.

#### Task 8: Preserve new-session lifetime and prove secrecy on failure

**Depends on:** Task 7's accepted lineage and crash reconciliation.
**Exit:** native history/bytes/events survive lifecycle boundaries; actual
inconsistent restore blocks admission across every door; archive/restore never
silently unblocks `blocked`/`waiting` sessions; old generations remain untouched
by every global sweep; credential/error leaks closed.

**Files**

- Modify `apps/api/src/openship/events/retention.py`,
  `apps/api/src/openship/workspace/maintenance.py`,
  `apps/api/src/openship/artifacts/maintenance.py`,
  `apps/api/src/openship/chat/lifecycle.py`,
  `apps/api/src/openship/runs/sessions/{restore,admission}.py`,
  `apps/api/src/openship/runs/tasks/continuation.py`,
  `apps/api/src/openship/runs/{queue,worker}.py`, and
  `apps/api/src/openship/messaging/connection.py`.
- Create `apps/api/tests/test_v6_native_lifetime.py`,
  `apps/api/tests/test_v6_native_secrecy.py`,
  `apps/api/tests/integration/test_v6_native_lifetime_postgres.py`.
- Adapt `apps/api/tests/integration/test_planning_v2_qualification_postgres.py`
  (updating `HEAD_REVISION` to `planning048`, `state_version=2`, stamping
  `Conversation.agent_runtime = RUNTIME_GENERATION` on seeded conversations so
  `GuardedPostgresSaver._validate_owner` passes, adding
  `owned_planning_v2_scope`, and importing `_emit_repair_exhausted` from its
  Task 5 home rather than `runs/task_graph.py`),
  `apps/api/tests/fixtures/planning_v2/broker.py` (19H credential-render
  surfaces), and the existing restore PG module with the new-generation case.

**Interfaces**

- Retain `validate_restored_session(...) -> SessionConsistencyReport`,
  `ensure_execution_allowed(...)` (wired into real `admit_session_input`,
  `admit_task_successor`, and `submit_tool_run` doors), and maintained admission
  suspension. Make `block_inconsistent_session` idempotent against
  `uq_session_stage_key_digest`, and fix `_frontier_findings` so legitimately
  queued (unadmitted) inbox entries do not false-positive as `frontier_mismatch`.
- Use Task 1's `native_conversation_predicate()` / `native_session_predicate()`
  consistently across **every** sweep and recovery surface:
  `events/retention.py` (including `_message_disposition_retention_filter`'s
  `~outbox_exists` branch and `prune_events` preserving `Event.run_id IS NULL`
  conversation events for conversations with a live `ConversationSession`,
  while keeping expired sessionless runs prunable so
  `test_v6_native_connected.py`'s retention proof remains intact),
  `workspace/maintenance.py` (`verify_restored_artifacts`, `plan_workspace_purge`,
  `purge_workspace`), `artifacts/maintenance.py` (`reconcile_artifacts`,
  `verify_restored_with_audit`), `runs/sessions/restore.py::audit_restored_sessions`,
  `chat/lifecycle.py`, and `runs/queue.py::claim_next`. Unknown/old
  conversations are strictly excluded.
- Native session artifact protection (`workspace/maintenance.py`) protects ALL
  session-referenced artifacts after terminal runs: uploaded inputs, published
  `ToolOperation` deliverables, `PythonSourceVersion` artifacts, diagnostics,
  and `TaskInputBinding`s—not only diagnostics and input bindings.
- Archive/unarchive (`chat/lifecycle.py::_suspend_sessions` / `_resume_sessions`)
  must **preserve** `blocked` (restore-suspended) and `waiting` dispositions
  without adding any new DB column (§8.2): leave `"blocked"` and `"waiting"`
  unchanged during archive (or restore `"blocked"` from restore audit records
  and `"waiting"` from open `TaskDecisionRecord`s on unarchive), AND enforce
  `Conversation.archived_at is None` and `Project.archived_at is None` inside
  `admit_task_successor` and `submit_tool_run` so an archived waiting session
  can never admit a successor or manual tool while archived.
- Credential/privacy inventory explicitly covers config-text locals, connection
  maps, auth parse/exception rendering (`messaging/connection.py::load_credentials`
  stripping `json.JSONDecodeError` `from error` raw-doc chaining;
  `worker.py` unhandled exception `finalize` avoiding raw `str(e)`), child
  environments, and public responses. Keep only named credential bindings, never
  credential values in durable state.

- [ ] **1. RED:**
  `test_terminal_run_retention_preserves_native_context_bytes_and_conv_events`,
  `test_workspace_and_artifact_sweeps_protect_all_native_uploads_outputs_and_sources`,
  `test_archive_and_unarchive_preserve_blocked_and_waiting_session_dispositions`,
  `test_missing_restore_bytes_block_real_admission_and_successor_and_manual_tool`,
  `test_block_inconsistent_session_is_idempotent_and_queued_inbox_is_not_mismatch`,
  `test_old_active_and_terminal_data_are_untouched_by_all_sweeps_including_global_audits`,
  `test_config_connect_auth_and_worker_failure_renders_hide_sentinel`,
  `test_incompatible_private_continuation_never_enters_request_or_public_json`,
  `test_running_session_retention_preserves_active_evidence`,
  `test_long_wait_expiry_retains_context_for_a_new_task`,
  `test_coordinated_restore_preserves_complete_native_journey`.
  Assert real file hashes/checkpoint data, not only row existence; use synthetic
  secret sentinels and inspect captured logs/exceptions without printing them.
  Run the original journey's created records through archive/restore and
  retention, including source/report bytes, uploads, outputs, conversation-level
  events, and pending-write lineage. A coordinated backup/restore of the lane's
  app/checkpoint/artifact stores must restore one executable consistent session;
  an independently broken copy fails actual admission (and stays blocked even
  if archived and restored). Do not seed the connected success after restoring.

  ```python
  assert checkpoint_bytes_after == checkpoint_bytes_before
  assert artifact_sha256_after == artifact_sha256_before
  assert restore_refusal_code == report.report_classes[0]
  assert admission_refusal_reason == RESTORE_BLOCKED_REASON
  assert secret_sentinel not in captured_renderings
  assert old_rows_after == old_rows_before
  ```

- [ ] **2. Verify RED:** CF lifetime/secrecy; selected owned-schema PG lifetime,
  qualification, and restore modules.
- [ ] **3. Implement:** protection follows current session references, not last
  run status. Scope every global maintenance/audit/retention/claim sweep to
  native predicates; preserve `blocked`/`waiting` across archive/unarchive; wire
  `ensure_execution_allowed` into real admission doors; explicit rebuild remains
  audited and outside automatic recovery. Close each inventoried failure-render
  leak (`connection.py`, `worker.py`, `broker.py`) rather than claiming blanket
  secrecy.
- [ ] **4. GREEN:** CF (including lifetime/secrecy modules),
  `CGALL(8)`, `PGALL(8)`, LINT, API. Preserve the old governance/evidence ledger
  while recording exactly which hygiene/lifecycle residues are demonstrated.
- [ ] **5. Commit/review:** `fix: retain native continuity through lifecycle boundaries`.
  P20, D11's lifecycle/secrecy half, and P21's reached G3 surfaces may close;
  child-env/browser surfaces stay with Tasks 11/12. Record each 19F
  lifecycle/hygiene residue by exact ID and evidence, not a blanket assertion
  that all credential surfaces are safe.

### Phase 4 — Presentation, removal, services and full qualification

#### Task 9: Coherent projections, full 7-kind wait UI, and usable browser recovery

**Depends on:** Task 8 and the product-created canonical task/decision history.
**Exit:** one honest public projection across events, mounted UI, and snapshot
(covering canonical plan steps/verdicts, all 7 wait kinds, coded corruption
refusal, and post-reload lane-debt recovery); browser/process proof remains
Task 12.

**Files**

- Modify `apps/api/src/openship/runs/tasks/{v6_projections,state,v6_state,v6_decisions,routes}.py`,
  `runs/nodes/waits.py`, `runs/sessions/projections.py`,
  `events/{schemas,service,routes}.py`, `execution/projections.py`.
- Modify `apps/web/src/{types/index.ts,services/api.ts}`,
  `apps/web/src/stores/{chat.ts,taskProgress.ts}`,
  `apps/web/src/components/chat/{TaskDecision,TaskTimelineEntry,PythonOperation,SessionStatus}.vue`,
  `apps/web/src/views/ChatView.vue`.
- Extend `apps/web/tests/{ChatStore,PlanningV2Mount}.test.ts`;
  create `apps/api/tests/test_v6_native_public_projection.py`;
  update `apps/api/tests/test_planning_v2_public_api.py` and
  `docs/testing/v6-native-test-transition.md` (explicit transition re-pin for
  `test_alpha_seam_run_and_task_views_stay_task_consistent`, replacing silent
  loss with coded refusal).

**Interfaces**

- Native public plan/step fields are projections of Task 2's canonical plan
  loaded via `read_canonical_plan()` (verifying canonical digest and raising a
  coded 409 refusal on tamper/corrupt bytes instead of an uncaught 500 or
  silent omission). Extend `TaskSummaryV2` (`runs/tasks/v6_projections.py` and
  `apps/web/src/types/index.ts`) to expose canonical plan `goal`, `summary`,
  ordered `steps` (with per-step status/verdicts), and all 7
  `TaskDecisionRequestV2` wait kinds (`plan_confirmation`, `clarification`,
  `configuration`, `recovery`, `execution_continuation`, `repair_cycle`,
  `combined_continuation`) plus optional safe `prompt`/`diagnosis`. No
  fixture-only command fields or legacy plan adapter.
- Reconcile inherited projection residues explicitly: observed exit/completion
  facts reach both event and reload, native runtime/task discriminators agree
  (fixing `events/service.py` 17A-2 divergence so corrupt pairs return a coded
  refusal rather than disappearing from both views or appearing in both), and
  corrupt `request_json` in `project_task_decision_binding_v2` returns a coded
  refusal rather than silently returning `None`. No legacy execution
  compatibility is required to preserve generic historical reads.
- Extend `events/schemas.py` (`V6_EVENT_SCHEMAS`, where `task.repair_exhausted`
  is already registered) and the v6 emitters in `runs/tasks/{state,v6_state,v6_decisions}.py`
  and `runs/nodes/waits.py` to emit schema-2 plan/wait/verification events
  backed by `TaskSummaryV2`, and update
  `apps/web/src/stores/taskProgress.ts` (`V6_FOLDED_TASK_EVENTS`) to fold
  `task.repair_exhausted` plus those schema-2 plan/wait/verification events;
  clear `decisionBinding` when resolved (`pending_decision_id` changes/clears);
  validate `action` against `binding.request.kind` in `v6CommandFor`; add
  `markReadOnlyV2` synced from `ChatView.vue`.
- Upgrade `TaskDecision.vue`, `TaskTimelineEntry.vue`, and `ChatView.vue` to
  render and operate **all 7 v6 wait kinds** required for Task 12 browser J01:
  - `plan_confirmation` (`confirm` / `reject` alongside canonical plan steps on
    `TaskTimelineEntry.vue`);
  - `clarification` (displaying the prompt and wiring `clarificationReplyContext`
    for v6 FIFO replies via `submitMessage`);
  - `configuration` (`resume_configuration`);
  - `recovery` (`abort` / `repeat_step` / `continue_next` with diagnosis);
  - continuation waits (`continue_execution` / `authorize_repair_cycle` /
    `continue_and_repair` / `stop_task`, plus a real text input for
    `provide_guidance` instead of emitting `null`).
  Fix `chat.ts::submitMessage()` to forward `agent_mode` and
  `agent_mode_revision` consistently with `sendMessage()`.
- Preserve authenticated decision snapshot bindings and idempotent request IDs.
- Fix `chat.ts::retryV6Refresh(taskId)` and `foldSnapshotV2Surfaces()`:
  populate `v6TaskConversation` on snapshot reload (not only live SSE events),
  remove the `decisionPendingRefresh !== true` early return that hides pure
  lane debt, and re-arm **only** lanes attributed to `taskId` via
  `taskLaneFor(convId, runId) === taskId` (or expose `retryTaskLaneRefresh(taskId)`
  over the same task-scoped filter). It uses the maintained authenticated
  snapshot/lane reads and never authorizes task continuation or sends a
  decision command.
- Mount the task-scoped refresh control on `TaskTimelineEntry.vue` when
  `laneDebtForTask(taskId) > 0`, even when no decision is open and no last
  result exists. Keep decision retry and lane-refresh semantics separate; no
  silent automatic convergence promise.

- [ ] **1. RED:**
  `test_event_snapshot_canonical_plan_parity` (including plan steps, revisions,
  and all 7 wait kinds),
  `test_native_discriminator_corruption_is_coded_not_lossy`,
  `test_corrupt_plan_bytes_or_decision_binding_refuse_with_coded_409`,
  `test_python_exit_source_report_and_revision_match_event_and_reload`
  at API level; web cases
  `v6 plan confirmation renders canonical steps and approves exact digest`,
  `v6 clarification binds composer FIFO reply and guidance carries text`,
  `v6 task.repair_exhausted folds and clears resolved decision binding`,
  `retained debt after reload has a working task-scoped refresh control`,
  `retained debt without an open decision is retryable`,
  `stale overlap cannot erase newer evidence`,
  `lost decision ack retries the same request id`,
  `a metadata-only chart never renders a verified axis claim`,
  `hostile diagnostics and internal envelopes stay inert/private`.
  Mount the real ChatView/card tree and trigger the actual control; assert the
  authenticated read dispatched, debt covered by server evidence, only the
  target task's lanes refreshed, and no decision/grant command issued by
  refresh alone.

  ```typescript
  expect(retryPayload.client_request_id).toBe(firstPayload.client_request_id)
  expect(authenticatedReadCalls).toHaveLength(1)
  expect(continuationCommandCalls).toHaveLength(0)
  expect(laneDebtForTask(taskId)).toBeGreaterThan(0)
  expect(reloadedTask).toEqual(streamedTask)
  ```

- [ ] **2. Verify RED:** CF projection; from `apps/web`,
  `pnpm test:run tests/ChatStore.test.ts tests/PlanningV2Mount.test.ts`.
- [ ] **3. Implement:** fold one current projection for streaming/reload, retain
  task/run/operation/canonical-plan linkage, all 7 wait-kind UI controls,
  bounded task-scoped refresh recovery (including after reload), and honest
  status/copy. Distinguish delivered run, partial task and verified task; no UI
  consent inference.
- [ ] **4. GREEN:** CF, `CGALL(9)` (now including `test_v6_native_public_projection.py`),
  `PGALL(9)`, LINT, API and WEB. Record new web test counts against 46/506;
  mounted proof does not yet close browser P22.
- [ ] **5. Commit/review:** `feat: present native continuity and recover retained refreshes`.
  D12's API/web projection half closes here.

#### Task 10: Remove obsolete agent execution paths without losing safety tests

**Depends on:** Tasks 2–9 replacement coverage, including complete CF master
journey (`J01`) and autonomous re-plan journey (`J02`).
**Exit:** one current agent implementation with manual doors retained,
`/turns` v1–v5 bypass closed, non-mutating old-generation deliveries, and
every `task_graph` caller cleanly migrated or retired through the reviewed map.

**Files**

- Modify `apps/api/src/openship/runs/{dispatch,routes,service,worker,resume}.py`,
  `runs/tasks/{contracts,inference,state,routing,clock,decisions,inputs,recovery,routes,projections}.py`,
  `runs/sessions/contracts.py` (removing stale `state_version: Literal[1]` and
  duplicate `SessionOwner`), `capabilities/catalog.py` (removing stale
  `"runs/agent_graph.py"` references), `messaging/{command,delivery}.py`, and
  current native consumers identified by import search. Relocate shared
  `ModelResult` out of `runs/graph.py` (currently imported by `runs/worker.py`)
  before deleting `runs/graph.py`.
- Delete `apps/api/src/openship/runs/task_graph.py` (after Tasks 4–6 migrated
  all 20 algorithms including `_bind_workspace_inputs_for_step`,
  `_project_gateway_refusal`, `_emit_repair_exhausted`,
  `_settled_failure_repair`, `_synthesize_answer`, `_close_interrupted_calls`,
  `completion_stop_v6`, and `classify_revision`),
  `runs/sessions/bootstrap.py` (superseded by new-conversation scope; zero
  product callers), and superseded chat-agent factories (`runs/graph.py`,
  `runs/agent_graph.py`) once an import/caller inventory proves they serve
  legacy agent execution alone.
- Close the legacy `POST /api/runs/{conversation_id}/turns` (`submit_turn`)
  bypass for native conversations (and remove v1–v5 `_tool_chat_execution` /
  `resume_chat_python` agent branches), remove unused legacy `_is_first_message`/
  `_conversation_history`/`_chat_system_prompt`/`state["messages"]` and
  `_v6_wait_commit_matches` from `worker.py`, and gate `worker.py`'s `finally`
  `assign_next_message` by `native_conversation_predicate`.
- Preserve manual tool/analysis modules (`submit_tool_run`, `_process_tool_job`,
  `sandbox_analysis`, AWS operator tools) used by maintained tool APIs, and keep
  all existing data and migration files untouched.
- Update `docs/testing/v6-native-test-transition.md` with explicit
  rewrite/retirement entries (naming replacement node IDs and retained safety
  assertions) for **every** affected module before any deletion, including:
  - PG7/PGALL & CGALL callers of `task_graph` (`test_planning_v2_qualification_postgres.py`
    is already decoupled in Task 8):
    `test_planning_v2_migration_postgres.py`,
    `test_v6_composed_worker_postgres.py`,
    `test_v6_native_durable_g0_postgres.py`,
    `test_v6_native_connected.py`, `test_v6_native_worker.py`,
    and `apps/api/tests/test_testselect.py` (selector mapping for `task_graph.py`);
  - unit/integration callers of `task_graph`, `bootstrap`, `graph`, and
    `agent_graph`: `tests/fixtures/planning_v2/journey.py`,
    `tests/test_planning_v2_journeys.py`,
    `tests/test_planning_v2_integration_journeys.py`,
    `tests/test_planning_v2_public_api.py` (`_settled_failure_repair` re-pointed
    to Task 5's home), `tests/test_session_stage_replay.py`,
    `tests/test_task8_end_to_end.py`, `tests/test_task8_gateway_input_chain.py`,
    `tests/test_task_active_time_v6.py`, `tests/test_python_repair_loop_v6.py`,
    `tests/test_session_bootstrap_retention.py`,
    `tests/test_task_graph.py`, `tests/test_task_recovery.py`,
    `tests/test_task_current_lifecycle.py`,
    `tests/test_conversation_inbox_clarification.py`,
    `tests/test_planning_v2_exhaustion.py`, `tests/test_task_allowances_v6.py`,
    `tests/test_task_verification_v6.py`,
    `tests/test_v6_checkpoint_b_qualification.py`,
    `tests/test_workspace_task_input_flow.py`, any remaining suites importing
    `runs.graph` or `runs.agent_graph`, and integration tests
    `test_task_graph_postgres.py`, `test_task_recovery_jetstream.py`,
    `test_task_recovery_postgres.py`, `test_task_restore_postgres.py`.
- Create `apps/api/tests/test_v6_native_dispatch_removal.py`. Keep every
  security/authority assertion; do not delete a test merely because it imported
  the old graph.

**Interfaces**

- Agent dispatch accepts only chat graph 6 plus matching runtime generation/
  state schema. `POST /api/runs/{conversation_id}/turns` refuses native
  conversations rather than creating v1–v5 runs.
- Old persisted agent runs receive a **non-mutating** unavailable disposition
  **before claim** (`messaging/command.py` must not write a `MessageDisposition`
  row on `session_generation_unavailable` / `conversation_runtime_unavailable`,
  and `messaging/delivery.py::_unclaimed` must not fall through to
  `"quarantine"` / `MessageFailure` / failure outbox creation); they are never
  claimed, failed, quarantined, or finalized by a v6 worker.
- Generic historical message/artifact reads need no execution compatibility.
- No `ExecutionConfigV5` object is constructed by current agent admission,
  planning, execution, verification or recovery. Shared non-agent contracts
  remain only where actual manual-tool callers require them.

- [ ] **1. RED:**
  `test_native_dispatch_imports_no_legacy_agent_factory`,
  `test_worker_has_no_nested_task_graph_or_inmemory_saver`,
  `test_legacy_turns_route_refuses_native_conversation_without_writes`,
  `test_old_delivery_is_not_claimed_mutated_or_quarantined`,
  `test_manual_tool_command_keeps_maintained_gateway_path`.
  Include executable import/call tests, not grep alone; use source/import
  inventory only as supporting evidence.

  ```python
  assert legacy_factory_calls == []
  assert nested_graph_invocations == 0
  assert unmapped_retired_test_ids == set()
  assert old_rows_after_delivery == old_rows_before_delivery
  assert old_message_dispositions_and_failures_added == 0
  ```

- [ ] **2. Verify RED:** CF removal module plus Task 1/8 exclusion suites; take a
  collected node-ID snapshot and compare it to Task 0's retirement map before
  deletion.
- [ ] **3. Implement:** close `/turns` bypass and old-generation delivery
  mutation/quarantine; remove obsolete routing, `task_graph.py`, legacy agent
  factories, `bootstrap.py`, and compatibility-only branches, simplifying
  current consumers directly. For each rewritten or retired test, record the
  exact replacement node ID and observed assertion evidence in
  `docs/testing/v6-native-test-transition.md` in the same change. Missing
  replacement coverage blocks removal; preserving a broken v5 test just to hold
  a pass count is not the solution.
- [ ] **4. GREEN:** CF, `CGALL(10)` (including `test_v6_native_dispatch_removal.py`),
  `PGALL(10)`, LINT, API and WEB. All retained current safety tests pass; no
  unexpected collection drop or service deselection. Update reconciled count
  floors and measured code head without rewriting historical counts.
- [ ] **5. Commit/review:** `refactor: remove superseded agent execution paths`.
  P24, D11's `/turns`/delivery half, and D12's `task_graph` retirement close
  only with the reviewed map, imports and actual dispatch proof.

#### Task 11: Owned process lanes and actual broker recovery

**Depends on:** Task 10's sole native execution path.
**Exit:** G4 real broker uses the maintained worker/consumer/relay, with owned
processes/resources and actual ACK/recovery rather than fixture-worker proof.

**Files**

- Create `apps/api/tests/fixtures/planning_v2/native_stack.py`,
  `apps/api/tests/full_stack/planning_v2_process.py`,
  `apps/api/tests/integration/test_v6_native_jetstream.py`.
- Extend `apps/api/tests/fixtures/planning_v2/{pg_scope,broker,model_transport}.py`,
  `apps/api/tests/test_planning_v2_lane_selection.py`, `apps/api/tests/conftest.py`.
- Modify `apps/api/src/openship/{messaging/{relay,command,delivery}.py,runs/worker.py}`
  only if a reached current-path recovery/delivery defect needs correction; keep
  its test first.
- Add `apps/api/tests/test_v6_native_stack_preflight.py`.
- Reconcile `apps/api/tests/integration/test_planning_v2_jetstream.py` in
  `docs/testing/v6-native-test-transition.md` (currently stale with pre-048
  `state_version=1`, missing `ExecutionConfigV6.runtime_generation`, and
  fixture `LaneWorker`): either update it to current native contracts or retire
  it with an explicit replacement mapping to `test_v6_native_jetstream.py`.

**Interfaces**

- `NativeStack` consumes the existing owned PG scope and construction-bound
  broker provisioner. Its worker/relay/API children use real entry points,
  native generation and static SDK transport. It must never import the old
  full-stack helpers (`test_manual_search.py` / `archive_browser_stack.py`)
  that CREATE/DROP databases.
- `planning_v2_process.py --role api|worker|relay` parses only the declared role;
  constructs the lane's known environment before startup. No ambient database
  URL, model key/profile, fixed port or dev account is inherited.
- `OPENSHIP_TEST_V6_NATIVE_JETSTREAM=1` explicitly selects the new broker file;
  additionally require the PG selector and process-env test URL. Selection
  preflight fails closed; absence of selection skips without connection.
- Use maintained `Worker.process_job`, relay failure-handoff publication and
  fetched-message delivery/ACK preparation. Fixture workers/manual ACK do not
  satisfy the qualification.
- Preflight process-env PG/NATS/sandbox selections before migration or child
  launch. Use existing owned-scope/broker construction and credential-file
  protections; `.env` is a source for authorized operator inputs, not an
  environment inherited wholesale by children. Children attest their own
  database/schema, broker scope and static model binding.

- [ ] **1. RED:**
  `test_child_env_cannot_inherit_manual_db_or_live_model`,
  `test_selected_missing_sandbox_profile_fails_before_launch`,
  `test_unselected_service_discovery_never_connects`,
  `test_failed_connect_releases_claim_and_cleans_only_recorded_resources`;
  real-broker cases `test_redelivery_after_worker_death_is_once_only`,
  `test_successor_fetched_delivery_acks_once`,
  `test_failure_handoff_uses_maintained_relay`,
  `test_expired_lease_recovers_without_duplicate_effect`,
  `test_duplicate_out_of_order_and_stale_generation_deliveries_do_not_execute_or_quarantine`,
  `test_final_answer_outbox_loss_and_wait_ack_recover_once`.
  Snapshot foreign resources before/after, identify connection ownership by
  credential exclusivity/nonce attestation, and inspect actual ACK ownership.

  ```python
  assert live_factory_calls == []
  assert foreign_resources_after == foreign_resources_before
  assert owned_resources_remaining == []
  assert successor_ids == {expected_successor_id}
  assert acked_message_id == fetched_message_id
  ```

- [ ] **2. Verify RED:** CF preflight/lane modules. Run selected broker RED only
  with explicit service permission; otherwise record BLOCKED, never fake GREEN.
- [ ] **3. Implement:** child environment allowlist, per-child DB/schema
  attestation, static model poison, runtime marker, bounded process lifecycle,
  recorded resource cleanup and failure-safe claim release. Reconcile
  `test_planning_v2_jetstream.py` in the transition map. Verify existing
  sandbox service/image readiness read-only; bind-mount drift is a reported
  prerequisite blocker, not permission to rewrite secret mounts.
- [ ] **4. GREEN:** CF, `CGALL(11)` (including `test_v6_native_stack_preflight.py`),
  `PGALL(11)`, LINT, API and the selected real broker command.
  Assert no leaked lane process/broker resource; foreign resources/dev services
  unchanged. Record all credential surfaces actually exercised on failure.
- [ ] **5. Commit/review:** `test: qualify native workers on owned service lanes`.
  P19 is green at G4; P23 remains Task 12.

#### Task 12: Prove the single agentic system on the actual sandbox and browser

**Depends on:** Task 11 and every earlier cumulative gate.
**Exit:** the complete original-master journey (`J01`) AND autonomous
mid-execution reasoning/re-planning journey (`J02`), not a collection of
unrelated component successes, qualified non-live on lane-owned services.

**Files**

- Create `apps/api/tests/full_stack/planning_v2_harness.py`,
  `apps/api/tests/full_stack/test_planning_v2.py`,
  `apps/web/tests/full-stack/planning-v2.spec.ts`.
- Extend Task 11's native stack and static fixtures; use the actual OpenSandbox
  client/gateway and qualified managed image, not prewritten image/results.
- Update `docs/operations/planning-v2.md` and `docs/validations.md` with
  executable current commands and measured boundaries.

**Interfaces**

- `NativeStack.run_browser()` calls
  `OPENSHIP_FULL_STACK_PLANNING_V2=1 pnpm test:e2e:full-stack --
  tests/full-stack/planning-v2.spec.ts` from `apps/web`.
  The harness injects lane URLs/account/conversation; never manual dev
  credentials.
- The browser owns creation of its fresh conversation and uses the actual
  authenticated UI/HTTP submission. Static responses may bind runtime-generated
  citation/record IDs through the transport fixture, never seed task/plan/
  operation/verdict rows.
- Fixture expected top-five rows come from Task 2's six-row CSV; numeric checks
  and decoded PNG image content (`ImageStructureCriterion` + bar-color pixel
  inspection) are independently inspected. Axis answer must cite retained
  inspection, not merely say a plausible label.
- Reuse the §1.4 scenario contract first introduced in Task 6 (`J01`). The
  browser submits discussion, FIFO clarification and exact-plan approval
  through the Task 9 v6 wait UI, observes actual KeyError/repair, waits for the
  graph's own verified END and synthesized final answer (with session returning
  to `idle`), then the harness kills/restarts the worker and the browser
  reloads. The same browser conversation requests blue bars with the exact
  retained CSV **without re-uploading or manually re-attaching it**—invoking
  discovery/evidence binding and mid-execution reasoning/planning (`J02`).
  Independently decode the PNG output and check bar color, data and requested
  result; merely finding a valid PNG or an "all done" message fails the
  assertion.
- Keep one same-task continuation witness in this sequence: at an admitted
  episode boundary, the authenticated UI consumes the bound request after
  restart and a lost-ACK retry yields the same successor/result. No fixture
  HTTP call may impersonate the browser action, and no direct task-function
  call may stitch together an otherwise unreachable graph edge.

- [ ] **1. RED:**
  `test_original_master_journey_actual_sandbox_and_browser` (**J01 G4**),
  `test_autonomous_discovery_replan_and_synthesis_actual_sandbox_and_browser`
  (**J02 G4**: exploratory workspace read -> automatic `assess_next` ->
  visible plan revision 2 -> approval/execution -> verified PNG/output ->
  synthesized answer),
  `test_actual_chart_end_restart_ranking_axis_and_style_followup`,
  `test_actual_keyerror_repair_wrong_result_and_exhaustion`,
  `test_actual_uncertain_dispatch_has_no_automatic_replay`.
  Browser journeys:
  `discuss clarify approve repair END restart and blue-bars followup in one conversation`,
  `discovery triggers automatic plan revision and evidence-backed answer`,
  `same conversation survives END restart and reload`,
  `lost decision acknowledgement yields one successor`,
  `lane debt recovery and hostile diagnostics stay honest`.
  Assert stable root thread across runs, session `idle` between episodes,
  paired tool exchanges retained across restarts, correct different-task
  membership, actual old artifact staging bytes, graph's own verified `END`,
  exact command/operation counts, and normalized stream==reload snapshots.
  The first Python test launches and requires the first Playwright journey;
  neither can pass by running only its API or mounted-component half. Compare
  request digests, task/run memberships, source ancestry, retained report bytes,
  grants/reservations and operation IDs across the whole trace. Assert no
  authority transfer to the new follow-up task and no reexecution of verified
  origin work. Supplemental wrong-result/exhaustion/uncertainty cases remain
  mandatory; they do not replace the central combined sequence.

  ```python
  assert current_thread_id == initial_thread_id
  assert top_five == ["Fir", "Elm", "Dogwood", "Cedar", "Birch"]
  assert live_model_requests == 0
  assert uncertain_automatic_replays == 0
  assert actual_sandbox_output_inspections > 0
  ```

- [ ] **2. Verify RED:** selected full-stack command with explicit service
  permission; missing selected prerequisite fails. Do not use the existing
  user's conversation as setup, and do not mark component-only evidence P23.
- [ ] **3. Implement:** complete the static scripts and orchestration fixtures.
  If a product defect is reached, add the narrow regression and fix in its
  owning product module, with scope recorded and reviewed; do not patch around
  it in the fixture. Keep default ceilings visible. Split the connected base
  journey into bounded tasks/episodes rather than widen limits to fit a script.
  When an admitted episode expires mid-deliverable, the actual authenticated UI
  confirms the bound episode continuation; do not silently renew work.
- [ ] **4. GREEN:** CF changed fixtures, `CGALL(12)`, `PGALL(12)`, LINT, API,
  WEB, Task 11 real broker and full-stack/browser, sequentially. Capture
  actual package/image identities, counts, live factory count zero and owned
  teardown proofs.
- [ ] **5. Commit/review:** `test: prove native v6 continuity across sandbox and browser`.
  P22/P23, `J01`, and `J02` close only with the actual G4 evidence. No
  narrowed-scope close if any mandatory service/browser leg is unrun. Update
  §8.4 and the master ledger; explicitly hand original Task 20 its remaining
  live test/selection/human-acceptance obligations. Do not mark the master plan
  accepted or resume Phase 7B.

## 7. Acceptance-to-task map

| Property | Primary implementation owner | Required evidence / final owner |
| --- | --- | --- |
| P01 | Task 1 | CG0 new-conversation eligibility and HTTP→worker path |
| P02 | Task 1/3/7 | CG0 two turns/no bridge; G3 restart |
| P03 | Task 1/8/10/11 | Old-row/file fingerprints across migration, submission, scans and delivery |
| P04 | Task 1/3 | CG0 invalid interpretation; G1 axis/citation behavior |
| P05 | Task 2/4/6 | Canonical writer/reader/verifier and real PG composed worker (Task 2); generalized 7-criterion drafting over artifacts & observations (Task 4); connected exact-digest approval & D2 closure (Task 6) |
| P06 | Task 2/5 | CG1a: product-created plan → verify → END (Task 2); evidence-grounded `synthesize_answer` and `completion_stop_v6` (Task 5) |
| P07 | Task 3/4/6 | CG1 restart/style follow-up with exact artifact; dynamic `bind_workspace_reads_for_step` and no user re-attachment in J01 |
| P08 | Task 3 | CG1 axis answer with inspected evidence/no plan |
| P09 | Task 3/6 | G1 top-five + G3 default-episode continuation |
| P10 | Task 4 | G2 model-selectable matrix (all 8 citable & natively verified without fake sidecar CSVs, v6 `profile_id` working) and operator/manual doors with production `import_manual_outcome` |
| P11 | Every connected task | No seeded task/plan/attempt/operation/verdict; final audit |
| P12 | Task 5 | G3 KeyError → corrected source → verified same step (including real PNG `ImageStructureCriterion`) |
| P13 | Task 2/4/5 | Wrong result/zero exit/unsupported check unverified across all 7 criterion families |
| P14 | Task 5/6 | Exact attempt/early-stop/exhaustion counts + D3 default-ceiling proof (Task 5); 6-dimension linear grants (`count != 1` unlocked), `RunBudget` across all stages, and independent episode/execution/repair/combined grants (Task 6) |
| P15 | Task 6/7 | Typed wait tests across all 7 kinds / 12 actions, real `Command(resume=...)`, PG restart, browser-absent resume |
| P16 | Task 6/11 | Successor identity/accounting on real `GuardedPostgresSaver` checkpoints (zero fake checkpoint IDs), no-`user_msg` successor execution, multi-wait delivery, and real JetStream delivery |
| P17 | Task 7 | Reached-barrier CF/PG kills across all stages, compact replay-safe stage receipts, `_bound_step` uncertainty guard, and no uncertain replay |
| P18 | Task 7 | PG process competition, both saver paths, locked `_inflight_put` cleanup, stale pending writes |
| P19 | Task 11 | Selected real JetStream worker/relay/ACK/lease expiry and non-mutating/non-quarantining old-generation delivery |
| P20 | Task 8 | CF/PG lifetime/restore across all maintenance/retention/audit doors with real bytes, preserved `blocked`/`waiting` archive dispositions, and admission refusal across all doors |
| P21 | Task 3/8/11/12 | Context/secrecy (`connection.py`, `worker.py`, `broker.py`) plus child-env/error-render/browser probes |
| P22 | Task 9/12 | Mounted web (canonical plan steps, all 7 wait kinds, post-reload task-scoped lane-debt recovery, coded discriminator refusal) and selected browser journeys |
| P23 | Task 11/12 | Actual OpenSandbox/browser command, preflight and teardown |
| P24 | Task 0/10 | Reviewed node-ID map (including all `task_graph` callers), `/turns` bypass closed, import/dispatch proof and full suites |
| P25 | Task 0 | Launcher executes real tests, all-empty fails, hook reproduced |
| P26 | Task 3/4 | Overflow blocks before model dispatch across every reasoning/planning/execution stage (post-prompt check) |
| P27 | Task 1/3/4/7 | Complete history and origin-qualified paired tool calls/results across END/restart/provider change; separated inbox frontier vs entry sequence; `idle` session release |
| P28 | Separate | Explicitly authorized live-provider acceptance |
| J01 (master Task 19) | Task 6/12 | One discuss → clarify → approve → KeyError → repair → verified END + synthesized answer → restart/reload → exact-data blue-bars PNG journey without re-upload; CF first, actual sandbox/browser final |
| J02 (Revision 4 autonomy) | Task 5/12 | One exploratory step → automatic `assess_next` reasoning → visible canonical plan revision 2 → dynamic workspace-read binding → verified deliverable → synthesized answer; CF/PG first (Task 5), actual sandbox/browser final (Task 12) |

No row is checked off while only its lower-level half passes.
J01 and J02 are traceable original-master acceptance cases, not a renumbering of
the spec's P01–P28.

## 8. Test transition, schema and residue ledger

### 8.1 Test transition rules

Task 0 records exact node IDs before changes. Per-task retirement updates include
old node, reason it was compatibility-only, replacement node(s), retained
assertions, observed RED/GREEN and reviewer verdict. Rewrites that preserve a
security assertion are not classified as optional deletion.

Tasks 1-9 adapt their affected current-contract test constructors in the same
change. If a compatibility-only test must retire before Task 10, its Task 0 map
replacement must already pass and its reviewer must explicitly accept the
retirement. Task 10 is the final removal/import audit, not permission to leave
earlier commits with failing or silently deselected suites.

Keep current semantic/authority tests even if their setup constructs the
obsolete plan shape; rewrite their setup to the canonical contract. Retire only
tests whose requirement was to execute/read v5 as an agent.

The original API `2,890/29/0` and web `46/506` measurements remain historical.
For each new head record added/replaced/retired counts and unexpected
differences. The active gate is zero unexplained regression, nonempty execution
and replacement safety coverage—not an artificial promise that removal adds
tests.

### 8.2 Schema boundary

Only Task 1 introduces revision 048. Existing JSON plan rows support the new
canonical contract, and old generations are excluded, so do not rewrite old plan
payloads. If a later task proves a schema change is required, stop and amend its
explicit file/DDL/data-preservation scope before coding.

Old stored values and applied migration bytes stay intact. A populated owned
schema can contain old records purely to prove they remain untouched; it is not
compatibility qualification. No development migration command appears in this
plan.

### 8.3 Previous Task 19 residues and the promised missing files

| Previous gap | Required owner/result here |
| --- | --- |
| `plan_invalid` PG gate | Task 2: real canonical write→execute→verify passes; PG7 identity retained |
| Exit-5 `api-tests` governance exception | Task 0: natural hook selects/executed tests and reports genuine empty runs |
| Lost/inconsistent prior evidence/context | Task 3: same catalog, complete normalized history, actual follow-ups |
| No-progress evidence | Task 5: two distinct source versions/same normalized failure reach early stop; no new identical-source reuse authority |
| R10 pinned-episode admission gap | Task 2: actual pre-claim server admission; exact caps observed, defaults unchanged, no Run rewrite |
| Pre-plan clarification and material revisions | Task 6: no dummy plan; bound FIFO clarification, visible revision, fresh approval and selective invalidation |
| Independent grants and cumulative accounting | Task 6: connected complete matrix, monotonic usage, no reset/compounding or guidance-paid work |
| 19F lifecycle/hygiene | Task 8/7/11: reached lifecycle/error-render/child-env cases, remaining inventory explicit |
| 19F pending-write fan-in/per-parent budget residual | Task 7: distinguish legitimate framework ordering from stale/foreign authority, demonstrate safety or obtain a schema amendment; no silent waiver |
| 19F publication contention/settlement residues | Task 7: reached barriers, actual loser disposition and once-only charges; two operations remain distinct |
| 17A/18/19C exit and discriminator residues | Task 9: reuse delivered outcome emitter, qualify event/reload exit facts and coded corrupt-native refusal; no duplicate emitter |
| 19G worker/relay/ACK/lease-expiry/cleanup | Task 11: real maintained doors and recorded-owned cleanup |
| 19D/19H browser/debt/order halves | Task 9/12: usable authenticated refresh plus real browser interleavings |
| Promised but absent `apps/api/tests/full_stack/planning_v2_harness.py` | Task 12 creates it and uses it |
| Promised but absent `apps/api/tests/full_stack/planning_v2_process.py` | Task 11 creates it and uses it |
| Promised but absent `apps/api/tests/full_stack/test_planning_v2.py` | Task 12 creates it and uses it |
| Promised but absent `apps/web/tests/full-stack/planning-v2.spec.ts` | Task 12 creates it and runs it |

These four files are explicit deliverables, not optional follow-ups. A final
close that leaves any of them absent is not a complete qualification.

#### Revision 4 mid-flight audit gaps (2026-11-25, Tasks 4–12 only)

| Audited gap (spec §12) | Owner | Required closure |
| --- | --- | --- |
| D7: `validate_plan_draft` rejects 6 of 7 criterion families, requires `"under key X"` + single-CSV regex & literal `goal in request_text`, skips `model_selectable` | Task 4 | **CLOSED (Task 4, 2026-11-26):** Generalized draft validator to all 7 families over artifacts & committed observations (`runs/tasks/{inference,v6_contracts,v6_verification}.py`), removed fake sidecar CSVs across all 8 capabilities in `test_v6_native_abilities.py`, preserved byte-recomputed CSV checks & unsupported abstention (`CGALL(4)` 87 passed; `test_v6_native_plan_verification.py`) |
| D8: Missing tool-pair persistence in `execution.py`, `history.py` stripping assistant `tool_calls` & crashing on private continuation, mixed inbox/entry sequences in `context.py`, `evidence.py` dropping prior/observation/failed/`report`/`missing` refs, 16-artifact cap, unreleased `SessionOwner` after END, unwired `import_manual_outcome` | Task 4 | **CLOSED (Task 4, 2026-11-26):** Persisted & paired origin-qualified (`run:{run_id}:{logical_call_id}`) tool exchanges, separated `input_frontier` from `SessionEntry.sequence`, expanded `EvidenceCatalog` without 16-artifact cap, wired production `import_manual_outcome` (`worker.py`, `sessions/admission.py`), and enforced canonical lock order + idle `release_session_owner` across all terminal doors (`CGALL(4)` 87 passed; `PGALL(4)` 56 passed; `API` 3093 passed) |
| D9: Rigid one-shot graph with no post-step reasoning (`assess_next`/`switch`), no `revise -> draft_plan`, no `synthesize_answer`, no `completion_stop_v6`, no bounded envelope correction, unwired `SessionRuntime.run_stage`/`RunBudget`, missing `bind_workspace_reads_for_step`/live policy, broken v6 `profile_id` in `python_tool.py` | Task 4 (stage/binding/profile) & Task 5 (reasoning/re-plan/synthesis) | **CLOSED (Task 4 + Task 5, 2026-11-26/27):** Task 4 closed `SessionRuntime.run_stage`, `RunBudget`, dynamic workspace-read binding, live policy, and v6 `profile_id`; Task 5 closed `assess_next`/`switch`, `revise -> draft_plan` (`classify_revision` on `TaskPlanV2`), `synthesize_answer`, `completion_stop_v6`, bounded correction (`corrections=1`), **D3**, and **J02** CF/PG (`CGALL(5)` 111 passed; `PGALL(5)` 60 passed; `API` 3117 passed) |
| D10: `allowances.py`/`v6_clock.py` hard-refusing `count != 1` & ignoring `TaskGrantRecord`; 2-dimension `GRANT_DIMENSIONS`, execution increments attached to `repair_cycle` grants, & base-as-hard-cap conflict; 3-kind/5-action `v6_decisions.py`; fake `accepted_checkpoint_id` in `continuation.py` crashing `GuardedPostgresSaver`; missing `Command(resume=...)` & successor no-`user_msg` crash in `worker.py`/`evidence.py`/`inputs.py`; multi-wait crash in `messaging/delivery.py`; transient deferral marked `failed` in `inbox/promotion.py` | Task 6 | Compute effective execution capacity from `kind == "execution_continuation"` `TaskGrantRecord`s (keeping anti-tamper `count` guard and stopping `repair_cycle` grants from carrying execution increments) across all 6 dimensions; implement all 7 wait kinds / 12 actions & real `Command(resume=...)`; remove fake checkpoint IDs & re-pin PG7/unit tests; fix successor worker/catalog/input/clarification/delivery/promotion paths (keeping `root_run_id == task.run_id`, passing `active_run_id=runtime.run_id`); close D2 | **Task 6 half CLOSED 2026-11-28 on the staged tree** (credential-free + PostgreSQL only): the `waits.py` node carries all 7 wait kinds / 12 actions and resumes through real `Command(resume=committed_identity)`; effective execution capacity now comes from `kind == "execution_continuation"` `TaskGrantRecord`s across all 6 renewable dimensions with the anti-tamper `count` guard kept and `repair_cycle` grants carrying no execution increments; the fake `accepted_checkpoint_id` writes are gone and the successor admits through the MAINTAINED `continuation.py::admit_task_successor` door at claim time (`runs/queue.py::_claim_run_exact`) with `runs/tasks/task_context.py::current_task_context` resolving an unpinned member run through its task's root snapshot; the transient inbox deferral keeps entries `queued` at HEAD's `ACTIVE_RUN_STATUSES` blocker (the killed owner's narrowing of that door REVERTED). Evidence: LINT clean, `CGALL(6)` 139/0, `PGALL(6)` 64/0, API lane `29 skipped, 3187 passed` 0 failed; the two lane reds re-pinned in the Task 6 close of `docs/testing/v6-native-test-transition.md` |
| D11: `_inflight_put` unlocked/un-reset on error in `checkpointer.py`; `commit_stage_input` storing full transcript & rejecting post-response replay; divergent stage `evidence_digest`s; unguarded global sweeps in `workspace/maintenance.py`, `artifacts/maintenance.py`, `restore.py`, `events/retention.py`, `queue.py::claim_next`; `chat/lifecycle.py` archive/unarchive erasing `blocked`/`waiting`; `connection.py` & `worker.py` raw error leaks; `/turns` v1–v5 bypass & old-delivery quarantine in `messaging/{command,delivery}.py` | Tasks 7, 8, 10, 11 | Lock/reset `_inflight_put` & compact replay-safe receipts (Task 7); native-scope all sweeps, preserve archive dispositions without new DB columns + check `archived_at` in successor/manual doors, wire `ensure_execution_allowed`, redact errors (Task 8); close `/turns` & old-delivery mutation/quarantine (Tasks 10–11) |
| D12: `TaskSummaryV2` missing canonical plan steps; Web UI missing non-continuation v6 wait controls & `provide_guidance` text input; `retryV6Refresh` post-reload & pure-debt bugs; lossy 17A-2 discriminator; uninventoried `task_graph`/`bootstrap`/`graph`/`agent_graph` callers across PG7/CGALL/unit suites; stale `test_planning_v2_jetstream.py` & `test_planning_v2_qualification_postgres.py` | Tasks 5, 8, 9, 10, 11 | **Task 5 half CLOSED (`_emit_repair_exhausted` & `_settled_failure_repair` extracted into `runs/tasks/repair.py`, `2026-11-27`); Tasks 8–11 OPEN:** update qualification PG module incl. `agent_runtime` (Task 8); project canonical plan steps, schema-2 plan/wait/verification emitters & all 7 wait kinds, fix `retryV6Refresh` & coded 17A-2 refusal (Task 9); map/migrate/retire every legacy caller & relocate `ModelResult` (Task 10); reconcile `test_planning_v2_jetstream.py` (Task 11) |

### 8.4 Original-master obligation crosswalk and close ledger

Every row below is required unless explicitly superseded as stated. "Reuse"
means keep the delivered implementation **and prove its current graph caller**;
historical local acceptance is not connected qualification. The owner updates
the row with exact committed-tree/node-ID evidence and reviewer disposition.
Rows assigned to Tasks 2–12 are OPEN at this rewrite, not newly measured passes.

| Original master obligation | Reuse / integration owner here | Required evidence / disposition |
| --- | --- | --- |
| Task 1 — session identity and retention ownership | Completed native Task 1; Task 8 | Stable root thread; terminal/running retention preserves referenced checkpoint/transcript/artifact bytes |
| Task 2 — task/run membership and monotonic attempts | Tasks 2/6 | Product-created canonical task; origin membership unchanged across successor; attempt four requires a distinct authorized cycle |
| Task 3 — stable entries, provenance and reducer | Task 3 | Identical replay no-op, conflicting replay refusal, origin-qualified reused provider call IDs, queued input excluded |
| Task 4 — actual guarded saver and both write paths | Completed durable G0; Task 7 | `test_v6_native_durable_g0_postgres.py`, actual process competition and during-transaction lease/cancel/archive/epoch refusal with zero stale writes |
| Task 5 — inbox/session serialization | Tasks 4/6/7 | Manual import once under owner; tool-disabled and tool-enabled modes serialize; FIFO clarification and independent-conversation progress |
| Task 6 — END/new input/interrupt/recovery semantics | Completed native Task 1; Tasks 3/6/7 | One thread; distinct invocation modes; transients clear, full history persists; no title/system contamination or private-binding leakage |
| Task 7 — paid stages/operations/final publication replay | Tasks 2/3/7/11 | Exact input receipts and committed effect reuse across both checkpoint/publication orders; uncertain dispatch never repeats automatically |
| Task 8 — exact earlier-file authority | Tasks 2/3 | Real workspace read/bind/stage; duplicate names distinct; missing/changed/foreign bytes block only current work; no producer permission inheritance |
| Task 9 — process certainty and bounded diagnostics | Tasks 5/12 | Reuse `test_python_execution_reports.py` and `test_sandbox_diagnostics.py`; chunk-split Unicode/ANSI/redaction and 256 KiB/16 KiB limits; connected known failure facts survive unavailable diagnostics |
| Task 10 — immutable source/version lineage | Tasks 5/6/7 | Retained parent/digests before dispatch, replay creates no duplicate version; monotonic source/attempt history across cycles and successors |
| Task 11 — failed publication/reload evidence | Tasks 5/9/12 | Same real report/source/exit through gateway, transcript, event, snapshot and browser; failure evidence is not an accepted deliverable |
| Task 12 — cumulative reservations and active time | Tasks 6/7 | Each dimension charged before dispatch; two-run cumulative boundary, reservation replay, crash settle-once and long waits uncharged |
| Task 13 — independent goal verification | Tasks 2/5 | All seven maintained criterion families retained; reviewed semantic predicates only; wrong mean, unsupported checks and failed/skipped dependencies cannot verify |
| Task 14 — same-step fresh bounded repair | Tasks 5/6/12 | Actual published KeyError → fresh evidence-bound diagnosis → corrected source → independent verification; no fourth attempt, no-progress stop, material revisions require approval |
| Task 15 — task-owned decisions and distinct grants | Task 6 | Linear base grants, separate repair/execution/combined/episode semantics, guidance zero work, duplicate/stale/expiry/actor/policy refusals, hard caps unchanged. **Task 6 evidence 2026-11-28 (credential-free, staged tree):** `tests/test_task_decisions_v6.py`, `tests/test_task_allowances_v6.py`, the connected grant matrix in `tests/test_v6_native_connected.py` and `tests/test_v6_native_waits.py` inside `CGALL(6)` (139 passed / 0 failed) and the credential-free lane (3187 passed / 0 failed) |
| Task 16 — successor/wait-to-END handoff | Tasks 6/7/11 | One successor after lost ACK/crash, same task/thread and exact remaining work; terminal origin unchanged; Stop/expiry permits new work without resuming old work. **Task 6 half 2026-11-28 (credential-free + PG):** `tests/test_v6_native_continuation.py`, `tests/test_task_continuation_handoff.py` and `tests/test_v6_native_waits.py` green inside `CGALL(6)` (139/0) and the credential-free lane (3187/0), with `PGALL(6)` (64/0) covering the PostgreSQL legs; crash-boundary ownership and real-checkpoint replay remain Task 7 |
| Task 17A — public contracts/events/reload | Task 9 | One canonical projection, observed exit parity, authenticated decision bindings, coded corrupt-native refusal and private fields excluded |
| Task 17B — usable inert chat presentation | Tasks 9/12 | Mounted actual tree then browser: attempt/source/report/partial/verified states, retry ID, retained debt recovery, hostile text inert |
| Task 18 — migration/retention/archive/coordinated restore | Tasks 7/8 | Applied migrations/old data unchanged; consistent native backup restores fully; inconsistent restore blocks real admission; gate-off remains readable/blocked |
| Task 18 — legacy bootstrap/import | Superseded by approved new-conversation scope | Intentionally NOT implemented/requalified here; no automatic old-session creation, conversion, execution or mutation |
| Task 19 — one integrated acceptance journey | Tasks 6/11/12 | J01 at CF then actual app/PG/broker/sandbox/browser; no seeded success, actual worker/relay/ACK, default episode continuation, owned teardown. **CF half 2026-11-28:** the J01 pair in `tests/test_v6_native_connected.py` (its follow-up turn restating the lane's own preference door) green inside `CGALL(6)` and the credential-free lane; the actual app/PG/broker/sandbox/browser journey and `J02` remain Tasks 11/12 |
| Task 20 — real provider and explicit user acceptance | Original Task 20 / P28 remains OPEN | `tests/live/test_planning_v2_journey.py`, fail-closed selection tests, separately authorized live diagnosis/correction and human acceptance; never inferred from static transport |

The original Task 20 handoff preserves its exact selector
`OPENSHIP_LIVE_PLANNING_V2=1`, required test file
`apps/api/tests/live/test_planning_v2_journey.py`, missing-prerequisite
fail-before-paid-work checks, actual provider/profile identity and usage,
real-sandbox repair/restart/follow-up/exhaustion evidence, runbook/validations/
roadmap updates and explicit human acceptance. Those obligations remain with
that task; this rewrite neither implements nor authorizes its live execution.

Inherited minors/deferrals, including Task 0's five minors, remain named in the
execution ledger. At each close classify a residual as (a) satisfied with
evidence, (b) required and OPEN with owner, (c) superseded by an explicit scope
decision, or (d) nonblocking hardening with rationale and owner. A required
missing proof cannot become category (d) merely to close a task. Whole-range
review checks every inherited residue; no unnamed "follow-up" closes the parent.

## 9. Coordinator close and execution handoff

- [ ] Re-read the spec and verify P01-P28 at their named levels; record any
  absent leg as OPEN/BLOCKED, not qualified.
- [ ] Reconcile every original-master row in §8.4 and the residue ledger with
  current committed-tree evidence. Required rows without proof block close;
  P28/original Task 20 stays explicitly separate and OPEN.
- [ ] Require J01's single complete combined journey AND J02's autonomous
  mid-execution discovery → re-plan → verify → synthesized-answer journey at
  CF (Tasks 5–6) and actual G4 (Task 12). Separate chart/repair/reload tests or
  a replay of fixture-created rows do not satisfy them.
- [ ] Obtain whole-range review after Tasks 0-12. Critical/Important findings
  block qualification; preserve all previous RED/failure evidence.
- [ ] Re-measure the final committed code head: API, WEB, PG7, new PG
  replay/lifetime, broker, actual sandbox/browser; record counts, versions,
  exact commands, selection state and owned cleanup, with zero live model calls.
- [ ] Confirm one Alembic head 048 unless an approved amendment changed it,
  applied revisions unchanged, old records/files unchanged, rollout gate off,
  no v5 fallback, `/turns` bypass, or runtime adapter and no unreviewed test
  retirement.
- [ ] Run `CGALL(12)` and `PGALL(12)` with complete collected-node manifests;
  confirm G1a/G1, the ability matrix at G2 (all 8 citable & verified without
  fake sidecar CSVs), all required PG cases at G3 and the real sandbox/browser
  gates at G4.
- [ ] Confirm the four promised Task 19 files exist and their selected lanes ran.
- [ ] Land one separate documentation close updating this plan, spec status,
  parent/master ledger, operations runbook and validations. Preserve the
  distinction between implementation, continuity qualification and live
  acceptance.
- [ ] If every mandatory gate passed, report **v6 continuity qualified for new
  conversations**. Otherwise report the exact incomplete properties and owners.
  Do not call the graph complete at a reduced scope.
- [ ] Stop for explicit authorization before live-provider qualification, dev
  migration/activation, cleanup, push or merge. Existing pre-push blockers
  remain required; this plan does not waive them.
- [ ] Keep Phase 7B paused and the original master plan unaccepted until
  original Task 20's live qualification and explicit human acceptance occur.

## 10. Revision-3 drafting checklist and self-review

- [x] Preserve completed Tasks 0/1 and historical failures; resume at Task 2.
- [x] Map every master obligation and inherited required residue to an owner,
  connected proof or explicit scope disposition (§8.4).
- [x] Move initial StageContext/catalog/receipt implementation and R10
  admission resolution to Task 2; Task 3 extends them without forward imports.
- [x] Specify material revision/invalidation/approval and independent output
  satisfaction, not merely canonical initial-plan serialization.
- [x] Make the complete distinct-grant/accounting matrix and Stop/expiry →
  new-task behavior explicit in Task 6.
- [x] Require J01 as one original-master conversation at Task 6 CF and Task 12
  actual sandbox/browser; prohibit separate-test substitution.
- [x] Make connected/PG regression selection cumulative at every Task 2–12
  boundary, retaining guarded-durable G0 and all later service modules.
- [x] Preserve one graph/plan/context/gateway/verification/reconciliation path,
  old-data exclusion, current authority and unchanged defaults.
- [x] Keep original Task 20/human acceptance/Phase 7B separate from non-live
  continuity qualification; record current R14 reviewer/service authorization.

These checks review the written plan, not implementation or passing tests.
Current LangGraph documentation was checked during this rewrite for
  [thread continuation and sync durability](https://docs.langchain.com/oss/python/langgraph/checkpointers)
  and [interrupt/resume](https://docs.langchain.com/oss/python/langgraph/interrupts).
The same thread resumes an interrupt and its node restarts; side effects belong
in earlier idempotent stages. Execution tests must still qualify these behaviors
against the locked versions above; current docs are not version-specific
PostgreSQL/fencing proof. No product or service run occurred during rewriting.

### Revision-4 mid-flight review checklist (2026-11-25, Task 4 onward)

- [x] Preserve completed Tasks 0, 1, 2, and 3 and their closed handoff records
  and §4.1–§4.3 shared interfaces **byte-for-byte immutable**.
- [x] Audit actual post-Task-3 codebase against both ultimate master-plan goals
  (persistent conversation continuity + anytime automatic reasoning/planning)
  and record defects D7–D12 in spec §12 and plan §8.3.
- [x] Assign every uncovered continuity, reasoning/re-planning, 7-criterion
  drafting, grant/allowance, real-checkpoint successor, checkpointer/receipt,
  lifecycle/secrecy, 7-kind wait UI, `/turns` bypass, old-delivery quarantine,
  and `task_graph`-caller gap to an exact owner in Tasks 4–12.
- [x] Extend `cgall(N)` through Tasks 9–11 and add `J02` (autonomous
  discovery → re-plan → verify → synthesize) alongside `J01` at CF and G4.
- [x] Keep this revision strictly bounded to plan and spec documentation; no
  product code, migrations, services, or implementation agents were executed.

**Next gate:** user review of Revision 4 (plan + spec §12). Implementation
resumes at **Task 4** (in progress) only when the user decides to continue. Do
not restart Tasks 0–3, start live qualification, or activate the runtime as a
side effect of plan review.
