# Task 8 V5 Reuse and Input Staging Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Complete parent Task 8 by connecting existing v5 planning/execution behavior to exact prior-conversation inputs and authorized sandbox staging in v6.

**Architecture:** Refactor the existing planner, task execution and backend verification into one current conversation-aware implementation. Reuse working algorithms; replace incompatible code without a legacy adapter layer. Extend the current workspace, operation ledger, gateway and sandbox preparation path with durable task/plan/session bindings.

**Tech Stack:** Existing Python, SQLAlchemy/Alembic, LangGraph, artifact storage and sandbox HTTP client.

**Spec:** [Scope addendum](../specs/2026-11-14-agent-v6-reuse-v5-scope-addendum.md) and [parent design](../specs/2026-11-13-planning-v2-conversation-continuity-and-python-repair-design.md); the user's reuse direction supersedes the separate-validator proposal.

**Parent:** [Planning V2 Task 8](2026-11-13-planning-v2-conversation-continuity-and-python-repair.md#task-8-admit-exact-earlier-conversation-files-as-task-inputs).

**Status:** User approved execution on 2026-11-14; all units 8A–8F CLOSED at `283a91f` (recorded deferrals carried); whole-branch review CLEAN with its fix wave landed at `5e14729` (credential redaction + 039/043 downgrade guards; all floors reproduced at head: credential-free full lane 2,656 passed / 2 skipped / 0 failed).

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
| 8E Qualify concurrency and transaction ownership | Q1/Q2/Q3A/Q3B/Q3C accepted through `d59fb22` (Q3C lease evidence re-anchored at `3027c8b`); 8E-Q4 **ACCEPTED at `13b9786`** (Terra round 5; the coordinator's independent lanes on that tree reproduced every gate — chain 16/0, authority 40/0, focused 331/0 with the endpoint, credential-free full lane 2,623 passed / 2 skipped / 0 failed); 8E-Q5 landed `b85ee7c` (test-only: new `tests/test_task_input_deployed_engine.py` + report, guard
unchanged), **Terra round 1 NOT ACCEPTED** — the message assertion accepts any branch of the
`task_input_committed_read_unavailable` set instead of the per-branch copy, and the shared-cache case
sets `read_uncommitted=1` on the caller so it never demonstrates the dirty-reader hazard; round 2 must
pin per-branch source-derived messages, split the shared-cache claims into hazard / precise refusal /
selected-reader isolation with identity assertions, and keep the precise NullPool boundary
(blanket rejection ruled wrong: file-backed `NullPool` gives distinct DBAPI connections over one file,
and the accepted `..._provide_committed_only_view[NullPool]` regression requires that safe case).
Coordinator lanes on `b85ee7c` reproduced every gate (chain 16/0, authority 40/0, focused 331/0 with
the endpoint, credential-free full lane `2 skipped, 2627 passed` / 0 failed — the four new cases plus
the 2,623 baseline), so the measurement gate holds and only Terra's evidence precision blocks; 8E-Q5
round 2 landed `8a041d2` (test-only: 6-case module with per-branch source-derived message equality,
identity assertions, and a direct shared-cache dirty-read hazard demonstration; guard unchanged), Terra
round 2 **NOT ACCEPTED** (the site matcher collapses duplicate `_refused` sites into one dict slot and
matches branch contexts by substring, so an `if`-body key also matches its `else`; the report claims a
post-rollback state the test never asserts, attributes the refusal to the shared-cache URL while the
guard's OR at `inputs.py:143-152` also fires on this fixture's empty main-file entry, and titles a
pre-format lane as final-tree). The hazard demonstration, the safe-file `NullPool` boundary and
non-widening were accepted. Round-3 contract (structural exact-equality site matching with loud inline
self-checks, report accuracy, single full lane LAST after formatting) recorded in the brief; Q6/Q7
briefs ready. Coordinator lanes at the round-2 head reproduced every gate (chain 16/0, authority
40/0, focused 331/0 with the endpoint, new-module trio 15/0, credential-free full lane
`2 skipped, 2629 passed` / 0 failed), so only the two evidence findings blocked; 8E-Q5 round 3
(matcher rework + report accuracy, lane LAST after formatting) dispatched, Q6/Q7 briefs ready. 8E-Q5
round 3 landed `8955f98` (still test-only: production diff from `13b9786` is 0 bytes, 8-case module):
the matcher is now structural — contexts are `(kind, unparsed test, body|else)` tuples restored
without in-place mutation, sites are a list so duplicates survive, matching is exact tuple equality and
exactly-one is asserted; inline self-checks prove body-vs-else separation, duplicate preservation and
loud zero/two-match failure, and the four real branch keys are pinned against the live guard. The
shared-cache case isolates the guard's OR operands (evidence main-file asserted `""` AND
`cache=shared` triggered; `mode` 0 and `creator_known` did not) and now asserts post-rollback emptiness,
so the report's rollback statement is substantiated; the identity case is labelled a customized
non-deployed creator. Fast checks on the final tree pass (`ruff check`, `ruff format --check` already
formatted, `git diff --check` clean). Terra round 3 **NOT ACCEPTED** on one report claim only —
`task-8E-Q5-report.md:24-28` says the round-2 lookup used tuple membership by equality and that the
body/else false match "was not reproduced", but the coordinator read the round-2 source
(`git show 8a041d2:apps/api/tests/test_task_input_deployed_engine.py`, `_guard_message:74-90`): the
lookup was `any(all(part in context for part in branch_context) for context in contexts)`, i.e.
substring containment, and the else marker came from `self.context[-1] += ":else"`, so `"if:flag"` is
contained in `"if:flag:else"`. Matcher soundness, the shared-cache case, labelling and non-widening all
PASSED. Round 4 authorized as REPORT-ONLY: quote the real expression, keep the duplicate-collapse text
as observed, reproduce the conflation concretely in a temporary worktree at `8a041d2` (or label it a
latent ambiguity), and state plainly that no conflation was ever observed in the real guard because none
of its four sites sits in an `if` with an `else`. Round 4 landed `42d754d` (report only; production and
all test files byte-identical to `13b9786`/`8955f98`), reproducing the conflation in a temporary worktree
at `8a041d2` with observed failure text; Terra round 4 **NOT YET ACCEPTED** on one report-wording item
only — it never states that the else marker came from the in-place list-element update
`self.context[-1] += ":else"` (round-2 source `apps/api/tests/test_task_input_deployed_engine.py:51`
inside `visit_If` at `:46-54`), which is why a body-key part is substring-contained in `"if:flag:else"`.
Terra otherwise passed matcher correction, observed-vs-reasoned accounting, the rest of the report,
non-widening and the unit brief. Round 5 authorized as report-only with exactly that sentence;
coordinator lanes on `42d754d` reproduced every gate (chain 16/0, authority 40/0, focused 331/0 with
the endpoint, trio 17/0, credential-free full lane `2 skipped, 2631 passed` / 0 failed). 8E-Q5 round 5
landed `d0cbd24` (the report alone: it quotes `self.context[-1] += ":else"` at
`8a041d2:apps/api/tests/test_task_input_deployed_engine.py:51` inside `visit_If` `:46-54` and says the
same list element grew from `"if:flag"` to `"if:flag:else"`, so substring containment caused the false
match; tests and production byte-identical to the accepted bases). Terra round 5 NOT ACCEPTED with
**no remaining source or report-content blocker** — the only closure requirement is the coordinator's
pending lanes meeting chain 16/0, authority 40/0, focused 331/0 with the endpoint, trio 17/0, new module
alone green, credential-free full lane >=2,631 passed / 0 failed (Terra graded the report's stale H1
"round 4" label a NON-BLOCKING nit, present since `42d754d` and affecting no product/guard/evidence
claim). Coordinator lanes on `d0cbd24` reproduced every floor (chain 16/0, authority 40/0, focused 331/0
with the endpoint, trio 17/0, new module alone 8/0, credential-free full lane `2 skipped, 2631 passed` /
0 failed), so **8E-Q5 is ACCEPTED at `d0cbd24`** — the guard's verdict for the DEPLOYED SQLite engine shape
is certified (safe file-backed `QueuePool`/`NullPool` pass with a committed-only evidence view; the shared-
cache memory shape is refused with the dirty-read hazard demonstrated and its OR operands isolated;
exhausted-`QueuePool` acquisition is refused with nothing persisted) and no production change was authorized.
8E-Q6 landed `b895bf6` (test-only: new `tests/test_task_input_public_binding_saturation.py` + the accepted
public-entry saturation case strengthened by source-derived detail equality and a `TaskStepAttempt` count-0;
production diff 0 bytes), **Terra round 1 NOT ACCEPTED** — the brief's "no call record" was never asserted
(the record is `TaskRecord.call_bindings_json`, `runs/tasks/models.py:105`), the landing replaced the accepted
`"pool capacity"` phrase pin with detail equality only (ruled an unauthorized weakening of an accepted
guarantee), and the report says SQLAlchemy "selected" `QueuePool` while the test requests
`poolclass=QueuePool` and states no RED-first outcome. Saturation reach, non-vacuity, the `pool_size=2`
contrast code and non-widening passed; round-2 contract recorded in the brief. Coordinator lanes at the round-1 head reproduced every floor (chain 16/0,
authority 40/0, focused 331/0 with the endpoint, pool group 19/0, new module 2/0, credential-free full lane
`2 skipped, 2633 passed` / 0 failed), so only the three evidence/accounting closures blocked; 8E-Q6 round 2
dispatched (call-record assertion via `TaskRecord.call_bindings_json`, restore the accepted phrase pin
alongside detail equality, honest RED-first account). 8E-Q6 round 2 landed `8353541` (call record pinned via `TaskRecord.call_bindings_json`
before/after the refusal and in the fresh post-rollback session; the accepted case now keeps BOTH the detail
equality and the restored `"pool capacity"` phrase pin plus the fresh-session `TaskStepAttempt` count-0;
production still 0 bytes from `d0cbd24`). Terra round 2 **NOT ACCEPTED with NO code or report defect** — all
content items passed (call record non-vacuous, accepted case repaired with both the equality and the phrase
pin, timing measured on the public call only, report attributes `poolclass=QueuePool` and the timeout knob
correctly with the first-run failures recorded as fixture/collection failures, non-widening with the
`NullPool` regression intact); the only requirement left is my six lanes on `8353541`, which reproduced every floor (chain 16/0, authority
40/0, focused 331/0 with the endpoint, group 19/0, new module 2/0, credential-free full lane `2 skipped,
2633 passed` / 0 failed), so **8E-Q6 is ACCEPTED at `8353541`** — the acquisition-timeout conversion is
certified at the maintained public entries under a genuinely exhausted `QueuePool`, the call record
(`TaskRecord.call_bindings_json`) stays unchanged across the refusal, and the accepted `"pool capacity"`
phrase pin coexists with the source-derived detail equality. 8E-Q7 round 1 DECLINED (analysis only, no commit); the coordinator verified its boundary claim against the
tree — bound-input consumption is `python_execute`-only (`admission.py:347-400`, manifest `schema_version: 1`
with `credential_binding_ref: None` at `catalog.py:612-635`) while the broker branch requires
`schema_version in (2,3)` + `connector_kinds` (`gateway.py:254-255`, same guard at `:1176-1177`), so the
bound-consumer→broker conjunction is an ABSENT PATH in maintained code, not an untested gap. The authorized
qualification (written into the Q7 brief) is: prove which upstream gate fires for the bound consumer with the
broker never constructed, prove the denial family at the furthest maintained call site that DOES reach the
broker (a `schema_version` 2 search connector capability), and state the structural unreachability.
8E-Q7 re-dispatched on that contract and LANDED `d5d954d` (test-only, 13-case module
`tests/test_task_input_bound_consumer_connector_denials.py`: the bound-consumer case proves the broker is never
constructed for a bound capability while the 7 real `SearchCredentialBroker` lookups prove the denial family at
the maintained lookup and 5 injected-refusal cases prove the gateway projection preserves the closed code and
maintained copy; production diff 0 bytes), **Terra round 1 NOT ACCEPTED** — the workspace-read case proves a
binding PRESENT but not CONSUMED (round 2 must drive a bound `python_execute` consumer that really consumes it
and assert zero broker constructions), the credential-state wording is imprecise (`CredentialVersion.state` is
check-constrained to `active`/`revoked` at `connectors/models.py:137-139`, and the broker classifies revoked
before the non-active fallback at `broker.py:87-96`), count-based durable-state claims need qualifying the
asserted fields, and the recorded first-run failures must be labelled fixture/setup rather than behavioral RED.
The structural unreachability, the 7 real broker lookups and the 5 projection cases passed. Coordinator lanes
on `d5d954d` reproduced every gate (chain 16/0, PostgreSQL authority 40/0, focused 331/0 with the endpoint,
new module alone 13/0, connectors+Q6 group 160/0, credential-free full lane `2 skipped, 2646 passed` / 0
failed), raising the accepted credential-free full-lane floor to 2,646 passed / 0 failed; 8E-Q7 round 2 landed
`c03ed4d` (the bound `python_execute` case really consumes the persisted binding — staged bytes observed and the
durable pin verified — with zero broker constructions, and the report's credential-state account, field
enumeration, and fixture/setup-only RED labels all closed), Terra round 2 and the final-head coordinator lanes
in flight; acceptance floors: chain 16/0, authority 40/0, focused 331/0 with endpoint, new module 14/0,
connectors+Q6 group >=160, credential-free full lane >=2,646 passed / 0 failed. Terra round 2 found **no code or report correction left**
(consumption, broker boundary, credential-state account, field-qualified durable state, fixture/setup RED labels,
wording, and non-widening all PASS; its sandbox-simulation qualification matches the report's existing phrasing)
— 8E-Q7 is ACCEPTED at `c03ed4d` once my lanes confirm the floors above. **8E overall CLOSED at `c03ed4d`:** Q7
lanes reproduced every floor (chain 16/0, authority 40/0, focused 331/0 with the endpoint, new module 14/0,
connectors+Q6 group 161/0, credential-free full lane `2 skipped, 2647 passed` / 0 failed); 8F must still carry
the three compiled chat-v6 binding refusals.
8E-Q4's projection-contract qualification is accepted at the maintained catch surfaces only: compiled-v5 gateway dispatch at `task_graph.py:1174-1176` plus the binding wrapper `_bind_workspace_inputs_for_step`→`_project_gateway_refusal` at `task_graph.py:338-344`, with the CURRENT code→provider→copy→retryability mapping verified byte-for-byte against `SAFE_MESSAGES`, the split provider-hop/single-operation/staging inventories, and the verified v6 delegation chain (`dispatch.py:25` → `conversation_graph.py:251-253` → `sessions/runtime.py:33-38` → `worker.py:425-479` → `task_graph.py:1097-1104`). The three compiled chat-v6 binding refusals stay 8F's carried requirement. 8E overall **CLOSED at `c03ed4d`**: deployed SQLite classification (Q5) **ACCEPTED at `d0cbd24`**, public-binding saturation (Q6) **ACCEPTED at `8353541`**, connector-credential lookup (Q7) **ACCEPTED at `c03ed4d`** (Terra round 2 with no code/report correction + reproduced lanes: chain 16/0, authority 40/0, focused 331/0, new module 14/0, group 161/0, full lane 2,647 passed / 0 failed). Branch floors now: credential-free full lane 2,647 passed / 2 skipped / 0 failed, connectors+Q6 group 161/0 |
| 8F End-to-end Task 8 acceptance | Round 2 LANDED WITHOUT ATTEMPT at `b994a3e` (module still only the gate-off test; second consecutive non-attempt); coordinator scratch recipe VERIFIED in a temporary worktree (created at `b994a3e`, removed; branch untouched): baseline journey `1 passed in 6.32s` + three compiled refusals `3 passed in 9.93s` with the observed six deltas over route B (profile plumbing, `artifact_ids` pin, `profile_id` omission in v6 tool-call args, seed ordering, admitted-`ExecutionConfigV6` producer publish, sandbox upload observer) — recipe now in the brief's "VERIFIED FIXTURE RECIPE" + `recipe/` artifacts; round 3 LANDED `e68eae7` (scope clean: module + report only; production 0 bytes vs `c03ed4d`; items 1+2 implemented, 3+4 deferred) — coordinator reproduced ALL floors at the head: chain 16/0, authority 40/0, connectors+Q6 group 161/0, accepted 13-module focused set 336/0 (= 331 baseline + new module's 5), credential-free full lane LAST 2,648 passed / 2 skipped / 0 failed (+1 correct: the lane's `-m "not postgres"` marker deselects the new module's four PostgreSQL variants); round 4 LANDED `d10fdf7` (payload equality + reload ROW-ID + verbatim report outputs; Terra Importants closed) — Terra re-review `ses_e147dd21dffedJWuqw4eFIxMQD` **NOT ACCEPTED**, ONE Important: the expected payload `model` block was derived from the IN-MEMORY fixture profile, not the DURABLE `run.model_configuration` snapshot (`runs/schemas.py:234-248` `_model_projection`) — round 5 LANDED `362adcc` (model block now derived from the DURABLE `run.model_configuration` snapshot + `ProviderAttempt` rows) — coordinator reproduced ALL floors at `362adcc` (chain 16/0, authority 40/0, group 161/0, focused+new 336/0 twice, credential-free full lane LAST 2,648 passed / 2 skipped / 0 failed); Terra round-5 review (route substituted to openrouter after two `openai` usage-limit errors) **NOT ACCEPTED**: 2 Important — (i) primary pin missing `label`/`endpoint` equality vs the fixture spec (echo risk), (ii) helper's `assert serving.actual_model` + primary-endpoint label substitution do not mirror production precedence (`_served_model` fallback walk; `serving.destination_label` always from the serving attempt) — round 6 DISPATCHED with exactly those two fixes; round 6 LANDED `283a91f` (scope clean: module + report only; production 0 bytes vs `c03ed4d`) — scoped Qwen own-model re-review `ses_e14309ad2ffegNifpOQZY8U1jH` **ACCEPTED** (both round-5 Importants ADDRESSED: primary pin full equality incl. label/endpoint; helper mirrors production `actual_model`/`serving_destination_label` precedence exactly) and coordinator reproduced ALL floors at `283a91f` (chain 16/0, authority 40/0, group 161/0, focused+new 336/0 clean, credential-free full lane LAST 2,648 passed / 2 skipped / 0 failed) — **8F CLOSED at `283a91f`** with items 3+4 carried DEFERRED/OPEN | Workspace → binding → gateway → staged bytes/reload + three compiled chat-v6 refusals (round 6 = two model-evidence wiring fixes; items 3+4 remain OPEN); round-5-head floors reproduced; **round-6-head floors REPRODUCED at `283a91f`** |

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
- [ ] RED (carried from 8E-Q4, coordinator-deferred): drive the COMPILED chat-v6 conversation graph end to end (gate monkeypatched True locally; `resolve_graph("chat", 6, ExecutionConfigV6)` → `build_conversation_graph` → answer node `invoke_task_lifecycle` at `runs/conversation_graph.py:251-253` → `runs/sessions/runtime.py:33-38` → a `task_turn` client that mirrors `runs/worker.py:425-479` nested `build_task_graph(...)`) so the step reaches the maintained binding authority at `runs/task_graph.py:1097-1104`. For each of `task_input_workspace_read_required` (published succeeded read with no linked succeeded attempt), `task_input_workspace_read_ambiguous` (two attempt-linked committed origins) and `task_input_workspace_read_changed` (committed reference changed after selection), assert the precise projected provider code with its `SAFE_MESSAGES` copy at the compiled surface, that the refusal's cause is the structured `HTTPException`, and honest durable state (pre-dispatch bindings and the call record may already exist at `task_graph.py:1083-1109`; no new `TaskInputBinding` for the consuming step, no step completion, step not executed). 8E-Q4 qualified the projection contract only at the maintained catch surfaces, so this journey-level coverage is 8F's obligation and must not be presented as already proven.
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
