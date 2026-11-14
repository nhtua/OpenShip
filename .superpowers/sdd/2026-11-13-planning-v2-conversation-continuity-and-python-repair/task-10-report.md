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
  `SourceVersionRef`, ORM registration, and `capture_source_version`. Capture
  uses the existing fenced artifact reserve/stage/publish/ready path, verifies
  live run/task/operation scope, serializes allocation on the task row, rejects
  conflicting operation replay, and returns only after artifact readiness.
  This function records lineage only; it does not authorize source selection,
  create attempts, or dispatch.
- Updated task input bindings to persist nullable complete-reference size/media
  fields. New bindings populate them; reads reconstruct complete refs after ORM
  reload. Pre-existing rows remain nullable/incomplete until safely rebound.
- Added focused model, reference, operation-idempotency, display-name, and
  durable-input-reload coverage.

## Compatibility and migration

Migration 041 is additive. New Task 8 reference columns and Task 10 attempt
pointers are nullable, preserving existing rows. Source-version records require
complete artifact metadata and reference the existing artifacts and operations.
Downgrade refuses to discard source versions, populated attempt pointers, or
complete input references.

## Test evidence

- RED: `uv run pytest -q tests/test_python_source_versions.py` initially failed
  as expected because `source_versions` did not exist (2 failures).
- GREEN: `uv run pytest -q tests/test_python_source_versions.py
  tests/test_task_input_bindings.py` — **12 passed**, 1 pre-existing SQLAlchemy
  deprecation warning.
- `uv run pytest -q tests/integration/test_phase4_execution_migration.py` —
  **3 passed**, 1 pre-existing SQLAlchemy deprecation warning.
- `uv run ruff check` on all changed Python files — **clean**.
- Real authorized disposable DB: `DATABASE_URL=postgresql://…/openship_test
  uv run alembic upgrade head` — exit 0; PostgreSQL applied migrations through
  `planning041`. Empty-schema downgrade to `planning040` and re-upgrade to
  head both exited 0. No production database or container lifecycle operation.
- No whole-suite run, live call, deployment, or v6 dispatch qualification.

## Open dependencies and acceptance

- **Task 8 remains OPEN.** The nullable size/media persistence is carried here,
  but Task 8's production workspace-to-dispatch approval/authorization and
  complete acceptance remain unverified. Existing incomplete bindings are not
  backfilled or treated as complete.
- **Task 9 remains OPEN.** The Rayloc portion was reviewed, but production v6
  typed-report consumption is still absent.
- Task 10 acceptance still lacks the integrated repair-v2 lineage path,
  same-source explicit authorized replay semantics, concurrent allocation and
  mismatched-byte replay tests, storage-failure/reconciliation tests, and
  attempt source-pointer production wiring. `capture_source_version` currently
  records one version per operation; do not infer user authorization to reuse
  a source from matching bytes.
- Consequently, no dependency approval is bypassed, no v6 feature gate is
  enabled, and Task 10 is not marked complete.
