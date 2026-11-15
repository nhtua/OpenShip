# Task 8 V5 Reuse and Input Staging Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Complete parent Task 8 by connecting existing v5 planning/execution behavior to exact prior-conversation inputs and authorized sandbox staging in v6.

**Architecture:** Refactor the existing planner, task execution and backend verification into one current conversation-aware implementation. Reuse working algorithms; replace incompatible code without a legacy adapter layer. Extend the current workspace, operation ledger, gateway and sandbox preparation path with durable task/plan/session bindings.

**Tech Stack:** Existing Python, SQLAlchemy/Alembic, LangGraph, artifact storage and sandbox HTTP client.

**Spec:** [Scope addendum](../specs/2026-11-14-agent-v6-reuse-v5-scope-addendum.md) and [parent design](../specs/2026-11-13-planning-v2-conversation-continuity-and-python-repair-design.md); the user's reuse direction supersedes the separate-validator proposal.

**Parent:** [Planning V2 Task 8](2026-11-13-planning-v2-conversation-continuity-and-python-repair.md#task-8-admit-exact-earlier-conversation-files-as-task-inputs).

**Status:** User approved execution on 2026-11-14; implementation in progress.

## Global Constraints

- Reuse working planning/execution/verification; rewrite interfaces and remove obsolete version paths as necessary. There is no backward-compatibility requirement.
- Keep v6 disabled. Enable a complete tested internal path behind the gate, not unconditional graph-version admission.
- One durable conversation context; literal single-Run-record semantics require clarification before lifecycle changes.
- Retain full admitted history; no summary, last-N window or silent clipping.
- Data access is not executable-source or connector/profile authority.
- No row lock spans artifact/provider/sandbox I/O. Commit authority changes in short owned transactions, not arbitrarily delayed caller transactions.
- Use existing artifact, operation, transcript, inbox and queue ledgers.
- No live/paid calls, production migration, push or merge.
- Never run `tests/integration/test_tool_admission_postgres.py` in its current fixed-database form or blindly clean up its unknown prior database state.
- PostgreSQL tests create and clean only UUID-owned schemas on the authorized disposable endpoint.
- Each implementation unit uses RED → minimal change → GREEN → local commit → independent review; record exact commands/results and unresolved gates.
- Parent diagnostics stay bounded at 256 KiB combined stdout/stderr and a 16 KiB model envelope; Rayloc remains best effort and unavailable/incomplete redaction never exposes raw diagnostics.

## Progress

| Unit | Status | Completion evidence required |
| --- | --- | --- |
| Existing guard hardening through `d9e1d7e` | Scoped review accepted | 91 focused/69 related passes reported; PostgreSQL concurrency still open |
| 8A Refactor the current task lifecycle | Complete through `7e77393` with carried items | Membership-based task lifecycle wired into the v6 runtime behind the disabled gate; composed PostgreSQL lifecycle test passes |
| 8A2 Membership-aware waits, recovery waits and lock order | Complete through `7e77393` with one carried item | Worker resolves waits by membership; recovery reports bound to the current plan; canonical wait-path lock order |
| 8B Persist complete input authority | Complete through implementation report | Reloaded exact plan/session/artifact pins; migration 045 and populated legacy-row safety test |
| 8C Connect committed workspace reads to bindings | Not started | Actual workspace operation produces current task input |
| 8D Dispatch and stage pinned bindings | Not started | Actual gateway-to-preparation path; admitted limits preserved, never widened |
| 8E Qualify concurrency and transaction ownership | Not started | Safe real PostgreSQL race tests |
| 8F End-to-end Task 8 acceptance | Not started | Workspace → binding → gateway → staged bytes/reload, independently reviewed |

## Carried items

These are accepted as belonging to another unit. Each must be closed before the
parent Task 8 is complete, and the final review must confirm each one.

| Carried item | Owning unit | Status |
| --- | --- | --- |
| Admission replaces resolved limits with higher default `TaskLimits()`/`LoopLimits()`, widening a configured ceiling | 8D | Open |
| Composed PostgreSQL successor-wait test through `Worker.process_job` — no production admission path binds a successor run to an existing task | Successor-admission unit (parent Task 16) | Open |
| PostgreSQL contention, lock-wait and lease-expiry qualification | 8E | Open |
| Typed failed-report publication, durable replay and evidence authorization | Parent Tasks 9/11 | Open |

Do not mark the parent complete because any single unit passes. Update this
table and the parent execution ledger in the same change as verified progress.

## Review Focus

- Same display name on two artifacts must never substitute bytes (8C/8F).
- Expired or recreated sandbox must not destroy durable input identity (8D/8F).
- A changed plan, session epoch, permission or lease during a read must refuse
  dispatch without losing conversation history (8D/8E).
- Consumer execution must never inherit the producer's connector, profile or
  executable-source permission (8C/8D).
- Old version gates or fixed collection limits must not prevent the new task
  flow or replace its actual admitted allowances (8A/8B).

## File responsibilities

Paths below are relative to `apps/api/src/openship/`.

| Files | Responsibility |
| --- | --- |
| `runs/task_graph.py`, `runs/tasks/inference.py`, `state.py`, `verification.py` | Refactor working task behavior into the current conversation-aware flow |
| Create `runs/tasks/task_context.py` | Internal immutable current task context, not a compatibility framework or new planner |
| `runs/tasks/v6_state.py`, `v6_contracts.py` | Current session/task membership and persistence; consolidate redundant old contracts where useful |
| `runs/conversation_graph.py`, `runs/sessions/runtime.py` | Invoke reused task behavior with durable conversation context |
| `runs/tasks/models.py`, next additive migration | Complete durable input binding identity |
| `workspace/tools.py`, `execution/publication.py`, `runs/tasks/inputs.py` | Resolve committed workspace evidence and bind exact references |
| `execution/admission.py`, `gateway.py`, `capabilities/contracts.py` | Carry and revalidate admitted operation binding |
| `sandboxes/contracts.py`, `tool.py`, `python_tool.py` | Consume admitted binding and stage exact bytes |

### 8A: Refactor the existing task lifecycle for the current plan

**Interfaces:** Introduce an internal immutable `TaskExecutionContext` in
`task_context.py` carrying graph version, current run/task, session/epoch where
applicable, pinned configuration and current plan identity. Change existing
function signatures and callers together as needed. Reuse reference rebuilding,
dependency checks, step selection and backend evidence rules; current persistence
uses task membership rather than assuming task origin equals current run.

- [ ] RED: create `tests/test_task_current_lifecycle.py`. Exercise real plan-draft validation and persistence from an admitted context, then reload/select the same logical step. Assert invalid capability/profile refs still refuse, membership cannot write a foreign task, and current limits come from admitted task allowances rather than obsolete v5 fixed ceilings.
- [ ] Run `uv run pytest -q tests/test_task_current_lifecycle.py` from `apps/api`; record the actual behavior failure before changes.
- [ ] Refactor current task functions and callers directly around session/task authority. Remove incompatible old-version assumptions rather than maintaining v5/v6 adapters. Do not just remove version checks without fixing their underlying assumptions or introduce an independent planner.
- [ ] GREEN: run the new tests plus `tests/test_task_contracts.py`, `tests/test_task_v6_contracts.py`, `tests/test_task_state.py`, `tests/test_task_graph.py`, and `tests/test_task_run_bindings.py`.
- [ ] Commit with normal hooks and obtain a scoped spec/quality review.

### 8A2: Make waits, recovery waits and locking membership-aware

**Interfaces:** The worker's durable-wait handler resolves the task through
task membership (`TaskRunBinding`), never `TaskRecord.run_id`. A recovery
decision is recognized as a wait by its own digest source, not only by
`expected_digest == task.digest`. `park_task_wait` acquires locks in the
canonical order: conversation → project → session → run → run-job → task.

**Dependencies:** 8A (the membership-based task lifecycle it corrects).

- [ ] RED: extend `tests/test_task_current_lifecycle.py` and the composed
  PostgreSQL test with a successor member run whose durable wait is resumed;
  a recovery wait that is recognized by the worker; and a rollback regression
  that starts from a session holding unrelated pending caller work and asserts
  that work is neither committed nor lost while the authority change commits
  alone or rolls back.
- [ ] Run the focused modules; record RED.
- [ ] Implement membership-based task resolution in the worker wait path,
  recovery-wait recognition, canonical lock ordering in the wait path, and the
  owned-transaction rollback behavior the regression requires.
- [ ] GREEN: run the focused modules plus the composed PostgreSQL test on the
  authorized disposable endpoint using a uniquely owned schema.
- [ ] Commit, update this progress table and obtain scoped review.


**Interfaces:** Extend `TaskInputBinding` with exact `plan_id`, `plan_digest`,
`session_id`, and `session_epoch` pins, retaining task/revision/step, full
`ArtifactRef`, producer run and purpose. An incomplete row is not
silently upgraded into execution authority. Existing `bind_task_input(...)`
derives pins from locked current records; callers do not supply trusted pins.

**Migration:** `045_task_input_authority.py` after `planning044`, moving the
unimplemented continuation-decision migration to `planning046`. This allocation
was approved with this sub-plan on 2026-11-14. Never edit applied revisions.
Update the parent migration table and the parent Task 15 brief references
together when implementing this unit.

- [ ] RED: extend `tests/test_task_input_bindings.py` for complete expunge/reload, pin mismatch, changed epoch/plan, conflicting replay and incomplete-row refusal. Add `tests/test_task_input_authority_migration.py` for the current fresh schema and a supported transition from the development schema that never invents authority for incomplete rows.
- [ ] Run both files; record expected behavior failures.
- [ ] Implement required current-schema identity fields and immutable pin semantics. Do not add nullable compatibility behavior solely for old versions. Use 8A's actual persisted plan identity; do not synthesize a validated row in the nominal path. Any removal of existing development data needs explicit authorization; schema consolidation must not silently perform cleanup.
- [ ] GREEN: run both files and `tests/test_task_state.py`; later 8E must qualify the migration on real PostgreSQL.
- [ ] Commit, update migration sequencing and progress, obtain review.

### 8C: Bind the result of the existing workspace-read operation

**Interfaces:** Add
`bind_workspace_read_input(db, *, claim, task_id, plan_revision, step_id, operation_id) -> TaskInputBinding`
in `runs/tasks/inputs.py`. Resolve the complete artifact from the committed
workspace-read operation/result; enforce current consumer scope and current
plan membership, not filename or arbitrary model-supplied reference.
The operation is producer evidence, not authority over the consumer.

- [ ] RED: create `tests/test_workspace_task_input_flow.py`. Invoke the real workspace-read capability/publication, bind its committed result, expunge/reload and compare exact artifact ID/hash/size/media. Assert foreign scope, non-read operation, malformed result, duplicate names, uncommitted operation and filename-only selection refuse. Assert data access cannot approve executable source or inherit producer connector/profile access.
- [ ] Run `uv run pytest -q tests/test_workspace_task_input_flow.py`; record RED.
- [ ] Wire the reused task input-selection stage to this helper using the existing gateway's committed operation ID. Byte reads and lock-taking persistence must have separate phases; commit the binding in a short owned transaction.
- [ ] GREEN: run this file plus `tests/test_workspace_tools.py` and `tests/test_task_input_bindings.py`.
- [ ] Commit, update progress and obtain review.

### 8D: Carry binding identity through existing admission and staging

**Interfaces:** Define an immutable operation input-pin payload in
`capabilities/contracts.py`, containing binding/task/current plan/session
identity and exact artifact ref. Persist it with the existing operation's
admitted inputs; no second operation ledger. Extend sandbox `ExecutionRequest`
with a task-input context required for task-owned staging. Keep non-task manual
requests explicitly scoped only if still supported by the current product.
Derive context from persisted admission, not model arguments.

- [ ] RED: create `tests/test_task_input_dispatch_staging.py` driving the actual gateway/admission/preparation code. Assert exact bytes staged, claim/request mismatch refused before storage, missing/deleted/revoked binding or changed plan/epoch fails, and no dependent input grants source permission. Assert actual source/profile requirements use the consumer snapshot and any supported non-task requests cannot bypass task scope checks. Assert that admission preserves the resolved/admitted limits and cannot widen them: a resolved attempt/step/tool/turn ceiling above the default `TaskLimits`/`LoopLimits` defaults must survive admission unchanged, and a resolved ceiling below the defaults must not be widened by them.
- [ ] Run the new file; record RED.
- [ ] Wire `resolve_chat_inputs` and the maintained Python handler to consume pins; revalidate claim, current plan/session and artifact readiness before dispatch and after reads under canonical locks. Use immutable pre-I/O snapshots and locked refreshed values. Open the gated v6 branch only when it invokes the existing authorized task path; do not remove a refusal in isolation. Preserve admitted limit authority at admission: the resolved loop limits must never be replaced by default `TaskLimits()`/`LoopLimits()` values, because those defaults are higher and can widen a configured ceiling. Narrowing is permitted; widening is not.
- [ ] GREEN: run the new file, `tests/sandboxes/test_tool.py`, `tests/sandboxes/test_python_tool.py`, `tests/execution/test_gateway.py`, and `tests/test_sandbox_task_input_compatibility.py`.
- [ ] Commit and obtain review. Typed failed-report publication and accounting remain parent dependencies; do not claim a qualified repair loop.

### 8E: Prove transactional authority under real PostgreSQL contention

**Files:** Create `tests/integration/test_task_input_authority_postgres.py`.

**Interface:** Use a UUID-owned schema fixture patterned after the safe
allowance fixture; schema-only search path, plain owned creation and
ownership-gated cleanup. Never reuse the prohibited fixed-database fixture.
Transactions belong to the integration service, not a user-controlled delay
after an authority helper returns.

- [ ] RED: reproduce plan revision/status change, session takeover, lease expiry while waiting for locks, binding revocation and stale identity-map cases using two independent connections. Assert no accepted binding/dispatch survives the losing authority change. Cover scope change at the staging comparison-to-lock boundary. Prove there is no row lock during storage reads and rollback leaves no binding. Test migration upgrade/downgrade guards on populated data.
- [ ] Run only this new owned-schema module against the authorized disposable PostgreSQL endpoint; record RED.
- [ ] Correct short transaction ownership, consistent conversation → project → session → run → job → task/resource lock order and database-time checks immediately before controlled commit. Document the exact temporal guarantee; do not promise lease validity at arbitrary later times.
- [ ] GREEN: rerun the module with repeated contention cases and the focused local suite. Do not count a synthetic SQLite interleaving as PostgreSQL evidence.
- [ ] Commit, record database evidence and obtain independent transaction review.

### 8F: Complete the real Task 8 journey and qualify it

**Files:** Create `tests/test_task8_end_to_end.py`; update parent Task 8,
this progress table and `docs/validations.md`.

**Interfaces:** Use the real adapted task flow, workspace capability, gateway,
committed input pins, existing sandbox selection/preparation and maintained
HTTP client with synthetic transport. Mock the external provider transport,
not the internal authorization/publication boundary.

- [ ] RED: assert an earlier committed conversation file is read, bound by the current real plan step, admitted and staged byte-for-byte. Reload fresh database sessions and prove the same binding. Repeat with a reused sandbox and with provider-confirmed sandbox expiry/recreation; neither case grants authority from leftover sandbox files.
- [ ] RED: assert missing/pruned/changed artifact bytes block only current work while history remains; same-name artifacts cannot alias; changed consumer policy/profile or foreign scope refuses; a committed operation reload does not redispatch. Assert gate-off refuses all new v6 task paths.
- [ ] Run `uv run pytest -q tests/test_task8_end_to_end.py`; record RED and finish any missing integration without bypassing downstream safety gates.
- [ ] GREEN: run all 8A–8F focused modules, current-behavior regressions and the safe PostgreSQL lane. Update or remove tests whose only requirement is obsolete-version compatibility, documenting why; preserve tests for authorization, evidence integrity and current behavior. Report every skip/failure and keep incomplete parent dependencies explicit.
- [ ] Commit and obtain full Task 8 acceptance review. Check off parent Task 8 only when its real workspace-to-staging acceptance passes; do not infer Tasks 9–14 or product rollout from it.

## Adjacent parent work, not extra Task 8 completion gates

- Tasks 9/11: connect typed diagnostics and durable failed reports to the
  existing handler/gateway/publication. This is not another sandbox service.
- Task 13: add output-reading satisfaction assessment and persist verdict,
  rationale and evidence using the existing verifier/model runner.
- Task 12: explain accounting failures and user impact before redesign work.
  The known unsafe clock remains unwired.
- Task 14: connect the bounded diagnose/repair/recheck loop after those
  actual execution dependencies are qualified.

## Self-review and handoff

This draft covers each original Task 8 acceptance requirement in 8C–8F,
reuses working task algorithms without preserving legacy versions in 8A/8D, and assigns durable pins and concurrency
proof to 8B/8E. It distinguishes actual provider transport simulation from
stubbed internal integration. No task is marked complete from passing
helper tests alone.

Review the run-lifecycle clarification and proposed migration allocation
before implementation. Retain the selected execution method:
GPT-6 Luna implementation and GPT-6.1 Terra independent review.
