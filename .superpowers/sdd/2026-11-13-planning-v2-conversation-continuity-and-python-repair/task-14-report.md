# Task 14 — repair-loop assessment

**Status: BLOCKED; no runtime code added.** There is no useful isolated
repair-loop behavior that can be implemented safely from base `951b82f` without
assuming authority, accounting, or publication guarantees that the prerequisite
tasks do not provide. Task 14 remains open, and v6 remains disabled.

## Assessment

The brief's `select_repair` and `failure_fingerprint` are not independent
utilities: they consume an authorized source version, an authoritative settled
failure report, verified criteria/evidence, and an allowance admission pinned
to the current cycle. Their result controls a new source generation and a
redispatch on the same logical step. None of these inputs can currently be
trusted end-to-end:

- Task 7's stage reconciliation/publication helpers lack qualified production
  integration and recovery. A repair decision cannot safely infer whether an
  operation or report was durably committed.
- Task 8's task input binding has no production caller; graph-6 admission and
  tool dispatch are absent, and binding/dispatch authorization remains
  unresolved. Its durable complete artifact reference and current-plan/step
  checks are not qualified.
- Task 9's report boundary has a reviewed Rayloc component, but no maintained
  production typed-report consumer. Completion certainty and diagnostic
  availability therefore are not authoritative inputs to a repair decision.
- Task 10's source-lineage foundation does not qualify production capture,
  attempt-pointer wiring, storage-failure retry/reconciliation, or the full
  allocation race matrix. A source change cannot be safely selected or counted
  as a correction for the same step.
- Task 11's schema-1 codec is not a durable publisher. Identity/evidence
  provenance, safe logging, atomic publication, replay, and projections remain
  open; decoding a report does not authorize it.
- Task 12's active-time helper must not be wired: review found a critical
  SQLite Core-savepoint case that can outlive caller rollback. In addition,
  production monotonic-clock semantics, crash charging/recovery, allowance
  lifecycle wiring, and continuation grants are unresolved. Consequently an
  allowance snapshot cannot safely bound automatic attempts.
- Task 13's pure evaluator accepts caller-supplied bytes and explicitly does
  not establish authorization, provenance, or completion gating. Its
  `CriterionResult` cannot yet settle a repairable failure.

Implementing only a fingerprint, disposition selector, graph edge, or type
would either create an unused stub or make an untrusted decision look
authoritative. Implementing the requested integrated fixture would require
mocking precisely the maintained client, gateway, publication, authorization,
and accounting boundaries whose real integration is the acceptance criterion.
No such code or tests were added. No existing v1–v5 behavior was changed.

## Next actionable dependency

Close Task 12's SQLite physical-transaction problem first, without weakening
failure behavior or wiring the current helper. Reproduce the caller Core-level
savepoint/outer-rollback case and either implement and independently verify a
transaction-safe design across the supported SQLite call patterns, or make
allowance admission explicitly unsupported on SQLite before any mutation.
Then independently design/qualify monotonic runtime accounting, bounded crash
charging/recovery, and persisted grants before integrating allowance admission
into execution. This is the immediate blocker because every automatic repair
must be bounded by trusted accounting.

After that, close the authorization and source-capture/retry paths (Tasks 8 and
10), connect and qualify typed report capture and durable publication/replay
(Tasks 9 and 11), and add an authorized evidence resolver plus dependency and
completion gate (Task 13). Task 7 publication reconciliation must participate
in that maintained path. Only then can Task 14 implement the fixed graph loop
and exercise it through actual maintained boundaries. Do not enable v6 before
those independent gates and Task 14 acceptance pass.

## Evidence consulted

- Task 14 brief: `.superpowers/sdd/2026-11-13-planning-v2-conversation-continuity-and-python-repair/task-14-brief.md`
  requires an actual client/gateway/publication loop, three-attempt bound,
  same-step repair, and no-progress stop.
- `progress.md` lines 223–224: Task 12 review identifies the unresolved
  caller Core-level SQLite savepoint bypass and explicitly rules out wiring the
  helper; monotonic clock, crash charging, grants, and production accounting
  remain open.
- `progress.md` lines 176–179 and Task 8 report: admission/authorization,
  current-plan binding, complete durable references, and workspace-to-dispatch
  integration remain unresolved; v6 is gated off.
- `progress.md` lines 194–195 and Task 9 review: Rayloc fixes are reviewed, but
  production typed-report consumption remains open.
- `progress.md` lines 208–209 and Task 10 report: source lineage remains open
  for production capture concurrency, storage retry/reconciliation, attempt
  pointer wiring, and v6 integration.
- `progress.md` lines 228–236 and Task 11 report: codec review is clear, but
  durable publication/replay, identity/reference authorization, redaction
  provenance, and safe integration logging remain open.
- Task 13 report: evaluator does not authorize evidence or gate task/step
  completion; semantic/date/numeric/CSV checks and dependency verification are
  unresolved.

## Scope and verification

- Runtime changes: none.
- Tests run: none; no isolated test would demonstrate the required maintained
  boundaries without introducing a speculative stub.
- Feature gate: unchanged/off. No live or paid calls, production database use,
  deployment, push, or merge occurred.
