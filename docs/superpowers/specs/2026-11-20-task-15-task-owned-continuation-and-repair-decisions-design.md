---
type: spec
summary: Task-owned continuation and repair decisions consumed atomically as explicit grants for the v6 planning agent (Planning V2 Task 15 design).
status: draft-awaiting-user-review
date: 2026-11-20
---

# Task 15 — Task-Owned Continuation and Repair Decisions (Design)

Scope of this document: the **design spec for parent Task 15** of the
[Planning V2 master plan](2026-11-13-planning-v2-conversation-continuity-and-python-repair.md)
("Consume task-owned continuation and repair decisions atomically"). It turns
the master plan's API section + Task 15 text into a reviewable design. It does
NOT implement anything; the implementation plan comes only after this spec is
approved.

## 1. Position and seams

**Dependencies:** Tasks 2, 12–14 (all CLOSED through blocker 4, and the
blocker-5 integration buffer is CLOSED at `94067d3`; credential-free lane
floor 2,740/2/0). Task 15 sits in blocker 6 and is the NEXT unit of work.

Task 15 **closes** the seam blocker 5 deliberately left OPEN and pinned without
stubbing: `runs/tasks/v6_state.py:156` refuses every non-initial repair cycle
with `cycle_grant_unavailable` ("grant authority is not implemented"). Grant
authority is exactly this task's deliverable: **explicit, independent,
task-owned grants consumed from a bound decision request**, never a widened
config default and never a client-supplied numeric allowance.

Task 15 does **not** qualify (stay open, owned downstream):

- graph handoff across the terminal boundary — Task 16 (`admit_task_successor`,
  `reconcile_session_resume`) resumes the successor run; Task 15 only records
  the authorized successor + intent.
- public API/UI projections (schema-2 payloads, `SessionSummaryV1`, events) —
  Tasks 17A/17B; Task 15 makes the durable state those payloads will read.
- service activation (`planning_v2_enabled` stays `False`, monkeypatch in
  tests only) — Task 18; browser/full-stack/live legs — Tasks 19/20.

## 2. Decision and proposal record

Per repository policy, decisions and proposals are separated. **A reply
approving this spec must cover every numbered item below.**

**D1 (DECISION — user-approved 2026-11-20):** Task 15 lands a NEW Alembic
revision `046_task_continuation_decisions.py` (revision `planning046`, parent
`planning045`), exactly the row the master plan's migration table reserves.
The long-carried "no new Alembic revision" pin applied to blocker 5 only;
D1 lifts it for blocker 6 onward, with the table's rule "re-number only new
files if the base moves".

**P1 (PROPOSAL — 046 encoding):** Additive-only migration: nullable
`schema_version` discriminator (server default `1`) on the existing
`task_decisions` and `task_decision_commands` tables (so legacy v5 rows
serialize byte-identically and legacy run-scoped constraints stay intact),
plus NEW tables/records for the v6 additions:
`TaskGrantRecord` (grant ledger), origin→resuming-run association (nullable
`resuming_run_id` on the v6 decision record), successor-intent uniqueness,
and the task-level open-request uniqueness for v6 (`unique … where state='open'
AND schema_version=2` over `task_id`) alongside the preserved run-scoped
`uq_task_decisions_open_run`. CHECK widenings are version-conditional so
legacy attempt 1–3 semantics are untouched. Downgrade refuses when it would
discard v6 decision/grant data. Fresh install + populated upgrade from
`inbox038` exercised on SQLite and real PG (the 5B env-only lane pattern).

**P2 (PROPOSAL — grant ledger shape):** One `TaskGrantRecord` per explicit
grant: `grant_id`, `task_id`, `origin_run_id`, `decision_id` (FK), `kind ∈
{execution_continuation, repair_cycle}`, `cycle_ordinal` (repair grants pin
the cycle they unlock; continue grants pin `cycle_ordinal = NULL`), the
pinned per-dimension increments at minting time, `allowance_revision` after
the grant, and a `consumed` state (open → consumed exactly once). Grants
carry exact numbers; **no client field can request an arbitrary allowance**
— the increment is derived server-side from the task's pinned base (§5).

**P3 (PROPOSAL — cycle unlock rule):** `validate_attempt_cycle` keeps its
shape and stays the single authority: cycle ≥ 2 is admitted only when
`grant_id` names an unconsumed `TaskGrantRecord` for THIS task and THIS cycle
ordinal; the first attempt of that cycle consumes the grant. The initial
cycle still rejects any `grant_id` ("fabricated grant reference" refusal
unchanged). With no grant, `cycle_grant_unavailable` remains — so blocker 5's
pinned test leg `validate_attempt_cycle(1, 2, 3, None)` stays green.

**P4 (PROPOSAL — uncertainty guard):** Applying a decision to a task whose
lane has an UNSETTLED dispatch (5A's reconciliation state) refuses with a
dedicated internal code (HTTP 409): a grant may not paper over uncertainty;
reconciliation comes first. This extends 5A's "uncertainty before authority"
composition.

**P5 (PROPOSAL — successor creation boundary):** A grant-bearing action
(`continue_execution`, `authorize_repair_cycle`, `continue_and_repair`)
creates the resuming `Run` + dispatch/outbox intent in the SAME transaction,
through the maintained Task 12 outbox machinery, and records the origin→
resuming association with successor-intent uniqueness (at most one recorded
successor per task/decision). Task 16's doors then validate/resume it without
recreating or reopening the origin. `provide_guidance` and `stop_task` create
neither run nor grant (counts 0).

**P6 (PROPOSAL — hard-cap rule):** A grant is refused (409, reason names the
dimension) when its pinned increment would push any effective allowance past
a pinned hard cap. **Grants disable rather than reset**: consumed usage,
reservations and counters never move backwards on grant or expiry.

**P7 (PROPOSAL — expiry mechanics):** Expiry is evaluated lazily on apply/
reconcile (`now > expires_at`), default **24 h** at request creation. Expiry
closes the request (`open → expired`) and the task's waiting disposition —
never conversation/session identity, never persisted evidence. A command that
already committed remains replayable after expiry (replay returns the
committed result, cannot grant again); a NEW command against an expired
unresolved request refuses 410.

## 3. Contract surface (fixed by the master plan — define once, import)

Owned by `runs/tasks/v6_contracts.py` (frozen, strict; UUIDs parse
explicitly at the HTTP boundary only):

- `TaskDecisionCommandV2`: `schema_version=2`, `client_request_id`,
  `request_id`, `session_id`, `epoch`, `task_id`, `originating_run_id`,
  `plan_revision`, `expected_digest`, `allowance_revision`, `action`,
  optional `answer`.
- Actions: the existing `confirm|reject|answer|resume_configuration|abort|repeat_step|continue_next`
  keep their v5 meaning at the task level; NEW v6 actions
  `continue_execution|authorize_repair_cycle|continue_and_repair|stop_task|provide_guidance`.
  Only `answer` and `provide_guidance` carry text (bounded).
- Request kinds (new): `execution_continuation|repair_cycle|combined_continuation`;
  other v6 request kinds keep existing meaning. The request digest
  (`expected_digest`) covers session/epoch/task/origin, revision, evidence
  refs, usage/reservations, the limiting dimensions, the proposed EXACT
  grants, hard caps and expiry.
- `TaskDecisionRequestV2`: the durable request projection (open/expired/
  consumed state, kind, origin, digest, `expires_at`).
- `TaskDecisionResultV2`: `schema_version=2`, `request_id`, `task_id`,
  `originating_run_id`, nullable `resuming_run_id`, nullable `grant_id`
  (single field per the plan; for `continue_and_repair` it names the
  continuation grant and the repair grant is read from the grant ledger via
  the task record — PROPOSAL within P2), `allowance_revision`,
  and `task: TaskSummaryV2` (already owned by `v6_projections.py`).

Server interface (both named in the master plan, one place):

```python
apply_task_decision_v2(db, *, principal_id, task_id, command, now) -> TaskDecisionResultV2
prepare_continuation_request(db, *, task_id, originating_run_id, kind, now) -> TaskDecisionRequestV2
```

`prepare_continuation_request` reads retained usage/evidence and allocates
**at most one current (open) request** per task — idempotent, consuming no
generation. **Caller commits** (lane owns the commit boundary).

Route: keep `POST /api/runs/{run_id}/task-decisions` + schema-1 responses
byte-for-byte for legacy v5; add `POST /api/tasks/{task_id}/decisions` for
v6, URL and principal must match every persisted binding. Refusal mapping:
404 foreign scope · 409 stale/conflicting/superseded/incompatible decision
(incl. P4 uncertainty, P6 hard cap, digest/revision conflicts, changed plan,
archive/cancel) · 410 expired request · 422 malformed payload.

## 4. Atomic consumption

`apply_task_decision_v2` does, in ONE transaction (caller commits):

1. Validate everything (§6 checklist) against durable rows.
2. Consume the open request (`open → consumed`) — or mint it for a
   grant-bearing action when none is open yet (one open at a time is
   guaranteed by the P1 uniqueness).
3. Mint grant(s) (P2): pinned increments derived from the task's pinned base;
   bump `allowance_revision`/count — never touching `usage`/`consumed`.
4. Task transition: waiting-with-request → continued/repaired/stopped
   disposition per action; expiry semantics per P7.
5. Command→result record (extends the existing `TaskDecisionCommandRecord`
   idempotency ledger with `schema_version=2` rows).
6. Successor intent + dispatch/outbox via the maintained Task 12 machinery
   (P5). Nothing dispatches on validation failure — the whole transaction
   rolls back.

`continue_execution` grants linear allowance growth ONLY
(`test_general_continue_does_not_grant_repairs`: an exhausted cycle stays
exhausted without a repair grant). `authorize_repair_cycle` grants the cycle
only. `continue_and_repair` consumes ONE `combined_continuation` request and
mints TWO explicit grants (`test_combined_request_displays_and_grants_both`).

## 5. Grant arithmetic (fixed by RED)

Task base allowances (`TaskBaseAllowance`): `model_turns=128`,
`generation_attempts=256`. Each `execution_continuation` grant adds exactly
ONE base increment per granting dimension:

- turns (model_turns): `128 → 256 → 384` after successive grants
- generations (generation_attempts): `256 → 512 → 768`
- usage (`consumed`/`usage`) UNCHANGED by grants — grants raise the pinned
  ceiling; they never refund or reset accounting (P6).

Growth is linear and deterministic from the pinned base; no compound
doubling, no per-request numeric input.

## 6. Validation checklist (each a distinct refusal in tests)

actor/principal ↔ persisted binding (foreign scope → 404) · URL/body
`task_id` agreement · `session_id`+`epoch` match the persisted session
identity · `originating_run_id` matches the request's origin ·
`plan_revision` == current task plan revision (changed plan → 409) ·
`allowance_revision` == current (stale → 409) ·
`expected_digest` == stored request digest (covers evidence refs: changed
published evidence after opening → digest moved → 409, "stale evidence
dispatches nothing") · request kind ↔ action compatibility (P-set above) ·
uncertainty guard (P4) · hard caps (P6) · expiry (P7) · text bounds on
`answer`/`provide_guidance` (422).

## 7. Idempotency and replay

- Retry with the SAME `client_request_id` (or a different client id replaying
  the same consumed `request_id` + command payload) → the ONE committed
  grant/result is returned; the request is not consumed twice
  (extends the existing `uq_task_decision_commands_run_client_request`
  discipline to the v6 task-level form).
- Same ids, DIFFERENT payload → 409 conflict (checked against the ORIGINAL
  committed command/result).
- A resolved command stays replayable after expiry but cannot grant again.

## 8. Interplay with maintained doors (no weakening)

- `validate_attempt_cycle` stays the single cycle authority (P3);
  `cycle_grant_invalid` for a fabricated initial-cycle grant stays.
- Allowance admission (`assess_work_admission`, reservations,
  charge/settle) untouched; grants only enter through
  `AllowanceSnapshot.base/effective` + revision.
- The 5C **ceiling-binding observation stays**: per-run `LoopLimits.max_tool_calls=2`
  still binds before any cycle grant; grants extend the cross-run dimension,
  never one run's tool allowance (no new stop kinds, no `RETRYABLE_ERROR_CODES`
  changes).
- 5A's uncertainty consumer stays first in line (P4 orders it before grants).
- v5 decision modules (`decisions.py`, schema-1 route) untouched byte-for-byte.
- Feature gate `config.py:33 planning_v2_enabled=False` and `:34` untouched —
  lane monkeypatch only, as in every prior unit.

## 9. Tests

Module `apps/api/tests/test_task_decisions_v6.py` (credential-free; every
pytest keeps `--ignore=tests/integration/test_tool_admission_postgres.py`).

RED (exact names from the plan): `test_continue_limits_grow_linearly` ·
`test_general_continue_does_not_grant_repairs` ·
`test_combined_request_displays_and_grants_both` ·
`test_guidance_alone_creates_no_run_or_grant`.

GREEN checklist (plan step 4, verbatim intent): duplicate IDs and different
client IDs for the same consumed request return one grant; changed payload
conflicts; wrong actor / expired unresolved request / narrowed hard cap /
archive / cancel / changed plan / stale evidence dispatch nothing;
previously committed command replayable after expiry; hard caps disable
grants rather than reset counters.

Guard set at GREEN: the new module + Task 12 allowance modules, Task 13/14
verification/repair modules, blocker-5 integration journeys
(`test_planning_v2_integration_journeys.py` — its J11 `cycle_grant_unavailable`
pin must STAY green because that leg grants nothing), and the lane floor
2,740/2/0 may only move up by the new tests.

PG evidence for the 046 fresh-install/populated-upgrade leg follows the 5B
pattern: `TEST_POSTGRES_URL` built into the process environment ONLY
(container `openship-sdd-pg`, password read at runtime, never written).

## 10. Commit discipline

ONE commit, subject exactly `feat: authorize explicit task continuation
grants` (plan step 5); explicit paths on add/commit; rayloc staged scan must
pass.

## 11. Honest gaps this design leaves open (do not silently close)

- Graph-side resume across the terminal run (Task 16) — successor only
  recorded here.
- Public display of grants/pending decision (Task 17A) — durable state only.
- Successor budget policy beyond the granted increments (hard caps pinned,
  but per-successor base re-pinning is Task 16/18 material).
- Whether `stop_task` feeds the 5A parked/wait reconciliation (the carried
  observation that a wait-parked v6 turn reports `v6_dispatch_reconciliation
  is None`) — P4 orders uncertainty before grants; the park-path disposition
  itself stays Task 15's test to pin, not this spec to decide.
