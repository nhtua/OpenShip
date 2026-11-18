# Task 8B report — durable task-input authority

## Status

**Implemented and verified.** Binding records persist exact plan-record ID and
digest, session ID and epoch, and complete artifact identity. `bind_task_input`
derives these values from persisted validated-plan/session records, rejects
stale session or plan authority, refuses incomplete replays, and does not accept
caller-supplied pins. A database trigger prevents pin mutation after insertion.
The feature gate remains unchanged and disabled by default.

Migration `planning045` follows `planning044`. It adds nullable pins without
backfilling authority; old rows remain incomplete. Downgrade refuses while any
pin exists. The parent plan now allocates continuation decisions to
`planning046` / `planning045`.

Implementation commit: `fe9c7d8` (`feat(api): pin task input authority`).

## RED / GREEN evidence

Commands ran from `apps/api`.

- **RED — missing durable plan identity:**
  `uv run pytest -q tests/test_task_input_bindings.py::test_prior_run_workspace_read_can_bind_exact_file tests/test_task_input_bindings.py::test_changed_session_epoch_refuses_input_binding_replay tests/test_task_input_bindings.py::test_binding_pins_are_derived_not_caller_supplied -x`
  failed at the new assertion with `AttributeError: 'TaskInputBinding' object
  has no attribute 'plan_id'`.
- **RED — epoch conflict classification:** after adding persisted fields, the
  same command failed because the epoch-change replay returned
  `task_input_digest_changed` instead of `task_input_authority_changed`.
- **GREEN:** the same three-test command — **3 passed** after deriving and
  comparing the locked current identity.
- **RED — cache returned incomplete artifact:** the final combined suite first
  caught that an in-memory cached `ArtifactRef` survived clearing persisted
  size/media fields. The property now returns `None` unless the cache exactly
  matches persisted columns; the legacy/incomplete binding test passes.
- **Focused final binding suite:**
  `uv run pytest -q tests/test_task_input_bindings.py` — **39 passed**.
- **Final unit/state suite:**
  `uv run pytest -q tests/test_task_input_bindings.py tests/test_task_state.py`
  — **71 passed**, one pre-existing SQLAlchemy deprecation warning.
- **Post-fix adjacent migration regression:**
  `uv run pytest -q tests/test_task_input_bindings.py tests/test_task_state.py tests/test_conversation_session_models.py::test_upgrade_preserves_legacy_rows tests/integration/test_phase2_migration.py::test_downgrade_restores_phase1_schema`
  — **73 passed**, one pre-existing SQLAlchemy deprecation warning.
- **PostgreSQL migration lane:**
  `TEST_POSTGRES_URL='postgresql://<authorized-test-credentials>@127.0.0.1:55432/openship_test' uv run pytest -q tests/test_task_input_authority_migration.py`
  — **2 passed**, one pre-existing SQLAlchemy deprecation warning.
- **Initial commit-hook investigation:** the broad API hook caught that the
  SQLite batch migration had placed the session foreign key only inside the
  PostgreSQL trigger branch. A new migration assertion reproduced the missing
  FK; the constraint is now installed on both dialects. A legacy downgrade
  regression now asserts safe refusal when the shared test database contains
  pinned authority rather than assuming those pins can be discarded.
- The successful retry of commit hooks passed API Ruff Lint, the API Unit
  Tests lane, and the staged Rayloc secret scan.
- **Static/revision checks:**
  `uv run ruff check src/openship/runs/tasks/models.py src/openship/runs/tasks/inputs.py alembic/versions/045_task_input_authority.py tests/test_task_input_bindings.py tests/test_task_input_authority_migration.py tests/test_task_state.py`
  — **passed**.
  `uv run alembic heads` — `planning045 (head)`.

## Migration results

- Fresh-schema PostgreSQL upgrade completed through `planning045` in a
  uniquely owned UUID schema; the fixture removed only that owned schema.
- Transition from `planning044` preserved the pre-existing binding with all
  four authority pins and artifact size/media still `NULL`; no authority was
  synthesized.
- A subsequently inserted pinned binding could not have its `plan_digest`
  updated (`task input authority pins are immutable`).
- Downgrade from `planning045` refused with
  `planning045 cannot downgrade while task input authority pins exist`.
- No database was created or dropped. No fixed-name hazardous integration
  test, production database, live/paid call, push, merge, or deployment was
  used.

## Residual gaps and scope

- PostgreSQL contention, lock-wait, lease-expiry, and transaction-ownership
  qualification remain **open under Task 8E**; this report does not claim them
  passed.
- The populated PostgreSQL transition test starts with the `planning044`
  version marker and a minimal legacy table set sufficient to exercise this
  additive migration. It does not migrate a separately preserved full
  development database.
- The first broad pre-commit API test run failed on the missing SQLite session
  FK and on a legacy downgrade test that attempted to remove already-pinned
  rows. The root cause was fixed and a regression assertion added; the commit
  hook retry subsequently passed the broad API Unit Tests lane.
- The brief references
  `docs/superpowers/specs/2026-11-14-agent-v6-reuse-and-input-staging.md`,
  which is absent from this checkout. I read the available Task 8 plan,
  approved reuse-v5 scope addendum, parent plan, progress ledger, and 8A2
  report; the missing named spec was not available for direct review.
- No separate Task 15 brief file exists in the available tree; its migration
  dependency in the parent plan was updated to `planning046`.
- Existing `planning044`-specific tests now target `planning044` explicitly,
  while the generic current-head assertion expects `planning045`.

## Review fix round 1 (base `fe9c7d8`)

Addressed findings 1, 2 and 3; retained the previously addressed requirements
1, 2 and 4. The identity trigger now rejects updates to task, plan/session pins,
revision, step, artifact id/hash/size/media type, and purpose on SQLite and
PostgreSQL. The artifact shape constraint is removed so one-sided legacy size
and media values survive upgrade without being synthesized; incomplete
references remain unusable. The plan id/digest are captured as scalar values
before artifact I/O and checked against the locked revalidation row afterward.
Downgrade now acquires a PostgreSQL `ACCESS EXCLUSIVE` table lock or a SQLite
write lock before the pinned-row preflight.

### Exact RED / GREEN commands

Commands ran from `apps/api`.

- **RED — complete identity mutation regression:**
  `uv run pytest -q tests/test_task_input_bindings.py -k complete_binding_identity`
  — 8 failed as expected (task, revision, step, artifact id/hash/size/media and
  purpose updates were accepted); four existing plan/session pin cases rejected
  mutation.
- **RED — one-sided legacy metadata PostgreSQL regression:**
  `TEST_POSTGRES_URL='postgresql://<authorized-test-credentials>@127.0.0.1:55432/openship_test' uv run pytest -q tests/test_task_input_authority_migration.py -k one_sided`
  — 2 failed as expected with the artifact-shape check violation.
- **GREEN — behavior regressions:**
  `uv run pytest -q tests/test_task_input_bindings.py -k 'complete_binding_identity or rechecks_plan_after_artifact_io or persisted_authority_pins or incomplete_legacy'`
  — 15 passed.
- **GREEN — PostgreSQL one-sided and fresh transitions:**
  `TEST_POSTGRES_URL='postgresql://<authorized-test-credentials>@127.0.0.1:55432/openship_test' uv run pytest -q tests/test_task_input_authority_migration.py -k 'one_sided or fresh_schema'`
  — 5 passed.
- **GREEN — SQLite one-sided transitions:**
  `uv run pytest -q tests/test_task_input_authority_migration.py -k sqlite_planning044`
  — 2 passed.
- **Combined binding/state/migration suite:**
  `uv run pytest -q tests/test_task_input_bindings.py tests/test_task_state.py tests/test_task_input_authority_migration.py`
  — 86 passed, 4 skipped (PostgreSQL-only tests without the endpoint in that
  invocation); one pre-existing SQLAlchemy deprecation warning.
- **Full authorized PostgreSQL migration file:**
  `TEST_POSTGRES_URL='postgresql://<authorized-test-credentials>@127.0.0.1:55432/openship_test' uv run pytest -q tests/test_task_input_authority_migration.py`
  — 7 passed; one pre-existing SQLAlchemy deprecation warning.
- **Lint:**
  `uv run ruff check src/openship/runs/tasks/models.py src/openship/runs/tasks/inputs.py alembic/versions/045_task_input_authority.py tests/test_task_input_bindings.py tests/test_task_input_authority_migration.py`
  — passed.
- **Full credential-free API lane follow-up:**
  `uv run python scripts/run_selected_tests.py --full-lane` — 2,493 passed,
  1 skipped, 1 failed across eight shards. The one failure was
  `tests/test_task_run_bindings.py::test_migration_preserves_v5_rows`, which
  attempted to fill artifact metadata into a now-immutable legacy binding.
  Updated that legacy-preservation assertion to require refusal and keep the row
  incomplete; focused rerun
  `uv run pytest -q tests/test_task_run_bindings.py::test_migration_preserves_v5_rows`
  — 1 passed. The full eight-shard lane was not rerun after this test correction.

### Remaining gaps

- PostgreSQL contention qualification remains **open under Task 8E**; the
  migration tests do not claim live concurrent insert/downgrade contention
  passed. Downgrade ordering is asserted in a regression test, and PostgreSQL
  migration behavior was exercised only in a uniquely owned disposable schema.
- The dedicated SQLite one-sided transition tests use temporary SQLite files;
  no development database was modified.

## Review fix round 2 (base `f1867db`)

Findings 5–8 are addressed; findings 1–4 remain intact. The incomplete-binding
regression now inserts a persisted one-sided legacy binding using the table's
typed SQLAlchemy insert, verifies the reloaded `artifact` is `None`, then invokes
`bind_task_input` and asserts `task_input_reference_changed` / “Bound artifact
reference changed”. `producer_run_id` is now included in both dialects'
immutability predicates and in the field-by-field mutation regression. Tests
also prove that a no-op identity update and a `created_at` update are permitted.
The legacy migration test now matches the trigger's immutability message rather
than accepting any integrity failure.

### Exact RED / GREEN commands and results

Commands ran from `apps/api`.

- **RED — producer run was mutable:**
  `uv run pytest -q tests/test_task_input_bindings.py -k 'complete_binding_identity and producer_run_id'`
  — 1 failed as expected: mutation did not raise `IntegrityError`.
- **GREEN — identity, incomplete replay, and allowed updates:**
  `uv run pytest -q tests/test_task_input_bindings.py -k 'complete_binding_identity or incomplete_legacy or identity_noop'`
  — 15 passed.
- **GREEN — legacy migration immutability reason:**
  `uv run pytest -q tests/test_task_run_bindings.py::test_migration_preserves_v5_rows`
  — 1 passed; the test matches `task input authority pins are immutable`.
- **GREEN — PostgreSQL immutable producer identity and no-op replay:**
  `TEST_POSTGRES_URL="$AUTHORIZED_DISPOSABLE_POSTGRES_URL" uv run pytest -q tests/test_task_input_authority_migration.py`
  — 7 passed in uniquely owned temporary schemas; the environment variable was
  set to the explicitly authorized disposable endpoint.
- **Full credential-free API unit lane (the hook's full-lane command):**
  `uv run python scripts/run_selected_tests.py --full-lane`
  — 2,496 passed, 1 skipped, 0 failed across eight shards (189.6 seconds).
- **Lint:**
  `uv run ruff check src/openship/runs/tasks/models.py src/openship/runs/tasks/inputs.py alembic/versions/045_task_input_authority.py tests/test_task_input_bindings.py tests/test_task_run_bindings.py tests/test_task_input_authority_migration.py`
  — passed.

### Remaining gaps

- PostgreSQL contention qualification remains **open under Task 8E**; no
  concurrent insert/downgrade contention result is claimed.
- The full credential-free lane excludes PostgreSQL tests; the separate
  disposable-schema migration run above covers PostgreSQL trigger behavior.

## Review fix round 3 (base `2808bac`)

Findings 9 and 10 are addressed; findings 5–8 remain intact. To distinguish a
valid artifact that never had a producer run from a producer pin cleared by
`ON DELETE SET NULL`, `TaskInputBinding` now persists immutable
`producer_run_required`. Migration 045 derives it from existing producer pins
and does not infer a producer for legacy NULLs. Both dialects permit the
producer-id-to-NULL transition while rejecting replacement/restoration; the
required marker remains true through the cascade. Replay refuses that
incomplete binding with `task_input_producer_missing`. Replay also compares the
stored producer id and required marker with the currently derived artifact
provenance before returning a binding.

### Authority consumer audit

`rg -n "TaskInputBinding|task_input_bindings|task_inputs" apps/api/src/openship`
found one authority consumer: `apps/api/src/openship/runs/tasks/inputs.py`,
`bind_task_input` (existing-binding replay and creation). Replay explicitly
rejects `producer_run_required=True` with a NULL producer; new bindings derive
the marker from the current artifact producer. There are no other model/table
consumers in `apps/api/src/openship`. `TaskInputBinding.artifact` only materializes
the artifact reference and is not an authorization decision. A provenance-free
artifact has `producer_run_required=False` and remains distinguishable from a
deleted producer pin; it does not claim an absent producer as authority.

### Exact RED / GREEN commands and results

Commands ran from `apps/api`.

- **RED — producer replay identity:**
  `uv run pytest -q tests/test_task_input_bindings.py::test_changed_artifact_producer_refuses_binding_replay`
  — failed because replay returned despite changed provenance.
- **RED — deletion's SET NULL transition with SQLite FK enforcement enabled:**
  `uv run pytest -q tests/test_task_input_bindings.py::test_deleting_input_producer_invalidates_binding_authority`
  — failed with `task input authority pins are immutable` during producer
  deletion.
- **GREEN — producer replay and deletion behavior:**
  `uv run pytest -q tests/test_task_input_bindings.py -k 'changed_artifact_producer or deleting_input_producer or complete_binding_identity or incomplete_legacy or identity_noop'`
  — 18 passed.
- **GREEN — PostgreSQL migration and cascade trigger coverage:**
  `TEST_POSTGRES_URL="$AUTHORIZED_DISPOSABLE_POSTGRES_URL" uv run pytest -q tests/test_task_input_authority_migration.py`
  — 7 passed in uniquely owned schemas. The test covers producer deletion,
  NULL-pin incompleteness, refused different/restore values, and allowed no-op.
- **GREEN — SQLite one-sided transition regressions:**
  `uv run pytest -q tests/test_task_input_authority_migration.py -k sqlite_planning044`
  — 2 passed.
- **Focused binding suite:**
  `uv run pytest -q tests/test_task_input_bindings.py`
  — 56 passed.
- **Full credential-free API lane, final run:**
  `uv run python scripts/run_selected_tests.py --full-lane`
  — 2,499 passed, 1 skipped, 0 failed across eight shards (203.1 seconds).
- **Lint:**
  `uv run ruff check src/openship/runs/tasks/models.py src/openship/runs/tasks/inputs.py alembic/versions/045_task_input_authority.py tests/test_task_input_bindings.py tests/test_task_run_bindings.py tests/test_task_input_authority_migration.py`
  — passed.

The first two full-lane runs exposed SQLite fixture issues: connection-local
foreign-key enforcement was not retained across pool checkouts, and the initial
listener leaked FK enforcement into a neighboring test. The deletion regression
now scopes checkout/checkin PRAGMA listeners and removes them in cleanup. The
final full-lane result above is after that correction.

### Remaining gaps

- PostgreSQL contention qualification remains **open under Task 8E**; deletion
  and trigger behavior do not qualify concurrent insert/downgrade contention.

## Review fix round 4 (base `20d584e`)

Requirement 11 supersedes the round-3 marker-based distinction. A NULL producer
is uniformly incomplete regardless of `producer_run_required`: binding a new
artifact with no producer and replaying any persisted binding with no producer
both refuse with `task_input_producer_missing`. The marker column remains in
the already-applied migration schema for compatibility, but it is not consulted
as authority by application code. Invalidation (`producer_run_id` becoming
NULL), including `ON DELETE SET NULL`, can only deny authority; it cannot grant
or restore authority. Existing substitution protections remain in place on
SQLite and PostgreSQL: NULL-to-run-id and run-id-to-different-run-id updates
are refused by the database triggers. Legacy rows whose producer was already
NULL at migration time remain incomplete; the additive migration does not
backfill them. The migration regression asserts the legacy row remains
`producer_run_id=NULL` with the legacy false marker after upgrade; the separate
replay regression verifies that a false-marker NULL row is refused.

### Corrected authority-consumer audit

`rg -n "TaskInputBinding|task_input_bindings|task_inputs" apps/api/src/openship`
found:

- `apps/api/src/openship/runs/tasks/inputs.py::bind_task_input`: new artifact
  binding refuses a NULL derived producer (`task_input_producer_missing`);
  existing-binding replay refuses any NULL persisted producer with the same
  code, regardless of the marker. Replays also refuse incomplete artifact
  metadata with `task_input_reference_changed`.
- `apps/api/src/openship/runs/tasks/models.py::TaskInputBinding.artifact`:
  returns no `ArtifactRef` if persisted size or media type is missing. This
  incomplete-metadata behavior is unchanged and remains unusable for authority.
- `apps/api/src/openship/runs/models.py`: relationship registration only; it
  does not consume a binding as execution authority.

No other `TaskInputBinding` authority consumers were found in
`apps/api/src/openship`. `apps/api/tests/conftest.py` creates the general SQLite
engine without enabling foreign keys, so FK-enabling assertions are scoped to
`test_deleting_input_producer_invalidates_binding_authority`, which explicitly
enables enforcement and removes its checkout/checkin listeners in `finally` to
restore the baseline.

### Exact RED / GREEN commands and results

Commands ran from `apps/api`.

- **RED — NULL-producer binding was accepted:**
  `uv run pytest -q tests/test_task_input_bindings.py::test_binding_without_producer_is_refused_without_mutation tests/test_task_input_bindings.py::test_replay_refuses_persisted_null_producer_without_marker_exception -x`
  — first test failed as expected because no `HTTPException` was raised.
- **GREEN — focused binding suite:**
  `uv run pytest -q tests/test_task_input_bindings.py` — **57 passed**, one
  pre-existing SQLAlchemy deprecation warning.
  The replay regression seeds a legacy-style NULL-producer row with
  `producer_run_required=false` and verifies it receives the same refusal.
- **GREEN — full authorized PostgreSQL migration suite:**
  `TEST_POSTGRES_URL="$AUTHORIZED_DISPOSABLE_POSTGRES_URL" uv run pytest -q tests/test_task_input_authority_migration.py`
  — **7 passed**, one pre-existing SQLAlchemy deprecation warning, using the
  authorized disposable endpoint and test's uniquely owned temporary schemas;
  includes preservation of the
  pre-migration NULL producer and false marker.
- **Required full credential-free API lane:**
  `uv run python scripts/run_selected_tests.py --full-lane` — **2,500 passed,
  1 skipped, 0 failed** across eight shards.
- **Lint and whitespace checks:**
  `uv run ruff check src/openship/runs/tasks/inputs.py tests/test_task_input_bindings.py tests/test_task_input_authority_migration.py`
  and `git diff --check` — passed.

PostgreSQL contention qualification remains **open under Task 8E**; it is not
claimed as passed. No database was created or dropped, and the forbidden
`tests/integration/test_tool_admission_postgres.py` was not run.

## Review fix round 5 (base `801182f`, final for Task 8B)

Finding 11 is fixed: existing-binding replay now uses `populate_existing()` and
`with_for_update()` before checking the persisted producer, plan/session pins,
and artifact identity. The forced-refresh query prevents identity-map values
from participating in the decision; on PostgreSQL the row lock prevents a
concurrent invalidation from passing between the read and replay decision. The
regression keeps a same-session binding cached with a non-NULL producer,
invalidates the database value without synchronizing that cache, and verifies
replay returns `task_input_producer_missing` without inserting another binding.
Refusal classifications are unchanged.

Finding 12 is fixed: `producer_run_required` remains as a nullable compatibility
column in the model and current `planning045` migration, but application runtime
does not read or write it. It is not included in SQLite/PostgreSQL immutability
triggers, migration backfill, or downgrade preflight. Downgrade refuses only if
the plan/session identity pins (`plan_id`, `plan_digest`, `session_id`,
`session_epoch`) would be discarded, with the precise error
`planning045 cannot downgrade while plan/session identity pins exist`. A
PostgreSQL regression inserts otherwise identical NULL-producer rows with both
marker values and verifies downgrade succeeds for both. The marker is inert and
may be removed by a later migration.

The migration tests use uniquely owned disposable schemas. No existing
development database was changed. A development database already stamped at
`planning045` before this source correction can retain its previous physical
marker default/nullability and trigger definition; no migration was run against
such a database under this task. The application has no runtime marker access,
and the current migration source creates the nullable, unused form.

### Final authority-consumer audit

Final search:
`rg -n "TaskInputBinding|task_input_bindings|task_inputs" apps/api/src/openship`

- `runs/tasks/inputs.py::bind_task_input` refuses a new artifact with a NULL
  derived producer; replay refreshes and locks the persisted binding, then
  refuses any NULL producer, mismatched plan/session/provenance pins, or
  incomplete artifact identity. No cached ORM state is used for those replay
  checks.
- `runs/tasks/models.py::TaskInputBinding.artifact` returns no reference if
  producer, artifact size, or media type is missing.
- `runs/models.py` only registers the relationship and makes no authority
  decision.

No other binding consumers were found. `producer_run_required` search under
`apps/api/src/openship` now finds only the nullable model declaration.

### Exact RED / GREEN commands and results

Commands ran from `apps/api`.

- **RED — stale identity-map replay after persisted invalidation:**
  `uv run pytest -q tests/test_task_input_bindings.py::test_replay_refreshes_cached_binding_after_persisted_invalidation -x`
  — failed as expected because replay did not raise `HTTPException`.
- **GREEN — stale-instance replay regression:**
  `uv run pytest -q tests/test_task_input_bindings.py::test_replay_refreshes_cached_binding_after_persisted_invalidation -x`
  — **1 passed** after refresh/row locking.
- **RED — marker-dependent downgrade:**
  `TEST_POSTGRES_URL='<authorized disposable endpoint>' uv run pytest -q tests/test_task_input_authority_migration.py::test_downgrade_outcome_does_not_depend_on_legacy_producer_marker -x`
  — failed as expected; downgrade refused because the marker-true NULL row
  counted as authority.
- **RED — incomplete model artifact projection:**
  `uv run pytest -q tests/test_task_input_bindings.py::test_replay_refuses_persisted_null_producer -x`
  — failed as expected because a NULL-producer binding still projected an
  `ArtifactRef`.
- **GREEN — binding/migration/session focused suites:**
  `uv run pytest -q tests/test_conversation_session_models.py tests/test_task_input_bindings.py tests/test_task_input_authority_migration.py`
  — **65 passed, 5 skipped**, one pre-existing SQLAlchemy deprecation warning.
- **GREEN — full authorized PostgreSQL migration suite:**
  `TEST_POSTGRES_URL="$AUTHORIZED_DISPOSABLE_POSTGRES_URL" uv run pytest -q tests/test_task_input_authority_migration.py`
  — **8 passed**, one pre-existing SQLAlchemy deprecation warning. This includes
  marker-independent downgrade, migration nullability, producer deletion, and
  substitution-trigger coverage.
- **Required full credential-free API lane:**
  `uv run python scripts/run_selected_tests.py --full-lane` — **2,502 passed,
  1 skipped, 0 failed** across eight shards.
- **Lint and whitespace:**
  `uv run ruff check src/openship/runs/tasks/inputs.py src/openship/runs/tasks/models.py alembic/versions/045_task_input_authority.py tests/test_task_input_bindings.py tests/test_task_input_authority_migration.py tests/test_conversation_session_models.py`
  and `git diff --check` — passed.

The production feature-gate default remains false; `runs/tasks/v6_clock.py`
remains untouched and unwired. PostgreSQL contention qualification remains
**open under Task 8E**, not passed. The forbidden
`tests/integration/test_tool_admission_postgres.py` was not run.
