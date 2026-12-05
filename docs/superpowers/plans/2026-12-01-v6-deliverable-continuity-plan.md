---
type: plan
summary: Active 5-task implementation plan to deliver v6 conversation continuity — 1 conversation bound to 1 extending run_id, full run-scoped message/step/artifact context, anytime reasoning/planning, and all 4 sandbox profiles with bidirectional I/O.
date: 2026-12-01
status: active — ready for implementation
---

# V6 Deliverable Continuity — Implementation Plan

> **For agentic workers:** Implement tasks sequentially in vertical slices. Every task must leave the selected API tests, lint, and (at checkpoints) PostgreSQL and web gates green. Follow Ponytail discipline: smallest complete change that solves the task.

**Goal:** Deliver a working, end-to-end v6 agentic runtime on new conversations: 1 conversation bound to 1 extending `run_id`, anytime reasoning and planning, full run-scoped context across messages/steps/artifacts, and all 4 sandbox profiles with bidirectional I/O.

**Architecture:** Reuse the single LangGraph topology (`runs/conversation_graph.py`), `ConversationSession` + `GuardedPostgresSaver`, canonical `TaskPlanV2`, `ToolGateway`, `LocalArtifactStore`, and `OpenSandboxClient`. Replace multi-run successor churn with same-`run_id` `RunJob.dispatch_generation` re-queuing, remove scripted-fixture traps blocking real LLMs, and wire all 4 sandbox profiles and conversation-ready artifacts directly into the run.

**Tech Stack:** Python, FastAPI, SQLAlchemy/Alembic (`planning049`), LangGraph `1.2.12`, PostgreSQL, OpenSandbox, Vue 3 / Pinia, Vitest.

**Spec:** [V6 Deliverable Continuity — Narrowed Scope Specification](../specs/2026-12-01-v6-deliverable-continuity-scope-design.md)
**Deferred Backlog:** [V6 Post-MVP Hardening & Advanced Agentics Backlog](2026-12-01-v6-post-mvp-hardening-backlog.md)

---

## 1. Reuse Map (Respecting Tasks 0–6 Progress)

| Component | Disposition | Notes |
| --- | --- | --- |
| `runs/conversation_graph.py` | **Keep & simplify** | Keep single fixed topology; drop `'Basis:'` suffix policing in `answer()`. |
| `runs/sessions/{models,ownership,checkpointer,eligibility}.py` | **Keep** | Reuse `ConversationSession`, `SessionOwner`, `GuardedPostgresSaver`, `v6-native-1`. |
| `runs/sessions/{admission,context,evidence,history,runtime}.py` | **Narrow & wire** | Reuse `SessionEntry` and `StageContext`; switch admission to 1 `run_id` per conversation and live conversation artifact catalog. |
| `runs/inbox/{admission,assignment,promotion}.py`, `messaging/outbox.py` | **Keep & extend** | Reuse FIFO inbox and `uq_outbox_run_generation`; re-queue the single `run_id` via `dispatch_generation += 1`. |
| `runs/tasks/{v6_contracts,v6_state,v6_verification,v6_projections,repair}.py` | **Keep & relax** | Keep canonical `TaskPlanV2` and `StepOutputRef`; allow default exit-0 + `validate_outputs` verification and flexible LLM drafts. |
| `execution/{gateway,publication,python_publication,admission}.py` | **Keep & simplify** | Keep `ToolGateway` as sole dispatch path; simplify step input binding to conversation-scoped trust and fix 4-profile admission. |
| `sandboxes/{client,profiles,profile_schema,python_tool,tool,outputs,reports}.py` | **Keep & fix** | Fix zero-input `prepare_execution`, support `"text/csv"`, and honor all 4 profiles (`logs-data`, `iac-validation`, `standard`, `devops-shell`). |
| `runs/{task_graph,graph,agent_graph}.py`, `v1–v5` | **Leave untouched** | Do not delete or rewrite legacy paths during MVP delivery (postponed to post-MVP). |

---

## 2. Test & Git Execution Policy

- **Staged-index API runner (from `apps/api`):**
  `cd apps/api && uv run python scripts/run_selected_tests.py` (stage changes first; use `--full-lane` at Checkpoint C only).
- **Named modules (credential-free, from `apps/api`):**
  `uv run python scripts/run_selected_tests.py tests/test_x.py tests/test_y.py` — the mapper is skipped, the credential-free marker is applied by the launcher (no `PYTEST_ADDOPTS`), and shards cap at the modules named.
- **Named modules, PostgreSQL gate (from `apps/api`):**
  `OPENSHIP_TEST_PLANNING_V2_POSTGRES=1 TEST_POSTGRES_URL='postgresql+psycopg://openship:openship@localhost:5432/openship_test' uv run python scripts/run_selected_tests.py --pg-lane tests/integration/test_x_postgres.py` — the launcher refuses, running nothing, when either door is missing. `TEST_POSTGRES_URL` must use an accepted driver (`postgresql+psycopg`); the `.env` copy of it uses `postgresql+psycopg2`, which the fixture refuses.
- **Both lanes in one gate (from `apps/api`):**
  `uv run python scripts/run_selected_tests.py --full-lane --pg-lane` — the credential-free lane runs to its total first, then the PostgreSQL lane; they never overlap.
- **Lint (from `apps/api`):** `uv run ruff check src tests`
- **Frontend (from `apps/web`):** `pnpm typecheck && pnpm test:run && pnpm build`
- **Commits:** Use file-based commit messages in `/tmp/` scanned with `rayloc scan <file>` immediately before `git commit --file <file>`.

---

## 3. Ordered Vertical Tasks

### Task 1: Bind 1 Conversation to 1 Extending `run_id` Across Turns & Waits (Scope 1a)

**Description:** Replace multi-run and successor-run creation for native v6 conversations with a single extending `run_id` per conversation, re-queued via `RunJob.dispatch_generation += 1` across user turns and wait resumptions, with per-turn `RunBudget` scoping by `claim.fence`.

**Files likely touched:**
- Create `apps/api/alembic/versions/049_single_run_per_conversation.py` (`down_revision="planning048"`)
- Modify `apps/api/src/openship/chat/models.py`, `apps/api/src/openship/runs/models.py`
- Modify `apps/api/src/openship/runs/sessions/admission.py`, `apps/api/src/openship/runs/inbox/{admission,promotion}.py`
- Modify `apps/api/src/openship/runs/budget.py`, `apps/api/src/openship/runs/{queue,worker,transcript}.py`
- Modify `apps/api/src/openship/runs/tasks/v6_decisions.py`, `apps/api/src/openship/runs/nodes/{waits,publication}.py`
- Create `apps/api/tests/test_v6_single_run_continuity.py`, `apps/api/tests/integration/test_v6_single_run_postgres.py`

**Implementation details:**
1. Migration `049_single_run_per_conversation.py`: drop `ix_messages_run_id_role` on `messages` and `uq_events_repair_exhausted_run` on `events`; add partial unique index `uq_runs_native_chat_conversation` on `runs(conversation_id)` where `kind = 'chat' AND graph_version = 6`.
2. In `runs/sessions/admission.py::admit_session_input` and `runs/inbox/promotion.py::promote_next_message`: Turn 1 creates the conversation's `Run` + `RunJob(dispatch_generation=1)`; Turn 2+ reuses that exact `Run` (`status="queued"`, `ended_at=None`, `error_code=None`, updated `input_frontier` and `selected_artifacts`, `job.dispatch_generation += 1`, `enqueue_run(...)`).
3. In `runs/tasks/v6_decisions.py`, `runs/nodes/waits.py`, and `runs/worker.py`: resolve `waiting_plan` / `waiting_input` (`clarification`, `plan_confirmation`, `continue`/`stop`) on the **same `run_id`** (`job.dispatch_generation += 1`, `Command(resume=str(request_id))`) instead of calling `admit_task_successor`.
4. Key deterministic assistant `Message.id` by `uuid5(session_id, f"run:{run.id}:frontier:{input_frontier}:final-response")` in `runs/nodes/publication.py` and `runs/worker.py` so Turn 2+ replies append cleanly.
5. In `runs/inbox/admission.py` and `runs/budget.py`: use task-capable `RunLimits` whenever `planning_v2_enabled` is True, and scope per-turn `RunBudget` attempt/turn counts to the current `claim.fence` (keeping `ProviderAttempt.ordinal` monotonic on `run_id`).

**Acceptance criteria:**
- [x] Turn 1, Turn 2, Turn 3 (chat -> task -> follow-up chat/task), and a Copilot `plan_confirmation` or `clarification` wait all execute under the exact same `run_id` and `session_id`.
- [x] `ProviderAttempt.ordinal` remains monotonic without hitting a 4th-call ceiling across turns.
- [x] Multiple assistant messages and `task.repair_exhausted` events append cleanly on the same `run_id`.

**Verification:**
- [x] `uv run pytest -q tests/test_v6_single_run_continuity.py`
- [x] `OPENSHIP_TEST_PLANNING_V2_POSTGRES=1 uv run pytest -q -m postgres tests/integration/test_v6_single_run_postgres.py`

---

### Task 2: Unified Run Context — Step I/O, Messages & Artifact Store (Scope 1c)

**Description:** Ensure every stage (`interpret`, `answer`, `draft_plan`, `task_step`, `assess_next`, `diagnose_failure`, `synthesize_answer`) sees the full conversation history, paired tool transcripts, and all conversation-ready artifacts and operation outputs, with conversation-scoped artifact trust.

**Files likely touched:**
- Modify `apps/api/src/openship/runs/nodes/reasoning.py`
- Modify `apps/api/src/openship/runs/sessions/{evidence,context}.py`
- Modify `apps/api/src/openship/execution/admission.py`, `apps/api/src/openship/runs/nodes/execution.py`, `apps/api/src/openship/runs/tasks/inputs.py`
- Create `apps/api/tests/test_v6_run_context_continuity.py`

**Implementation details:**
1. In `runs/nodes/reasoning.py`: prepend `stage_context.request.messages` in `_run_assess_next_stage` and `synthesize_answer` so post-step reasoning and final synthesis see the full conversation and tool call/result pairs; inspect all committed operations/artifacts in the run/conversation.
2. In `runs/sessions/evidence.py`: dynamically load all `ready` `Artifact` rows and committed `ToolOperation` rows in `conversation_id` (uploads, downloads, sandbox outputs, workspace reads) rather than relying on stale Turn 1 `ExecutionConfigV6` snapshots; raise `read_projected_bytes` preview cap to 4 KiB per ref / 24 refs bounded by `model_max_context_bytes`.
3. In `execution/admission.py`, `runs/nodes/execution.py`, and `runs/tasks/inputs.py`: adopt conversation-scoped artifact trust — any `ready` immutable `Artifact` in `(run.project_id, run.conversation_id)` with verified `sha256` auto-binds on the caller's session without `_independent_session` connection-pool ceremony.

**Acceptance criteria:**
- [x] Step 2 consumes Step 1's output artifact or observation payload without manual re-attachment.
- [x] Turn 2 answers a follow-up question referencing Turn 1's tool output and artifact contents.
- [x] Turn 3 transforms Turn 1's uploaded or generated artifact without re-uploading.

**Verification:**
- [x] `uv run pytest -q tests/test_v6_run_context_continuity.py`
- [ ] `uv run python scripts/run_selected_tests.py`

---

### Checkpoint A: After Tasks 1–2
- [ ] Selected API tests pass (`run_selected_tests.py`)
- [x] `integration/test_v6_single_run_postgres.py` passes on PostgreSQL
- [x] `alembic heads` shows `planning049 (head)`

---

### Task 3: Anytime Reasoning & Planning + Natural LLM Envelopes (Scope 1b)

**Description:** Remove scripted-fixture prompt/validator traps and enable `interpret`, `draft_plan`, and `assess_next` to invoke reasoning and planning/re-planning at any turn or after any step.

**Files likely touched:**
- Modify `apps/api/src/openship/runs/conversation_graph.py`
- Modify `apps/api/src/openship/runs/tasks/{inference,v6_verification}.py`
- Modify `apps/api/src/openship/runs/nodes/{interpretation,planning,reasoning}.py`
- Create `apps/api/tests/test_v6_anytime_reasoning_planning.py`

**Implementation details:**
1. In `runs/conversation_graph.py::answer`: remove `'Basis: conversational | artifact'` enforcement and strict citation-token policing so natural LLM prose succeeds.
2. In `runs/tasks/inference.py`: strip markdown ```` ```json ```` fences in `_envelope()`, remove the 25% word-overlap `_goal_is_grounded` filter, and remove the mandatory `"under key X"` regex in `_request_binding`.
3. In `runs/tasks/v6_verification.py`: when a step's `completion_criteria` is empty, verify the step as `passed` whenever its `ToolOperation` succeeded and `validate_outputs` passed (keep explicit `reviewed_checks` functional when present).
4. In `runs/nodes/{interpretation,planning,reasoning}.py`: allow `draft_plan` on any turn to create revision 1 or advance `TaskRecord` to `current_revision + 1` (preserving verified earlier step outputs); run `assess_next` post-verify across steps so the model can choose `continue`, `repair` (up to 3 attempts), `revise` (`draft_plan` at `revision + 1`), `needs_input`, or `synthesize_answer`.

**Acceptance criteria:**
- [x] Conversation transitions freely: discuss (`Turn 1`) -> plan & execute (`Turn 2`) -> answer follow-up (`Turn 3`) -> mid-run exploratory observation triggers automatic `revise` to revision 2 (`Turn 4`) -> new task plan (`Turn 5`), all on 1 `run_id`.
- [x] Natural LLM responses (markdown-fenced JSON envelopes, normal prose without `'Basis:'` suffixes, plans without `"under key X"`) are accepted cleanly.

**Verification:**
- [x] `uv run pytest -q tests/test_v6_anytime_reasoning_planning.py`

---

### Task 4: Honor All 4 Sandbox Profiles & Bidirectional I/O (Scope 1d)

**Description:** Surface all 4 sandbox profiles (`logs-data`, `iac-validation`, `standard`, `devops-shell`) to planning and execution, eliminate the `profile_id` 422 Catch-22 and zero-input crash, and support full bidirectional sandbox file/parameter I/O including CSV outputs.

**Files likely touched:**
- Modify `apps/api/src/openship/runs/nodes/{planning,execution}.py`
- Modify `apps/api/src/openship/execution/admission.py`
- Modify `apps/api/src/openship/sandboxes/{tool,python_tool,outputs}.py`
- Create `apps/api/tests/test_v6_sandbox_profiles_io.py`

**Implementation details:**
1. In `runs/nodes/planning.py::_draft_prompt` and `runs/nodes/execution.py::_step_instruction`: render eligible profiles from `MANAGED_PROFILE_IDS` (`logs-data`, `iac-validation`, `standard`, `devops-shell`) with `ProfileMetadata` (`label`, `use_for`, `limitations`).
2. In `execution/admission.py::_require_task_profile_selection`: if `step.profile_id` is set, stamp it when omitted by the tool call and reject mismatches; if `step.profile_id` is `None`, accept any eligible mounted `profile_id` selected by the tool call (and default to `"standard"` / `settings.sandbox_profile_id` when no profile catalog is mounted).
3. In `sandboxes/tool.py::prepare_execution`: replace `if len(pins) != len(request.inputs) or not pins:` with `if len(pins) != len(request.inputs):` so zero-input `python_execute` calls succeed.
4. In `sandboxes/python_tool.py` and `sandboxes/outputs.py`: add `"text/csv"` alongside `"text/plain"`, `"application/json"`, `"image/png"`, `"image/jpeg"` in `output_media` and `validate_outputs`.

**Acceptance criteria:**
- [x] All 4 profiles (`logs-data`, `iac-validation`, `standard`, `devops-shell`) resolve to their exact `RuntimeRequirements` during `python_execute` dispatch.
- [x] Zero-input and multi-input (`OPENSHIP_INPUT_DIR/<alias>` + `OPENSHIP_PARAMETERS`) Python runs execute cleanly.
- [x] `OPENSHIP_OUTPUT_DIR/<alias>` outputs (`text/plain`, `text/csv`, `application/json`, `image/png`, `image/jpeg`) and `stdout`/`stderr` publish back into the run's context.

**Verification:**
- [x] `uv run pytest -q tests/test_v6_sandbox_profiles_io.py`

---

### Checkpoint B: After Tasks 3–4
- [x] `uv run ruff check src tests` passes (2026-12-02: `All checks passed!`)
- [ ] `uv run python scripts/run_selected_tests.py` passes with staged changes — blocked by the worktree's dead `.git` link (`git rev-parse` exits 128); the credential-free equivalent was measured in the cured scratch copy instead

---

### Task 5: Minimal Web Alignment & Deliverable End-to-End Multi-Turn Gate

**Description:** Align `TaskSummaryV2` and the Vue/Pinia chat store with 1-extending-`run_id` conversations and prove the entire narrowed scope (1a + 1b + 1c + 1d) in one connected multi-turn journey.

**Files likely touched:**
- Modify `apps/api/src/openship/runs/tasks/v6_projections.py`
- Modify `apps/web/src/{types/index.ts,stores/chat.ts,stores/taskProgress.ts}`
- Modify `apps/web/src/components/chat/{TaskDecision,TaskTimelineEntry}.vue`
- Create `apps/api/tests/test_v6_deliverable_journey.py`, `apps/api/tests/integration/test_v6_deliverable_journey_postgres.py`

**Implementation details:**
1. In `runs/tasks/v6_projections.py`: ensure `TaskSummaryV2` projects canonical `TaskPlanV2` `goal`, `summary`, `steps`, and per-step status.
2. In `apps/web/src/`: update `chat.ts` and `taskProgress.ts` so a single `RunCard` updates across Turn 1..N on the same `run_id` and `TaskDecision.vue` / `TaskTimelineEntry.vue` handle `plan_confirmation` (`confirm`/`reject`), `clarification` (FIFO reply), and `continue`/`stop`.
3. Create `test_v6_deliverable_journey.py` (and PG companion `test_v6_deliverable_journey_postgres.py`): one connected multi-turn journey on 1 `run_id` proving:
   - Turn 1: conversational discussion;
   - Turn 2: Copilot plan approval -> Python sandbox execution with a selected profile + KeyError self-repair -> CSV/JSON output;
   - Turn 3: follow-up Q&A reading Turn 2's committed output;
   - Turn 4: dynamic re-plan / follow-up transforming Turn 2's retained artifact into a PNG chart using another sandbox profile.

**Acceptance criteria:**
- [x] `test_v6_deliverable_journey.py` and `test_v6_deliverable_journey_postgres.py` pass end-to-end on 1 `run_id`. (2026-12-02: SQLite lane `1 passed in 8.06s`; PG lane `1 passed, 2 warnings in 83.01s`)
- [x] Web typecheck, unit tests, and production build succeed. (2026-12-02: `pnpm typecheck` clean, `pnpm test:run` 46 files / 508 tests, `pnpm build` 893 modules)

**Verification:**
- [x] `uv run pytest -q tests/test_v6_deliverable_journey.py`
- [x] `OPENSHIP_TEST_PLANNING_V2_POSTGRES=1 uv run pytest -q -m postgres tests/integration/test_v6_deliverable_journey_postgres.py`
- [x] `cd apps/web && pnpm typecheck && pnpm test:run && pnpm build`

---

### Checkpoint C: Deliverable Release Gate

- [x] Sharded lane tooling in `apps/api/scripts/run_selected_tests.py` (2026-12-03): named pytest targets run exactly those modules with the mapper skipped, `--pg-lane <module>` runs one Postgres module under the credential doors, `--marker EXPR` is the pytest `-m` passthrough, and `--full-lane --pg-lane` runs both lanes in one command with the credential-free lane finishing first. Measured in this worktree: a named credential-free module `8 passed in 4.87s`; a named two-module Postgres pair `lane total: 22 passed, in 54.4s across 2 shards` (54.4s against the whole-lane 4077.5s at 2 shards). Nine new tests in `tests/test_run_selected_tests.py` pin the surface (module `50 passed, 1 warning in 117.75s`).
- [ ] **PostgreSQL gate: NOT green — the 5 reds a whole-lane sweep lands are shard-contention waits, with no product-cause red left (2026-12-03).** Whole-lane sweep before the fixture rebuild below: `lane total: 12 failed, 12 error, 231 passed, in 4077.5s across 2 shards`; after it: `lane total: 3 failed, 2 error, 250 passed, in 4854.0s across 2 shards` (scratch `/tmp/pg-lane-after-fixture-fix.log`) — 19 nodes moved red→green, and no green moved red. Of those 5, four are `QueryCanceled` in `test_task_decisions_postgres.py` (the module measures `4 passed, 2 warnings in 86.80s` at `--shards 1`) and one is `test_session_checkpoints_postgres.py::test_other_session_progresses_during_external_io`, whose `worker.join(10)` bound is exceeded while two shards share one service (module `14 passed, 1 warning in 77.13s` at `--shards 1`); the fifth, `DeadlockDetected`, was a real fixture race and is fixed by the lock-order bullet below. A whole-lane sweep has not been re-run since that fix, so the recorded sweep total still counts it. Split by cause in a one-process isolation run (scratch `pg-isolated-seven-modules.log`):
  - **Resolved (2026-12-03): the 7 `NoResultFound` nodes were a shared-lane-DB artifact, not a contract problem.** `test_provider_pinning_migration.py` (5 setup ERRORs) and `test_phase5_resources_postgres.py` (2 FAILED) both walk the chain back past `planning044`, whose `downgrade()` reads its own marker row (`task_allowance_migration_044 WHERE id = 1`, `044:134`); the lane's shared schema carried that table with **0 rows** because the fixture approximated "a fresh Phase 2 database" by `TRUNCATE`-ing every table of the shared schema and `upgrade head` on a schema already stamped `planning049` restamps nothing, so a row an earlier run wiped was never restored — the walk then crashes before reaching the refusal the tests pin (`purged credential bytes cannot be restored`). Both fixtures now take a schema of their own inside the scratch service (`-csearch_path=<uuid>`, the device `test_connector_migration_postgres.py` already uses), so the chain builds the schema and every revision's bookkeeping row is present; nothing clears rows any more. Re-measured `7 passed, 7 deselected, 1 warning in 255.66s` at `--pg-lane --shards 1`.
  - **Resolved (2026-12-03): the `DeadlockDetected` in `test_task_decisions_postgres.py::test_cancel_serializes_before_concurrent_confirmation` was the fixture inventing a lock order, not a product cycle.** The fixture's cancel leg paused on `Conversation … FOR UPDATE` before calling `request_cancel`, which then takes `Project … FOR UPDATE`; the confirmation leg's `get_owned_conversation_scope` takes `Project` before `Conversation` (its docstring says so), so the two transactions requested the same two rows in opposite orders and Postgres raised the cycle on the confirmation leg (`CONTEXT: while locking tuple (0,3) in relation "conversations"`). The fixture now pauses in the order the doors take their locks (`Project` then `Conversation`), so the interleave still proves the confirmation blocks behind the cancellation (`pg_blocking_pids`) while no cycle can form. No product code changed -- both doors already agree on the order. Re-measured `1 passed, 1 warning in 30.47s` at `--shards 1`.
  - **Resolved (2026-12-03), and the "pinned leg" framing corrected:** `045_task_input_authority.py` and `048_v6_native_runtime_generation.py` are not at base `d4ab5dc` — both landed on this branch at `aaebdf6 feat: run new conversations on one v6 graph`, so the disagreement was a branch-internal contract conflict, not legacy debt. The fixtures build the schema to the `planning049` head, so a `downgrade planning044` walk replays `049→048` and `048` refuses on any DB holding `state_version = 2` sessions (`planning048_cannot_downgrade_native_sessions`) — a native-session schema can never walk back past 048, so that round-trip ceremony is unreachable. `test_task_input_authority_postgres.py` now pins the reachable Postgres guarantee the credential-free lane left uncovered: a populated binding keeps its plan/session pins at head and the Postgres trigger refuses a pin rewrite (`task input authority pins are immutable`, row unmoved). `test_v6_native_continuation_postgres.py::test_native_frozen_clock_expiry_and_stop_settle_the_wait_to_end` was a real design bug: the stop door settles the parked origin to `cancelled` before the delivery hook reconciles, so `reconcile_wait_to_end`'s parked guard now admits a door-settled origin (`cancelled`/`timed_out`) beside a parked `waiting_*` one, while `completed`/`failed`/`stale` still refuse with no write.
  - Red only under shard contention, green in one process (timeouts and lock waits, not assertions) — confirmed by a one-process re-measure on 2026-12-03: `test_tool_recovery_postgres.py` (3 sweep errors), `test_task_allowances_postgres.py` `19 passed in 52.88s` at `--shards 1`, `test_session_checkpoints_postgres.py` `14 passed in 77.13s` at `--shards 1` (the sweep's `test_other_session_progresses_during_external_io` red is `worker.join(10)` exceeded while two shards shared one service), and the 3 `QueryCanceled` nodes in `test_task_decisions_postgres.py`. Running a single node alone is NOT a sound isolation: that node then fails with `psycopg.errors.UndefinedTable: relation "checkpoint_blobs" does not exist`, because a sibling node in the same module creates the langgraph checkpoint tables in its schema — a pre-existing test-order dependency, worth pinning if the module is ever split.
  - Fixed by this branch and re-measured green: `test_planning_v2_migration_postgres.py` 20 passed in 106.17s (the `alembic history` line-count proof broke because `049`'s docstring first paragraph spanned two lines — `docstring_headline` joins a paragraph, so the headline is now one line); `test_python_failed_publication_postgres.py` 3 sweep reds were a real cause (`ExecutionConfigV6.runtime_generation` is required with no default, now named in the fixture) and the pair `test_python_failed_publication_postgres.py` + `test_task_allowances_postgres.py` measures `lane total: 22 passed, in 54.4s across 2 shards`. The two contract-conflict modules re-measured green after the fixes: `test_v6_native_continuation_postgres.py` + `test_task_input_authority_postgres.py` = `37 passed, 7 deselected, 2 warnings in 930.80s` at `--shards 1`, and the credential-free modules that read the reconciler (`test_planning_v2_public_api.py`, `test_task_continuation_handoff.py`, `test_v6_native_continuation.py`) = `81 passed, 2 warnings in 42.81s`.
- [x] `cd apps/api && uv run python scripts/run_selected_tests.py --full-lane` passes (0 failures) — measured 2026-12-03 **in this worktree**: `lane total: 29 skipped, 3215 passed, in 521.4s across 8 shards`, 0 failures (scratch copy `/tmp/v6full` on 2026-12-02 measured the same shape: `29 skipped, 3212 passed in 556.3s`). The worktree's `.git` file points at `…/nhtua/openship/.git/worktrees/review_native_continuity_plan`, which exists, but the sandbox cannot read that root tree, so every `git` call here needs `BypassSandbox: true` — inside the sandbox `git` exits 128 ("gitfile does not point to a valid repository"), which is why the selector refused to run in place before.
- [x] `cd apps/api && OPENSHIP_TEST_PLANNING_V2_POSTGRES=1 uv run pytest -q -m postgres tests/integration/test_v6_single_run_postgres.py tests/integration/test_v6_deliverable_journey_postgres.py tests/integration/test_session_checkpoints_postgres.py tests/integration/test_session_ownership_postgres.py` passes (2026-12-02: `23 passed, 2 warnings in 139.86s`; needed `INSTALLED_HEAD_REVISION` bumped to `planning049` in `test_session_checkpoints_postgres.py` to match the Alembic head)
- [x] `cd apps/api && uv run ruff check src tests` passes (2026-12-03: `All checks passed!` — the three scratch debug harnesses were deleted)
- [x] `cd apps/web && pnpm typecheck && pnpm test:run && pnpm build` passes (2026-12-03: typecheck rc=0; `pnpm test:run` 46 files / 508 tests passed; `pnpm build` 893 modules, rc=0. Run with network allowed — sandboxed, pnpm's pre-script supply-chain policy check fails on blocked DNS and reports 172 env-only failures.)

---

## 4. Risks and Mitigations

| Risk | Impact | Mitigation |
| --- | --- | --- |
| Re-queuing a terminal `Run` breaks legacy `Run` status assumptions | Medium | Scope re-queuing strictly to `graph_version == 6 and kind == "chat"` inside `admit_session_input` and `v6_decisions.py`; keep `v1–v5` immutable. |
| Removing mandatory `reviewed_checks` allows a syntactically valid but semantically wrong step output to pass | Low (MVP) | `validate_outputs` still enforces valid JSON/PNG/JPEG/CSV/UTF-8 and exit code `0`, and `assess_next` inspects committed outputs; strict domain checks return in post-MVP Phase H2. |
| Large conversation artifacts bloat model context | Medium | Cap `read_projected_bytes` previews at 4 KiB per ref / 24 refs and enforce `require_request_within_limits` against `model_max_context_bytes`. |
