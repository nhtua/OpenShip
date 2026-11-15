# Agent V6 — Reuse V5 Scope Addendum

**Type:** Design clarification
**Summary:** Reuse v5 planning/execution/verification; add continuity, diagnostic repair, and output satisfaction assessment.
**Date:** 2026-11-14
**Status:** User direction recorded, including no backward-compatibility requirement; integration design and run-lifecycle clarification pending review.

## Binding user direction

The user clarified that v6 must retain v5's planning, execution, and validation
ability rather than introduce a replacement planning/validation subsystem.
V6 adds conversation continuity, actionable Python sandbox diagnostics and
repair, and an output-reading assessment of whether the result satisfies the
request. Existing verification need not be perfect to reuse it.

This supersedes the controller's proposal that implementing a separate v6
plan-validation lifecycle is a prerequisite. Version/session/task adaptation
is still required where current functions explicitly accept only graph 5;
that is integration of existing behavior, not a new planner or authority engine.

**Further user clarification:** There are no deployed users or prior-version
compatibility commitments. Target one working current implementation. Existing
functions, interfaces, schemas, decoders and tests may be replaced or rewritten
to implement the new plan. Do not preserve parallel v1–v5 execution paths,
historical serialization behavior, or adapters solely for backward compatibility.
This direction supersedes conflicting legacy-preservation requirements in the
parent spec and plan. It does not authorize discarding unrelated work, deleting
databases, or weakening current authorization, evidence integrity or repair bounds.

## Existing behavior to reuse

- `runs/task_graph.py`: task planning, execution, verification and recovery flow.
- `runs/tasks/inference.py`: `_plan_of` rebuilds capability/profile references
  against the admitted snapshot; `plan_task` runs planning inference.
- `runs/tasks/state.py`: durable plan revisions and task progress.
- `runs/tasks/verification.py`: committed-operation and stored-artifact checks.
- `execution/gateway.py` and `execution/publication.py`: tool execution,
  single-dispatch bookkeeping, publication, reload and replay.
- `sandboxes/sessions.py`: compatible sandbox reuse by project/conversation.
  Creation requests 1,800 seconds; actual expiry is provider-owned.

Keep working algorithms and useful existing boundaries, not old-version
behavior for its own sake. Refactor the current task flow directly for the new
conversation/session/task context. Remove obsolete version gates and redundant
paths when their replacements are verified. Replay, authorization and bounded
execution must work for the new implementation; historical-version replay is
not an acceptance requirement. Do not merely remove a gate while leaving its
old run-scoped assumptions unfixed.

## Additions, not replacements

1. Attach the existing task flow to the persistent conversation context.
2. Carry exact earlier artifact references to current task steps and sandbox
   input staging; recheck current scope, bytes and permission at dispatch.
3. Select the existing client's typed diagnostic mode for the v6 integration.
   Preserve known exit/source/diagnostic facts through the existing gateway and
   publication path, including failed operations, instead of replacing a known
   Python exception with a generic infrastructure failure.
4. Add a post-output satisfaction assessment using the user's request,
   declared goal, actual accessible output and recorded execution evidence.
   Persist its verdict and concise rationale/evidence references. This is not
   a request to expose hidden model chain-of-thought. A successful exit or a
   self-reported success is not by itself a satisfaction verdict. Missing or
   unreadable output remains unverified; failed satisfaction can enter the
   bounded repair path. Reuse the existing model runner and backend evidence
   checks; do not require a universal deterministic validator framework first.
5. Preserve bounded repair attempts, explicit continuation authority and
   accounting. Explain the accounting problem, consequences and options to
   the user before starting its redesign.

## Sandbox lifetime versus durable evidence

The existing sandbox pointer answers which compatible live environment this
conversation can reuse. It does not retain every process failure, source
revision and verification result in the operation/transcript/artifact ledger.
The latter evidence must remain readable after sandbox expiry, page reload or
worker restart. Integrate that behavior into the current gateway; do not add
another gateway, scheduler or sandbox service.

## Run-lifecycle clarification

Resolved by ruling on 2026-11-14: one persistent conversation session over
bounded runs. Task authority belongs to task membership (task record plus run
membership), not to one long-lived `Run` record. This matches the approved
parent design (session epoch, fence, successor admission) and does not authorize
terminal-run reopening, run-record migration, or successor-policy deletion.
Task 8A proceeds on that basis; artifact authority is independent of any single
run record.

## Acceptance

- The integration exercises the existing planner/executor/backend verifier,
  not a replacement subsystem or manually fabricated validated plan rows.
- The additional satisfaction assessment reads actual output and persists an
  evidence-backed result with an honest unreadable/unsupported outcome.
- Task 8 has a complete executable sub-plan and tracked acceptance criteria.
- Failed Python evidence travels through the existing maintained code path
  and can be reloaded without a live sandbox.
- Existing sandbox reuse and provider-owned expiry semantics remain intact.
- V6 activation, paid/live calls, pushes, merges and production migration
  continue to require separate authorization.
