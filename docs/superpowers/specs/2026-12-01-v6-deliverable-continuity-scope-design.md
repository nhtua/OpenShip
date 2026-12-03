---
type: spec
summary: Narrow v6 conversation continuity to a deliverable MVP — 1 conversation bound to 1 extending run_id, anytime reasoning and planning, full run-scoped message/step/artifact context, and all 4 sandbox profiles with bidirectional I/O — deferring perfectionist hardening and multi-run accounting to post-MVP.
date: 2026-12-01
status: approved
---

# V6 Deliverable Continuity — Narrowed Scope Specification

## 1. Context & Codebase Audit Findings

This specification narrows the delivery scope of the [2026-11-13 design](2026-11-13-planning-v2-conversation-continuity-and-python-repair-design.md) and the [2026-11-23 completion spec](2026-11-23-v6-native-continuity-completion-design.md) so the v6 agentic runtime can ship as a working end-to-end system.

### 1.1 Delivered Foundation to Reuse

The branch already contains strong, reusable infrastructure:

- **Single LangGraph Topology (`apps/api/src/openship/runs/conversation_graph.py`):** `entry_reconcile -> interpret -> answer | draft_plan -> publish_plan -> prepare_wait/wait/resume_decision | task_step -> dispatch -> verify -> assess_next -> diagnose_failure/prepare_repair/repair_stop | synthesize_answer -> publish -> END`.
- **Durable Session & Guarded Checkpointer (`runs/sessions/{models,ownership,checkpointer}.py`):** `ConversationSession` bound to a stable `thread_id`, `SessionOwner` lease fencing, and `GuardedPostgresSaver`.
- **Ordered History & Transcripts (`runs/sessions/state.py`, `SessionEntry`, `RunTranscriptRecord`):** Origin-qualified tool-call/result pairing and immutable entry sequence ordering.
- **Canonical Plan & Verification (`runs/tasks/v6_contracts.py`, `v6_verification.py`):** `TaskPlanV2`, `TaskStepV2`, `StepOutputRef`, and `verify_step_v6`.
- **Tool Gateway & Artifact Store (`execution/gateway.py`, `artifacts/`):** Single dispatch/publication path with SHA-256 verified artifact storage.
- **OpenSandbox & 4 Managed Profiles (`sandboxes/{client,profiles,profile_schema,python_tool,reports,diagnostics}.py`):** `logs-data`, `iac-validation`, `standard`, `devops-shell`, typed `PythonExecutionReportV1`, bounded diagnostics, and source lineage.

### 1.2 Why 600+ Commits Still Cannot Run End-to-End (7 Blockers)

Auditing the current source revealed seven concrete integration blockers caused by over-scoping and optimizing for static fixture scripts instead of a live multi-turn agent:

1. **Multi-Run / Successor Churn vs. Single Run per Conversation:** `runs/sessions/admission.py::admit_session_input` and `runs/tasks/continuation.py::admit_task_successor` mint a new `Run` row for every user message and every wait resume, while `execution/admission.py` (`ToolOperation.run_id == run.id`), `runs/nodes/reasoning.py` (`ToolOperation.run_id == runtime.run_id`), `sandboxes/sessions.py` (`root_run_id == claim.run_id`), and `apps/web/src/stores/chat.ts` expect a single `run_id`. Meanwhile `RunJob.dispatch_generation` and `Outbox` (`uq_outbox_run_generation`) already support re-dispatching one `run_id`.
2. **Default 4th-Model-Call Ceiling:** `runs/inbox/admission.py` falls back to `_resolve_selection` (`max_attempts=3`) unless `agentic_tasks_enabled` is also enabled, and `RunBudget` counts lifetime `ProviderAttempt`s across turns — killing a normal 1-step turn (`interpret` -> `draft_plan` -> `task_step` -> `assess_next`/`synthesize_answer`) at call #4.
3. **4-Profile Sandbox Catch-22:** `runs/nodes/planning.py::_draft_prompt` omits `profile_id` and the 4 profiles, so planners leave `step.profile_id = None`. `capabilities/definitions.py::_task_python_definition` marks `profile_id` as required in the tool JSON schema, and when the model supplies it, `execution/admission.py::_require_task_profile_selection` refuses with HTTP 422 (`"An unapproved sandbox profile cannot be selected"`).
4. **Zero-Input Sandbox Crash:** `sandboxes/tool.py::prepare_execution` checks `if len(pins) != len(request.inputs) or not pins:`, failing every `python_execute` call that takes zero input files with `task_input_authority_unavailable`.
5. **Context Amnesia in Post-Step Reasoning & Synthesis:** `_run_assess_next_stage` and `synthesize_answer` in `runs/nodes/reasoning.py` send only two synthetic messages and omit `stage_context.request.messages` (conversation history and tool transcripts). `runs/sessions/evidence.py` also clips previews to 512 bytes / 8 refs.
6. **Scripted-Fixture Prompt & Validator Traps:** `conversation_graph.py::answer` rejects any prose lacking a literal `'Basis: conversational'` or `'Basis: artifact'` suffix; `runs/tasks/inference.py::validate_plan_draft` rejects plans via a 25% word-overlap heuristic (`_goal_is_grounded`) and requires literal `"under key X"` phrasing in `_request_binding`; `assess_next` skips LLM reasoning after verified artifact-producing steps unless `step.intent` is set.
7. **Over-Engineered Input Ceremony:** `runs/tasks/inputs.py::_independent_session` opens separate DBAPI connections and inspects SQLite `PRAGMA`s, while rigid `TaskInputBinding` origin rules block `ready` artifacts already belonging to the same conversation.

---

## 2. Core Deliverable Scope (Invariants 1a–1d)

### 2.1 (1a) 1 Conversation = 1 Extending `run_id`

- **Turn 1:** Creates 1 `ConversationSession`, 1 `Run` (`kind="chat"`, `graph_version=6`), and 1 `RunJob` (`dispatch_generation=1`).
- **Turn 2+ & Wait Resumptions (`clarification`, `plan_confirmation`, `continue`):** Reuse that exact `run_id` — transitioning `Run.status` back to `"queued"`, clearing `ended_at` and `error_code`, incrementing `RunJob.dispatch_generation += 1`, and enqueueing via `enqueue_run(...)` without creating successor `Run` rows.
- **Single Evolving `TaskRecord`:** At most 1 `TaskRecord` binds to `run_id` (`task_for_run(db, run_id)` stays 1-to-1). Later planning or mid-run re-planning advances `TaskRecord.current_revision` (`1 -> 2 -> 3...`) while preserving previously verified step outputs.
- **Append-Safe Messages:** Deterministic assistant `Message.id` is derived from `(session_id, run.id, input_frontier)` so Turn 2+ replies append cleanly without colliding on `messages` or `events`.

### 2.2 (1b) Anytime Reasoning & Planning

- **At Any Turn (`Turn 1..N`):** `interpret` can route to `answer`, `clarification`, or `draft_plan` (creating revision 1 or advancing `current_revision + 1` on the run's task).
- **Post-Step Reasoning (`verify -> assess_next`):** `assess_next` evaluates the step outcome against full run context to choose `continue`, `repair` (up to 3 attempts per step), `revise` (`draft_plan` at `revision + 1`), `needs_input`, or `synthesize_answer`.
- **Natural LLM Envelopes:** `_envelope` strips markdown JSON fences if present; `answer()` does not require a `'Basis:'` suffix; `validate_plan_draft` removes the 25% word-overlap `_goal_is_grounded` check and `"under key X"` regex; steps without explicit `reviewed_checks` verify when `ToolOperation` succeeds and `validate_outputs` passes.

### 2.3 (1c) Unified Run Context (Step I/O, Messages & Artifact Store)

- **Full History Across All Stages:** Every stage (`interpret`, `answer`, `draft_plan`, `task_step`, `assess_next`, `diagnose_failure`, `synthesize_answer`) receives `stage_context.request.messages` (full normalized conversation + paired tool-call/result transcripts).
- **Live Conversation Artifact & Operation Catalog:** `EvidenceCatalog` dynamically includes all `ready` `Artifact` rows and committed `ToolOperation` outputs in `conversation_id` (uploads, downloads, sandbox outputs, workspace reads) with previews up to 4 KiB per text/JSON/CSV/report ref (bounded by `model_max_context_bytes`).
- **Conversation-Scoped Artifact Trust:** Any `ready` immutable `Artifact` in `(project_id, conversation_id)` with verified `sha256` is directly stageable and readable by any step in that `run_id`.

### 2.4 (1d) All 4 Sandbox Profiles & Bidirectional I/O

- **All 4 Managed Profiles Honored:** `logs-data`, `iac-validation`, `standard`, and `devops-shell` are surfaced with their `ProfileMetadata` (`label`, `use_for`, `limitations`) in `_draft_prompt` and `_step_instruction`.
- **Profile Resolution Without Catch-22:** If `step.profile_id` is set, admission stamps it when omitted by the tool call; if `step.profile_id` is `None`, admission accepts any eligible mounted profile chosen by the tool call (falling back to `"standard"` / configured `sandbox_profile_id` when no profile catalog is mounted).
- **Bidirectional Sandbox I/O:** Zero-input `python_execute` calls (`request.inputs == ()`) are permitted; `OPENSHIP_INPUT_DIR/<alias>`, `OPENSHIP_PARAMETERS`, `OPENSHIP_OUTPUT_DIR/<alias>` (`text/plain`, `text/csv`, `application/json`, `image/png`, `image/jpeg`), and `stdout`/`stderr`/`exit_code` are honored end-to-end.

---

## 3. Lowered Engineering Bars & Explicit MVP Non-Goals

| Area | Previous Plan Requirement | Deliverable MVP Bar |
| --- | --- | --- |
| **Run / Session Identity** | Multiple `Run` rows + `TaskRunBinding` + `admit_task_successor` | **1 conversation = 1 `run_id`**, re-queued via `RunJob.dispatch_generation += 1` |
| **Artifact & Step Input Access** | `_independent_session` DB-pool isolation + `TaskInputBinding` origin ceremony | **Conversation-scoped trust:** `ready` artifacts in `(project_id, conversation_id)` with verified `sha256` |
| **Output & Step Verification** | Mandatory 7-family `reviewed_checks` + `"under key X"` regex | Exit `0` + `validate_outputs` verifies by default; explicit `reviewed_checks` optional |
| **Prompt / Citation Policing** | Mandatory `'Basis:'` suffix, strict citation tokens, 25% word-overlap check | Natural LLM responses + fence-tolerant JSON; validate capability IDs, DAG order, and existing refs |
| **Budgets & Allowances** | 4 overlapping ledgers (`RunBudget` + `ConversationEpisodeLimits` + `TaskAllowance` + 6D `TaskGrantRecord`) | **1 per-turn safety ceiling** (`LoopLimits` scoped to current `claim.fence`: e.g. 24 turns, 16 tool calls, 3 step attempts) |
| **Human-in-the-Loop Waits** | 7 decision kinds × 12 actions + lost-ACK successor replay | **3 core waits** on the same `run_id`: `clarification`, `plan_confirmation`, and `continue`/`stop` |
| **Legacy & Hardening** | Delete `v1–v5` (`task_graph.py`), 2-process PG races, restore audits, NATS chaos | Leave `v1–v5` untouched; keep existing `GuardedPostgresSaver`, lease fencing, and Rayloc log redaction; defer rest to post-MVP |
