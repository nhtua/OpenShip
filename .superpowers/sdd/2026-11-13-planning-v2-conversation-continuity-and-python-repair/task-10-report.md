# Task 10 — safe foundation report

**Status: partial foundation only; Task 10 remains open.** The implementation
adds durable schema/contracts and operation-idempotent source capture, but it
does not wire source versions into a production v6 Python dispatch or attempt
creation. The v6 gate remains unchanged/off.

## Changes

- Added `apps/api/alembic/versions/041_python_source_lineage.py` (`planning040`
  → `planning041`) and `042_harden_python_source_lineage.py`
  (`planning041` → `planning042`). Migration 042 adds a normalized immutable
  series identity table, exact series/task/step mapping, complete ready-reference
  checks, same-series parent guards, and DB-enforced source lineage
  immutability.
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
- Round 2 makes authority lock order explicit: run → job → task → operation.
  The short reservation and finalization transactions hold the claim locks
  through commit and perform a final persisted fence/owner/status/lease check
  against the database clock after flush. PostgreSQL uses `clock_timestamp()`;
  SQLite uses `julianday('now')`. No storage read or write occurs while these
  authority locks are held.
- Round 3 treats the migrated `(task_id, step_id) → series_id` row as
  authoritative; only a step without a persisted mapping gets the deterministic
  initial UUID, created under the task lock. Migration 042 preflight now rejects
  existing child rows whose parent is not `ready`, without deleting or
  rewriting populated source rows.

## Compatibility and migration

Migrations 041/042 are additive. New Task 8 reference columns and Task 10
attempt pointers are nullable, preserving existing rows. `python_source_series`
enforces a unique mapping in both directions between `series_id` and
`(task_id, step_id)`; each version references that exact tuple. Version-level
constraints enforce per-series version uniqueness and exact artifact
id/digest/size/media integrity. PostgreSQL triggers and SQLite triggers allow
only the initial `capturing` → `ready` transition, reject mutations/deletes of
lineage/series identities, and reject cross-series/non-ready parents or
source/artifact digest mismatch. The stricter ready CHECK explicitly requires
non-null size and nonnegative size. Downgrade of populated lineage remains
non-destructive: 041 refuses to discard source rows, populated attempt
pointers, or complete input references.

## Test evidence

- RED: `uv run pytest -q tests/test_python_source_versions.py` initially failed
  as expected because `source_versions` did not exist (2 failures).
- RED: source-byte/step mismatch, persisted artifact metadata mismatch, and
  storage-I/O-under-session regressions failed against the earlier behavior.
  Storage-stage retry reproduced a tombstoned artifact reservation and failed
  closed on same-operation retry (this remains an explicit gap, not a green
  reconciliation claim).
- RED (round 2): the migration test upgrades to 041 and directly inserts a
  ready source with NULL size; 041 accepts it because CHECK UNKNOWN and the
  composite FK's NULL component do not reject the row. Migration 042 then
  refuses to harden this incompatible populated schema. Separately, the first
  series constraint rejected a valid v2 chain because versions share a
  `series_id`; the initial SQLite composite-FK-only test also accepted a
  cross-mapping insert when SQLite FK enforcement was off. The final design
  uses a normalized series table and SQLite triggers in addition to the PG FK.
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
- Populated SQLite upgrade, existing input preservation, populated 042→041
  downgrade with source values preserved, and 041→040 refusal:
  `uv run pytest -q
  tests/test_task_run_bindings.py::test_migration_preserves_v5_rows` — **1
  passed**, 1 existing SQLAlchemy deprecation warning.
- Round-2 focused run:
  `uv run pytest -q tests/test_python_source_versions.py
  tests/test_task_input_bindings.py tests/sandboxes/test_python_tool.py
  tests/test_task_run_bindings.py::test_migration_preserves_v5_rows` — **25
  passed**, 1 existing SQLAlchemy deprecation warning. This includes populated
  SQLite direct SQL attempts for nullable ready size, mismatched source digest,
  alternate series mapping, cross-scope parent, and lineage/series mutation.
- Round-2 PostgreSQL run:
  `TEST_POSTGRES_URL=<authorized disposable PostgreSQL URL> uv run pytest -q
  tests/integration/test_task10_migration_postgres.py` — **1 passed**, 1
  existing SQLAlchemy deprecation warning. The isolated schema demonstrates
  041's NULL-size acceptance, verifies 042 refuses that bad populated state,
  removes only that disposable test row, then upgrades through head. It tests
  the direct-SQL invariants plus two-connection stale-owner and cancellation
  races at both reservation and finalization. Separate expiry cases let the
  database lease lapse after reservation/finalization SQL, then verify the
  final DB-clock check rejects and rolls back lineage changes. It also verifies a
  populated 042→041 downgrade preserves source values and that 041→040 refuses
  to discard lineage and pointers. These PostgreSQL cases—not SQLite—are the
  fencing evidence.
- Round-3 RED: the populated SQLite 039→041 migration test inserted a
  same-series child pointing to a `capturing` parent; 042 upgraded successfully
  instead of refusing the invalid history. The series-ID capture regression
  also failed because capture tried to insert its UUID5 mapping despite an
  existing arbitrary mapping.
- Round-3 GREEN SQLite:
  `uv run pytest -q tests/test_task_run_bindings.py::test_migration_preserves_v5_rows
  tests/test_python_source_versions.py::test_capture_source_version_reuses_operation_idempotently`
  — **2 passed**, 1 existing SQLAlchemy deprecation warning. The migration
  refuses the invalid child without removing either row; after test-only
  cleanup, it upgrades. The capture regression extends the persisted series ID.
- Round-3 authorized disposable PostgreSQL:
  `TEST_POSTGRES_URL=<authorized disposable PostgreSQL URL> uv run pytest -q
  tests/integration/test_task10_migration_postgres.py` — **1 passed**, 1
  existing SQLAlchemy deprecation warning. Populated 041 data with a same-series
  child of a `capturing` parent is preserved and causes 042 upgrade refusal.
  A separate valid non-derived series row is seeded at 041, backfilled by 042,
  then extended by production `capture_source_version` through the real local
  artifact store as version 2. A `FOR UPDATE NOWAIT` probe during storage
  proves the task row is not held. Further production-path
  PostgreSQL cases inject reservation-time cancellation, finalization takeover,
  and expiry after the final lineage flush; they verify no reservation is
  committed for the cancelled claimant and expiry rolls finalization back to
  `capturing`. These race assertions invoke `capture_source_version`, not only
  the helper or hand-written reservation SQL.
- Migration sequencing review found the implementation plan still reserved
  planning042/043 for Task 12 allowances/continuations. The plan now names the
  existing committed migration 041 accurately, records 042 hardening, and
  moves future allowances to 043 and continuation decisions to 045 (044 is
  reserved for the Task 12 allowance ownership successor migration). No
  committed migration revision was rewritten and no future migration was
  fabricated.
- `uv run ruff check` on scoped changed Python files — **clean**; `git diff
  --check` — clean.
- First commit-hook full API lane (8 shards): **2,342 passed, 1 skipped,
  1 failed**. The exact failure was
  `tests/test_task_state.py::test_upgrade_keeps_old_history_without_fabricating_tasks`,
  which expected the migration head to be `planning040`; updated the assertion
  to `planning041` and verified that test individually (**1 passed**). This is
  the pre-correction full-lane result.
- Corrected record of the round-2 normal commit-hook retry: the observed output
  showed API Ruff **Passed**, API Unit Tests **Passed**, and Rayloc staged scan
  **Passed**. The hook emitted no shard counts, so no total is claimed. The
  earlier failed hook run and its `planning041` assertion failure are recorded
  above; the assertion was corrected to `planning042`.
- Round-3 commit `aaa7570` was created with the normal hook enabled. Observed
  API Ruff **Passed**, full API Unit Tests **Passed**, and Rayloc staged scan
  **Passed**; the hook emitted no test shard counts. No hook was skipped.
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
  authorized source reuse, full application allocation-path concurrency
  qualification, and production attempt source-pointer wiring. The direct SQL
  parent tests prove DB same-series/task/step/ready checks but do not establish
  all higher-level repair authority. Storage-stage failure currently tombstones the artifact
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

## Round 4 — non-destructive 042 downgrade

- Root cause: migration 042 backfills `python_source_series` mappings from
  source-version rows, but its downgrade dropped the mapping table without
  checking whether a mapping could be reconstructed on re-upgrade.
- Migration 042 now refuses downgrade before dropping triggers or tables when
  any mapping has no source-version row with the same series, task, and step.
  It does not rewrite or discard the mapping or its associated user data.
- Populated SQLite regression adds a standalone mapping beside a source-backed
  mapping, verifies downgrade refusal and mapping preservation, and separately
  verifies source-backed mapping roundtrip. RED: the focused test failed before
  the preflight with downgrade return code 0. GREEN:
  `uv run pytest -q tests/test_task_run_bindings.py::test_migration_preserves_v5_rows`
  — **1 passed**, 1 existing SQLAlchemy deprecation warning.
- Populated PostgreSQL integration regression exercises the same refusal and
  preservation assertions plus the source-backed mapping roundtrip. Run:
  `uv run pytest -q tests/integration/test_task10_migration_postgres.py` —
  **1 skipped** because `TEST_POSTGRES_URL` is not configured; PostgreSQL
  behavior is therefore not verified in this round.
- `uv run ruff check alembic/versions/042_harden_python_source_lineage.py
  tests/test_task_run_bindings.py
  tests/integration/test_task10_migration_postgres.py` — **clean**.
- Not completed: real two-connection PostgreSQL `capture_source_version`
  contention for first mapping/version allocation and same-operation replay.
  PostgreSQL was unavailable, and no speculative concurrency result is
  claimed. Reservation takeover/expiry after flush and finalization
  cancellation/attempts during locks remain open race-matrix cases as well.
  Storage retry/reconciliation, Tasks 8 and 9, production wiring, and v6 gate
  qualification remain open.

## Round 5 — serialize downgrade preflight against mapping inserts

- Root cause: the round-4 downgrade preflight was an unlocked read. A concurrent
  insert could commit a new `python_source_series` row after the count query and
  before `DROP TABLE`, losing a valid mapping.
- RED on both dialects: deterministic two-connection tests pause the migration
  immediately before the preflight query, signal a competing insert at the SQL
  boundary, and require that insert to remain blocked until the downgrade
  resolves. Before the lock change, both SQLite and PostgreSQL failed because
  the insert completed during that pause.
- The downgrade now obtains its serialization lock before preflight and holds it
  in the existing migration transaction: PostgreSQL
  `LOCK TABLE python_source_series IN ACCESS EXCLUSIVE MODE`; SQLite
  `BEGIN IMMEDIATE`. PostgreSQL transactional DDL and SQLite's immediate
  transaction are exercised through the actual migration function and
  `MigrationContext`. On refusal, tests verify Alembic remains at
  `planning042`, both lineage triggers remain installed, the pre-existing
  standalone mapping remains, and the waiting insert then commits successfully.
- GREEN SQLite:
  `uv run pytest -q tests/test_task_run_bindings.py::test_migration_preserves_v5_rows`
  — **1 passed**, 1 existing SQLAlchemy deprecation warning. Existing
  source-backed mapping downgrade/re-upgrade assertions remain in this test.
- GREEN authorized disposable PostgreSQL, using the requested unmarked
  integration invocation:
  `TEST_POSTGRES_URL=<authorized disposable PostgreSQL URL> uv run pytest -q
  tests/integration/test_task10_migration_postgres.py` — **1 passed**, 1
  existing SQLAlchemy deprecation warning. The test creates and drops only its
  unique temporary schema; the supplied URL is not recorded in this report.
- `uv run ruff check alembic/versions/042_harden_python_source_lineage.py
  tests/test_task_run_bindings.py
  tests/integration/test_task10_migration_postgres.py` — **clean**;
  `git diff --check` — clean.
- Still open: production capture-path first-mapping/version allocation
  concurrency and same-operation replay; storage retry/reconciliation; Tasks 8
  and 9; production wiring; and v6 gate qualification.
