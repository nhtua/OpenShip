# Task 12 report — fix round 1

## Delivered

- Kept migration `planning043` after `planning042`; expanded its allowance ledger with run-scoped reservation identity and fenced active-interval ownership.
- Replaced the fixed-name database fixture with a UUID-named schema inside the supplied disposable database. It creates the schema only with plain `CREATE SCHEMA`, tracks successful creation, and drops only that owned schema. It never creates or drops a database.
- The PostgreSQL test asserts migrations run in the owned schema, the pre-existing `public.alembic_version` and public allowance-table identities are unchanged, and the owned schema is absent after cleanup. A unit test checks unique names and refuses cleanup when ownership was not established.
- Added database-wall-clock lease revalidation after run → job → allowance locking, refreshing locked ORM state, and tests for lease expiry while waiting, stale allowance identity maps, cancellation, and takeover.
- Split task, episode, and hard ceilings. Episode use is scoped to the run; task limits use `base × count`, with integer/database bounds and hard blockers evaluated first. Durable reservation and active-clock paths fail closed unless `count == 1`; continuation grant approval is not integrated.
- Made active intervals database-clock based where supported, monotonic against the higher persisted/consumed watermark, millisecond-ceiling rounded, and non-clearing on backwards time. A new fence conservatively charges an abandoned interval through its pinned deadline once before opening another.

## RED → GREEN evidence

- Allowance RED:
  `uv run pytest -q tests/test_task_allowances_v6.py`
  — **6 failed, 10 passed**. Failures reproduced missing episode snapshot fields, ignored continuation multiplier/count bounds, and blocker behavior.
- Active-time RED:
  `uv run pytest -q tests/test_task_active_time_v6.py`
  — collection failed because `elapsed_active_ms` was absent.
- Lease-expiry RED, using the authorized disposable PostgreSQL URL and the schema-isolated fixture:
  `TEST_POSTGRES_URL=<authorized-disposable-postgres-url> uv run pytest -q tests/integration/test_task_allowances_postgres.py::test_expired_lease_after_allowance_lock_wait_is_rejected`
  — failed because the expired reservation was admitted.
- Stale-row RED:
  `TEST_POSTGRES_URL=<authorized-disposable-postgres-url> uv run pytest -q tests/integration/test_task_allowances_postgres.py::test_preloaded_allowance_row_is_refreshed_after_other_session_commits`
  — failed because the expected exhaustion refusal did not occur.
- Final focused GREEN:
  `TEST_POSTGRES_URL=<authorized-disposable-postgres-url> uv run pytest -q tests/test_task_allowances_v6.py tests/test_task_active_time_v6.py tests/integration/test_task_allowances_postgres.py`
  — **39 passed**, including isolated migration/cleanup, concurrent allowance-row initialization and reservation, cross-run charging, replay, two-connection lease expiry/cancel/takeover, stale ORM refresh, episode/task/hard boundaries, and persisted active-time recovery.
- Focused regression GREEN:
  `TEST_POSTGRES_URL=<authorized-disposable-postgres-url> uv run pytest -q tests/test_task_allowances_v6.py tests/test_task_active_time_v6.py tests/integration/test_task_allowances_postgres.py tests/test_task_state.py tests/test_task_v6_contracts.py tests/test_session_admission.py tests/test_tool_run_commands.py tests/test_run_transcript.py`
  — **125 passed**, one existing SQLAlchemy deprecation warning.
- Ruff on changed Python files and `git diff --check` — **passed**.
- Normal pre-commit hooks passed for the code commit (API Ruff, API unit lane, and staged secret scan; unrelated frontend hooks reported no matching files).
- No all-lanes/full-stack run was made in this round. The prior report records the earlier all-lanes attempt timing out with failures/errors before completion; this round does not claim it passed.
- No provider, live, paid, or external service calls were made.

## Remaining gates and limitations

This remains a safe foundation, not production end-to-end admission. Tasks 8–10, provider/tool dispatch wiring, budget/runner integration, and typed report/source integration remain open. V6 remains disabled.

Continuation approval/grant persistence is absent. Although the evaluator supports a validated multiplier for approved-count snapshots, persisted reservation and clock entry points reject any count other than one; no allowance is silently granted. Logical step uniqueness across plan revisions, charge-key derivation from stable stage/operation identity, physical generation/model-turn settlement, actual usage settlement/projection, and report/source integration remain open.

Abandoned active intervals are conservatively recovered on the next fenced `open_active_interval`; recovery/reconciliation hooks and terminal-run charging are not wired. The active helpers are not connected to production start/wait/stop paths. The previous full suite is not claimed; no all-lanes run was performed here.

## Commits

- Prior foundation: `8930c5e339060f932c7b44e1928059cfb43f23bc`
- Prior row-init race fix: `dac1127abc85b9ec305f3fb41fc84ad515f1d022`
- Fix-round code: `3f7c0d4d2819aa032d5981784115d858655de350`
- Fix-round report: recorded in the following documentation commit.

## Fix round 2 — additional safety review

- Added the successor `planning044` compatibility migration for databases
  that applied the earlier `planning043` shape. It preserves populated allowance
  counters, but refuses to infer owners for legacy open intervals or
  reservations; it performs refusal checks before schema mutation and guards
  reversal while new ownership-bearing rows exist. Continuation
  reservation work moves to `planning045`.
- Active-clock ownership checks now query the recorded run/fence lease using
  the database clock while holding the serialized allowance row, then use a
  PostgreSQL NOWAIT row lock on the recorded owner run/job so a claim transition
  cannot race recovery (lock contention fails closed rather than deadlocking).
  Two concurrently valid runs race to open an interval; only one succeeds, and
  a live owner cannot be displaced. Same-run fence takeover remains recoverable.
  Already-expired pinned episode deadlines are rejected before the row is
  changed. The PostgreSQL fixture now uses a schema-only search path so missing
  local relations cannot fall through into `public`.
- Rollback review found no safe way to infer a backward wall-clock adjustment
  that occurs and recovers between persisted endpoint observations. A focused
  behavioral test demonstrates the indistinguishable timestamp pair. Active
  clock helpers remain experimental and unintegrated; production active-time
  admission is not safe or enabled until a monotonic runtime source and bounded
  crash contract exist. A crash is conservatively charged through its stored
  deadline on the next valid fenced open, but this does not solve wall-clock
  rollback.
- RED evidence: concurrent live-run ownership, already-expired episode deadline,
  and schema search-path checks failed before their corresponding fixes:
  `TEST_POSTGRES_URL=<authorized-disposable-postgres-url> uv run pytest -q
  tests/integration/test_task_allowances_postgres.py::test_second_live_run_cannot_steal_task_active_interval
  tests/integration/test_task_allowances_postgres.py::test_expired_episode_deadline_does_not_persist_active_interval
  tests/integration/test_task_allowances_postgres.py::test_missing_local_relation_never_falls_through_to_public`
  — **3 failed** (the expected unsafe behaviors were observed).
- Migration RED → GREEN: the legacy-shape SQLite migration tests first exposed a
  test-fixture JSON bind issue, then SQLite's constraint-alter limitation; after
  corrections, `uv run pytest -q
  tests/test_task_state.py::test_planning044_upgrades_populated_legacy_allowance_without_data_loss
  tests/test_task_state.py::test_planning044_refuses_unknown_legacy_provenance_without_mutation`
  — **3 passed** (populated preservation and both refusal policies).
- PostgreSQL migration GREEN:
  `TEST_POSTGRES_URL=<authorized-disposable-postgres-url> uv run pytest -q
  tests/integration/test_task_allowances_postgres.py` — **17 passed**, including
  populated planning043-to-044 upgrade inside a unique owned schema, concurrent
  two-run clock ownership, same-run takeover, post-lock lease revalidation,
  deadline expiry refusal, and schema-only search-path isolation.
- Guarded reversal GREEN: `uv run pytest -q
  tests/test_task_state.py::test_planning044_downgrade_restores_legacy_shape_without_losing_counters`
  — **1 passed**. The migration records which fields it introduced and refuses
  reversal when new run-scoped reservations or fenced intervals would lose
  ownership information.
- Round-two regression GREEN:
  `TEST_POSTGRES_URL=<authorized-disposable-postgres-url> uv run pytest -q
  tests/test_task_allowances_v6.py tests/test_task_active_time_v6.py
  tests/integration/test_task_allowances_postgres.py tests/test_task_state.py
  tests/test_task_v6_contracts.py tests/test_session_admission.py
  tests/test_tool_run_commands.py tests/test_run_transcript.py`
  — **135 passed**, one existing SQLAlchemy deprecation warning.
- `uv run ruff check` on all changed Python files and `git diff --check` —
  **passed**. No full all-lanes run was made; no production or end-to-end
  admission claim is made.

## Fix round 3 — caller-caught expiry and migration lineage

- Wrapped active interval opening in a savepoint. If the caller catches an
  expired-deadline refusal and commits its outer transaction, a newly initialized
  allowance row is rolled back; an existing allowance row remains byte/value
  unchanged. The deadline is set from PostgreSQL `clock_timestamp()` in the
  behavioral test.
- PostgreSQL owned-schema migration coverage now proves planning044 downgrade
  refuses populated run-scoped reservations and fenced intervals without
  deleting data, then safely reverses the migration after those ownership rows
  are explicitly resolved.
- Reconciled the main plan and Task 12 brief: continuation decisions now use
  planning045 after planning044. Task 12 remains open; active-time helpers remain
  experimental/unwired, wall-clock rollback remains unresolved, and v6 remains
  disabled.
- RED: `TEST_POSTGRES_URL=<authorized-disposable-postgres-url> uv run pytest -q
  tests/integration/test_task_allowances_postgres.py::test_expired_episode_deadline_catch_and_commit_does_not_mutate_allowance`
  — **1 failed, 1 passed**; missing allowance initialization survived the
  caught refusal and caller commit.
- GREEN: the same command — **2 passed**. PostgreSQL migration and full focused
  regression results:
  `TEST_POSTGRES_URL=<authorized-disposable-postgres-url> uv run pytest -q
  tests/integration/test_task_allowances_postgres.py` — **18 passed**, including
  PostgreSQL-clock expiry with caller commit and owned-schema downgrade refusals
  for both reservations and fenced intervals, with data retained.
  `TEST_POSTGRES_URL=<authorized-disposable-postgres-url> uv run pytest -q
  tests/test_task_allowances_v6.py tests/test_task_active_time_v6.py
  tests/integration/test_task_allowances_postgres.py tests/test_task_state.py
  tests/test_task_v6_contracts.py tests/test_session_admission.py
  tests/test_tool_run_commands.py tests/test_run_transcript.py`
  — **136 passed**, one existing SQLAlchemy deprecation warning. Ruff and
  `git diff --check` passed. Task 12 remains open; no monotonic-clock guarantee,
  production wiring, or v6 enablement is claimed.

## Fix round 4 — SQLite savepoint transaction boundary

- Reproduced the reported SQLite behavior with `open_active_interval` against
  the configured SQLite test engine: with no pending writes, a successful open
  followed by caller rollback previously left the newly initialized allowance
  row persisted. The test first failed on that observable database mutation.
- SQLite may not physically begin a transaction for preceding SELECT statements.
  In that mode the first SAVEPOINT is top-level and releasing it commits the
  allowance changes. `open_active_interval` now starts a physical SQLite
  transaction before creating its nested transaction, while leaving PostgreSQL's
  savepoint and locking path unchanged. SQLAlchemy's normal pre-savepoint flush
  remains inside the caller transaction.
- RED: `uv run pytest -q
  tests/test_task_active_time_v6.py::test_sqlite_open_interval_remains_inside_caller_rollback`
  — **1 failed** because a fresh session observed the allowance row after the
  caller rollback.
- GREEN: the same command — **1 passed**.
- Regression lane:
  `TEST_POSTGRES_URL=<authorized-disposable-postgres-url> uv run pytest -q
  tests/test_task_allowances_v6.py
  tests/test_task_active_time_v6.py
  tests/integration/test_task_allowances_postgres.py tests/test_task_state.py
  tests/test_task_v6_contracts.py tests/test_session_admission.py
  tests/test_tool_run_commands.py tests/test_run_transcript.py`
  — **137 passed**, one existing SQLAlchemy deprecation warning.
- Added actual configured-SQLite session tests for caught expired-deadline
  refusal followed by caller commit, parameterized over absent and existing
  allowance rows. A fresh session verifies that allowance state is absent or
  unchanged while unrelated pending ORM work (flushed by `begin_nested`) is
  preserved by the caller commit.
- Added successful-open outer-rollback tests with and without unrelated pending
  ORM work. Fresh sessions verify the allowance insert and unrelated pending
  object are both rolled back. These checks exercise a real SQLite connection
  and inspect persisted outcomes from independent sessions.
- Expanded RED: with the SQLite physical-BEGIN guard removed,
  `uv run pytest -q tests/test_task_active_time_v6.py::test_sqlite_open_interval_remains_inside_caller_rollback tests/test_task_active_time_v6.py::test_sqlite_successful_open_rollback_with_or_without_pending_work tests/test_task_active_time_v6.py::test_sqlite_expired_refusal_caught_and_committed_preserves_pending_work`
  — **2 failed, 3 passed**. The rollback cases observed committed allowance
  rows; both caught-refusal cases and pending-work behavior already passed.
- Final SQLite/GREEN:
  `uv run pytest -q tests/test_task_active_time_v6.py` — **9 passed**, one
  existing SQLAlchemy deprecation warning.
- Full scoped regression:
  `TEST_POSTGRES_URL=<authorized-disposable-postgres-url> uv run pytest -q
  tests/test_task_allowances_v6.py
  tests/test_task_active_time_v6.py
  tests/integration/test_task_allowances_postgres.py tests/test_task_state.py
  tests/test_task_v6_contracts.py tests/test_session_admission.py
  tests/test_tool_run_commands.py tests/test_run_transcript.py`
  — **141 passed**, one existing SQLAlchemy deprecation warning. Ruff and
  `git diff --check` passed.
- No monotonic-clock guarantee, grants, production lifecycle integration, or
  v6 enablement is claimed. Task 9's separate unstaged report edit is preserved.

## Fix round 5 — reject caller-owned SQLite savepoints

- Reproduced the nested-caller case against the configured SQLite SQLAlchemy
  session: entering `db.begin_nested()` emits a first SAVEPOINT, making the
  DBAPI `in_transaction` flag true despite there being no physical outer
  `BEGIN`. The round-4 guard therefore skipped its `BEGIN`; releasing the
  caller savepoint could commit interval writes before a later outer rollback.
- SQLite's exposed DBAPI transaction flag does not distinguish a top-level
  SAVEPOINT from an explicit physical `BEGIN` with a nested savepoint. The
  helper now fails closed before its own savepoint or any admission mutation
  whenever SQLite reports an active caller-owned nested Session transaction.
  This intentionally also rejects the physical-outer-plus-nested case; safe
  support cannot be established with the available transaction state. The
  SQLite path without caller nesting is unchanged, and PostgreSQL code/path is
  unchanged.
- RED:
  `uv run pytest -q tests/test_task_active_time_v6.py::test_sqlite_caller_nested_savepoint_fails_closed_without_mutation tests/test_task_active_time_v6.py::test_sqlite_caller_nested_savepoint_refusal_can_be_caught_and_committed tests/test_task_active_time_v6.py::test_sqlite_preexisting_physical_transaction_nested_call_fails_closed`
  — **4 failed**, each because the expected early refusal did not occur.
- GREEN: same command — **4 passed**. Tests exercise caller nested savepoints
  with/without pending work, caller-caught refusal followed by commit, and a
  pre-existing physical transaction plus nested savepoint. Independent sessions
  verify no allowance mutation; caller pending work is rolled back or committed
  only according to the caller's own transaction decision.
- Full scoped regression:
  `TEST_POSTGRES_URL=<authorized-disposable-postgres-url> uv run pytest -q
  tests/test_task_allowances_v6.py tests/test_task_active_time_v6.py
  tests/integration/test_task_allowances_postgres.py tests/test_task_state.py
  tests/test_task_v6_contracts.py tests/test_session_admission.py
  tests/test_tool_run_commands.py tests/test_run_transcript.py`
  — **145 passed**, one existing SQLAlchemy deprecation warning. Final active-time
  module — **13 passed**. Ruff and `git diff --check` passed. PostgreSQL
  integration tests were included; the change itself is restricted to SQLite.
- Monotonic clock, grants, production lifecycle integration, and v6 enablement
  remain open.
