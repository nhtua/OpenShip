# Task 10 — safe foundation report

**Status: partial foundation only; Task 10 remains open.** The implementation
adds durable schema/contracts and operation-idempotent source capture, but it
does not wire source versions into a production v6 Python dispatch or attempt
creation. The v6 gate remains unchanged/off.

## Changes

- Added `apps/api/alembic/versions/041_python_source_lineage.py` (`planning040`
  → `planning041`): source-series/version table with task-step/version and
  originating-operation uniqueness, immutable parent/source identity, exact
  artifact digest/size/media metadata, and nullable source/diagnostic pointers
  on attempts.
- Added `apps/api/src/openship/sandboxes/source_versions.py`: strict frozen
  `SourceVersionRef` (with an optional `source_id` extension that preserves
  existing fields), ORM registration, and `capture_source_version`. It verifies
  that source bytes match canonical Python arguments on the active operation,
  that the operation is represented by exactly one current task-call binding,
  and that the step belongs to the current validated plan. Copilot mode also
  requires a matching confirmed plan decision. It rejects wrong-series parents,
  non-latest parents, operation conflicts, and implicit same-byte reuse. A
  pending operation-keyed lineage reservation precedes artifact I/O; pending
  rows are never returned as usable references.
- Changed Python source capture to validate admitted arguments, avoid storage
  reads/writes while DB authority locks are held, and recheck live fencing
  before readiness. The artifact store's existing staging cleanup tombstones a
  failed reservation. A same-operation retry against that tombstone fails
  closed; safe retry/reconciliation after a storage-stage failure is not yet
  implemented.
- Tightened v6 task-input admission to require the persisted digest, size, and
  media type to match the selected ready artifact. Nullable legacy/incomplete
  refs therefore fail closed on this v6 binding path; non-v6 legacy handling is
  unchanged.
- Updated task input bindings to persist nullable complete-reference size/media
  fields. New bindings populate them; reads reconstruct complete refs after ORM
  reload. Pre-existing rows remain nullable/incomplete until safely rebound.
- Added focused model, reference, operation-idempotency, display-name, and
  durable-input-reload coverage using a fresh ORM session. Added capture
  mismatch, plan approval, parent chaining, failed-storage retry, and lock-free
  storage-call coverage.

## Compatibility and migration

Migration 041 is additive. New Task 8 reference columns and Task 10 attempt
pointers are nullable, preserving existing rows. Source-version records enforce
stable series/version and operation uniqueness, capture-state/reference shape,
and an exact artifact id/digest/size/media composite foreign key. Downgrade
refuses to discard source versions, populated attempt pointers, or complete
input references; populated rollback was verified to preserve the data after
refusal. Downgrade of populated source lineage remains intentionally
non-destructive and requires an explicit data migration/retention strategy.

## Test evidence

- RED: `uv run pytest -q tests/test_python_source_versions.py` initially failed
  as expected because `source_versions` did not exist (2 failures).
- RED: source-byte/step mismatch, persisted artifact metadata mismatch, and
  storage-I/O-under-session regressions failed against the earlier behavior.
  Storage-stage retry reproduced a tombstoned artifact reservation and failed
  closed on same-operation retry (this remains an explicit gap, not a green
  reconciliation claim).
- GREEN: `uv run pytest -q tests/test_python_source_versions.py
  tests/test_task_input_bindings.py tests/sandboxes/test_python_tool.py
  tests/test_task_run_bindings.py::test_migration_preserves_v5_rows` — **25
  passed**, 1 existing SQLAlchemy deprecation warning.
- Authorized disposable PostgreSQL:
  `TEST_POSTGRES_URL=<authorized disposable PostgreSQL URL> uv run pytest -q
  tests/integration/test_task10_migration_postgres.py` — **1 passed**, 1
  existing SQLAlchemy deprecation warning. The isolated schema
  covered existing input rows, concurrent unique version allocation, populated
  source/attempt/reference pointers, and refusal to downgrade while preserving
  data. The test drops only its uniquely named disposable schema.
- Populated SQLite upgrade, existing input preservation, and populated
  downgrade refusal: `uv run pytest -q
  tests/test_task_run_bindings.py::test_migration_preserves_v5_rows` — **1
  passed**, 1 existing SQLAlchemy deprecation warning.
- `uv run ruff check` on scoped changed Python files — **clean** after import
  ordering correction; `git diff --check` — clean.
- First commit-hook full API lane (8 shards): **2,342 passed, 1 skipped,
  1 failed**. The exact failure was
  `tests/test_task_state.py::test_upgrade_keeps_old_history_without_fabricating_tasks`,
  which expected the migration head to be `planning040`; updated the assertion
  to `planning041` and verified that test individually (**1 passed**). This is
  the pre-correction full-lane result.
- Final normal commit-hook retry: API Ruff **Passed**, API Unit Tests
  (full-lane hook) **Passed**, and Rayloc staged secret scan **Passed**. The
  successful hook output did not include shard counts, so no pass total is
  inferred here.
- Real authorized disposable PostgreSQL migration upgrade to `planning041`,
  empty-schema downgrade to `planning040`, and re-upgrade to head all exited
  successfully. No production database, live call, deployment, or v6 dispatch
  qualification.

## Open dependencies and acceptance

- **Task 8 remains OPEN.** The nullable size/media persistence is carried here,
  but Task 8's production workspace-to-dispatch approval/authorization and
  complete acceptance remain unverified. Existing incomplete bindings are not
  backfilled or treated as complete.
- **Task 9 remains OPEN.** The Rayloc portion was reviewed, but production v6
  typed-report consumption is still absent.
- Task 10 acceptance still lacks integrated repair-v2 lineage, explicit
  authorized source reuse, complete cross-scope adversarial parent coverage,
  and production attempt source-pointer wiring. The concurrency check verifies
  the database uniqueness backstop; it does not qualify the full application
  allocation race. Storage-stage failure currently tombstones the artifact
  reservation, and retry of the same operation fails closed rather than
  reconciling it. Post-publication crash/reconciliation and operational cleanup
  qualification remain open.
- Storage I/O is outside task/operation locks. The capture path checks fencing
  before publication and again before readiness; a lease change in the
  publish-to-finalize interval can leave a published-but-unready object for the
  existing artifact maintenance lane. The exact production recovery behavior
  for that interval is not qualified here.
- Consequently, no dependency approval is bypassed, no v6 feature gate is
  enabled, and Task 10 is not marked complete.
