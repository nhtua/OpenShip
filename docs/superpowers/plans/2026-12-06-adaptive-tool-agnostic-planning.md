# Implementation Plan: Adaptive Tool-Agnostic Planning (`TaskPlanV3`)

> **Spec:** [2026-12-06-adaptive-tool-agnostic-planning-design.md](../specs/2026-12-06-adaptive-tool-agnostic-planning-design.md)
> **Scope Constraints:** `SkillDescriptor` is a placeholder type only (no skill engine); SE/Infra/Ops tools and workflows are out of scope; zero Alembic migrations; all existing credential-free and `--pg-lane` Postgres tests must pass.

## Wave Structure & Parallelism

| Wave | Milestone | Slices & Exclusive Write Sets | Mode |
|---|---|---|---|
| **Wave 1** | M1: Descriptors, Stub & Generic Failure Report | **1A:** `capabilities/contracts.py`, `capabilities/definitions.py`, `capabilities/policy.py`, `tests/execution/test_definition_registry.py`<br>**1B:** `runs/tasks/v6_contracts.py`, `runs/nodes/repair.py`, `runs/service.py`, `tests/test_task_v6_contracts.py`, `tests/test_v6_native_repair.py` | Parallel (`share`) |
| **Wave 2** | M2: Decoupled Planning, Two-Tier Prompts, Validation & Routing | **2A:** `runs/nodes/interpretation.py`, `runs/nodes/planning.py`, `runs/tasks/inference.py`, `tests/test_v6_native_plan*.py`, `tests/test_task_inference.py`<br>**2B:** `runs/tasks/inputs.py`, `runs/nodes/execution.py`, `tests/test_task_input_bindings.py`, `tests/test_v6_native_tasks.py` | Parallel (`share`) |
| **Wave 3** | M3 + M4: Outcome Verification, Scope Gating & `web_fetch` | **3A:** `runs/tasks/v6_verification.py`, `runs/tasks/checks.py`, `runs/tasks/routing.py`, `runs/nodes/planning.py`, `tests/test_v6_native_plan_verification.py`, `tests/test_task_routing.py`<br>**3B:** `tools/web_fetch/*`, `capabilities/definitions.py`, `runs/service.py`, `tests/test_web_fetch_tool.py` | Parallel (`share`) |
| **Wave 4** | M5: Bounded `for_each`, Replay (`StageKey.iteration`) & `WorkingMemoryV1` | **4A:** `runs/sessions/stages.py`, `runs/tasks/contracts.py`, `runs/tasks/v6_contracts.py`, `runs/tasks/memory.py` (new)<br>**4B (sequential after 4A):** `runs/nodes/execution.py`, `runs/nodes/reasoning.py`, `tests/test_v6_adaptive_planning.py` | Sequential (`inherit`) |
| **Wave 5** | M6: Rolling-Horizon `TaskPlanV3`, Frontier Archival & E2E Tests | **5:** `runs/tasks/v6_contracts.py`, `runs/tasks/state.py`, `runs/tasks/projections.py`, `runs/nodes/planning.py`, `runs/nodes/reasoning.py`, `tests/test_v6_adaptive_planning.py`, `tests/integration/test_v6_native_continuation_postgres.py` | Sequential (`inherit`) |
| **Wave 6** | Review & Full-Gate Verification | `@reviewer` audit -> fix any defects -> `run_selected_tests.py --full-lane --pg-lane` | Review + Gate |

---

## Wave 1 — Milestone 1 Details

### Slice 1A (`implementer-1`, `workspace: "share"`)
- **Write [exclusive]:**
  - `apps/api/src/openship/capabilities/contracts.py`
  - `apps/api/src/openship/capabilities/definitions.py`
  - `apps/api/src/openship/capabilities/policy.py`
  - `apps/api/tests/execution/test_definition_registry.py`
- **Changes:**
  1. In `capabilities/contracts.py` (keep `CapabilityManifest`, `CapabilityManifestV2`, `CapabilityManifestV3` digests unchanged!): add `RiskTier`, `VerificationMode`, `CapabilityIOTraits`, `ProfileRequirement`, `CapabilityDescriptor`, `SkillDescriptor` (stub placeholder only), and `ToolFailureReportV1`.
  2. In `capabilities/definitions.py`: extend `ToolDefinitionEntry` (`L93-L151`) with `summary`, `prompt_hints`, `risk_tier`, `profile_requirement`, `io_traits`, `verification_mode`, and `diagnostic_projector` (safe defaults so any custom/registered tool works without boilerplate), add a `to_descriptor()` helper, and populate concrete descriptors + projectors on all `_builtin_definition` entries (`L593-L795`).
  3. Update `capabilities/policy.py` only if policy helpers expose descriptor summaries cleanly (preserve `_DEFAULT_DISABLED_IDS` behavior).
  4. Add unit tests in `tests/execution/test_definition_registry.py` verifying descriptor defaults, `SkillDescriptor` stub, and `ToolFailureReportV1` projection.
- **Verify:** `cd apps/api && uv run pytest -q tests/execution/test_definition_registry.py tests/execution/test_contracts.py tests/test_tool_policy.py`

### Slice 1B (`implementer-2`, `workspace: "share"`)
- **Write [exclusive]:**
  - `apps/api/src/openship/runs/tasks/v6_contracts.py`
  - `apps/api/src/openship/runs/nodes/repair.py`
  - `apps/api/src/openship/runs/service.py`
  - `apps/api/tests/test_task_v6_contracts.py`
  - `apps/api/tests/test_v6_native_repair.py`
- **Read-only Refs:** `apps/api/src/openship/capabilities/contracts.py`, `apps/api/src/openship/capabilities/definitions.py`
- **Changes:**
  1. In `runs/tasks/v6_contracts.py`: add `capability_configs: dict[str, dict[str, Any]] = Field(default_factory=dict)` and `admitted_skills: tuple[SkillDescriptor, ...] = ()` (placeholder) to `ExecutionConfigV6` (`L34-L60`), plus `runtime_params: dict[str, Any] = Field(default_factory=dict)` on `TaskStepV2` (`L406-L428`) — preserving `canonical_plan_bytes` (`L461-L486`) by omitting empty `runtime_params` so all existing plan digests stay identical.
  2. In `runs/service.py` (`_chat_tool_authority`, `L512-L730`): populate generic `capability_configs` alongside existing snapshot fields without breaking connector resolution.
  3. In `runs/nodes/repair.py` (`diagnose_failure`, `L332-L420`): when `PythonExecutionReportV1` (`snap.diag_artifact`) is absent for a non-Python step failure, project a `ToolFailureReportV1` from `ToolDefinitionEntry.diagnostic_projector` + `snap.op_error_code` / `snap.op_result_json` instead of returning `missing_diagnostic_report`, keeping `PythonExecutionReportV1` behavior intact for Python steps.
  4. Add unit tests in `tests/test_task_v6_contracts.py` and `tests/test_v6_native_repair.py`.
- **Verify:** `cd apps/api && uv run pytest -q tests/test_task_v6_contracts.py tests/test_v6_native_repair.py`

---

## Wave 2 — Milestone 2 Details

### Slice 2A (`workspace: "share"`)
- **Write [exclusive]:** `runs/nodes/interpretation.py`, `runs/nodes/planning.py`, `runs/tasks/inference.py`, `tests/test_v6_native_plan.py`, `tests/test_v6_native_plan_prompt.py`, `tests/test_v6_native_plan_grounding.py`, `tests/test_task_inference.py`
- **Changes:**
  - `interpretation.py`: Route `intent == "task"` directly to `draft_plan` (remove dependency on `reasoning: ... multi-step` prefix while remaining compatible if present).
  - `planning.py`: Replace tool-specific prose in `_DRAFT_ENVELOPE_LINES` (`L148-L220`) with a schema-driven Tier-1 capability renderer reading `CapabilityDescriptor` (`id`, `summary`, `risk_tier`, `io_traits`, `verification_mode`, `profile_requirement`) from `allowed_capabilities`.
  - `inference.py`: Allow `runtime_params` in `_DRAFT_STEP_KEYS`, validate `runtime_params` against `descriptor.input_schema`, enforce `max_output_aliases` and `profile_requirement` from `descriptor.io_traits`/`profile_requirement` (zero hardcoded tool IDs), keep `input_names` strictly for `EvidenceCatalog`, and relax `_goal_is_grounded` from brittle token-overlap ratios to non-empty + request-grounded validation.

### Slice 2B (`workspace: "share"`)
- **Write [exclusive]:** `runs/tasks/inputs.py`, `runs/nodes/execution.py`, `tests/test_task_input_bindings.py`, `tests/test_v6_native_tasks.py`
- **Changes:**
  - Remove hardcoded `workspace_read_file` / `python_execute` / `_selected_task_input_ids` / `_criterion_contract_lines` branches; resolve input artifact extraction, `requires_prior_read`, and profile requirements from `ToolDefinitionEntry` / `CapabilityDescriptor`.
  - Inject Tier-2 (`prompt_hints`, `input_schema`, `step.runtime_params`) into `task_step`.

---

## Wave 3 — Milestones 3 & 4 Details

### Slice 3A (`workspace: "share"` — Verification & Scope Gating)
- **Write [exclusive]:** `runs/tasks/v6_verification.py`, `runs/tasks/checks.py`, `runs/tasks/routing.py`, `runs/nodes/planning.py`, `tests/test_v6_native_plan_verification.py`, `tests/test_task_routing.py`
- **Changes:**
  - Dispatch `verify_step_v6` and `completion_stop_v6` on `descriptor.verification_mode` (`execution_outcome | artifact_criteria | observation_schema`).
  - Update `classify_revision` and `publish_plan` gating to gate on `(approved_capabilities, max_risk_tier, mutating target resources, for_each over mutating_*)` rather than raw step-ID addition/removal.

### Slice 3B (`workspace: "share"` — `web_fetch` Tool)
- **Write [exclusive]:** `tools/web_fetch/__init__.py`, `tools/web_fetch/contracts.py`, `tools/web_fetch/tool.py`, `capabilities/definitions.py`, `runs/service.py`, `tests/test_web_fetch_tool.py`
- **Changes:**
  - Implement SSRF-safe, DNS-rebind-protected, redirect-revalidated, byte-capped HTML-to-text `web_fetch` returning the frozen `succeeded`/`failed` envelope (`<= 8KB` snippet), registered via `CapabilityDescriptor` (`risk_tier="read_only_external"`, `verification_mode="execution_outcome"`).

---

## Wave 4 — Milestone 5 Details (`for_each`, Replay & `WorkingMemoryV1`)
- **4A:** `runs/sessions/stages.py` (`StageKey.iteration`, omitting `None` from `identity`), `runs/tasks/contracts.py` (`TaskCallBinding.iteration`), `runs/tasks/memory.py` (`WorkingMemoryV1`, `MemoryFindingV1`, `MemoryErrorV1`, delta folding + `max_bytes` deterministic truncation), `runs/tasks/v6_contracts.py` (`ForEachSpec`, `execution_mode`, `for_each` on `TaskStepV2`).
- **4B:** `runs/nodes/execution.py` (zero-turn `for_each` binding + `WorkCharge` budget clamping + deterministic `dispatch` loop recording per-iteration `StageResult` + memory delta), `runs/nodes/reasoning.py` (fold memory deltas + data-fenced `untrusted=True` prompt rendering in `assess_next` & `synthesize_answer`), `tests/test_v6_adaptive_planning.py`.

---

## Wave 5 — Milestone 6 Details (`TaskPlanV3`, Frontier Archival & Acceptance)
- `runs/tasks/v6_contracts.py` (`MilestoneV3`, `TaskStepV3`, `TaskPlanV3`, `read_canonical_plan` supporting `v2 | v3`), `runs/tasks/state.py` (`save_plan` frontier archival without `recovery_history_conflict`), `runs/tasks/projections.py`, `runs/nodes/planning.py`, `runs/nodes/reasoning.py` (`replan_horizon`), `tests/test_v6_adaptive_planning.py` (Dell laptop E2E <=5 deals & 0-results/errors + crash/resume replay), `tests/integration/test_v6_native_continuation_postgres.py`.

---

## Wave 6 — Review & Full Verification Gates
1. `@reviewer` audits unified diff + verification proof against the spec.
2. Land fixes if requested.
3. Copy `.env`, `secrets/`, `deploy/` from `~/Dev/github.com/nhtua/openship/` into the worktree (ensuring untracked files remain gitignored), start/verify Dev Stack Postgres (`openship_test`), stage changed files, and run:
   - `cd apps/api && uv run ruff check .`
   - `cd apps/api && uv run python scripts/run_selected_tests.py --full-lane --pg-lane`
