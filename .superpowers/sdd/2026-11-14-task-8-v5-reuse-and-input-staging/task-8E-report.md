# Task 8E report — PostgreSQL task-input authority qualification

## Current status — fix round 5: verified; pending review, not accepted

Round 4 was committed and its recorded verification remains evidence for that
round; it is not the current status. Round 5 modifies the shared input binder
to compare the selected artifact reference with the preparation-time committed
operation result before artifact byte verification, refuses a task deleted
before locked revalidation with a controlled authority error, captures run/task
scalar identities before byte I/O in direct and preparation paths, and
strengthens the PostgreSQL pre-revoked staging assertion to require zero read
attempts.

Initial focused verification, before the final defect-specific regressions:

- `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_workspace_task_input_flow.py tests/test_task_input_bindings.py`
  — **84 passed, 1 skipped**.
- With the authorized disposable PostgreSQL endpoint:
  `TEST_POSTGRES_URL=postgresql://<redacted>@127.0.0.1:55432/openship_test uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/integration/test_task_input_authority_postgres.py`
  — **16 passed**.
- Ruff check, Ruff format check, and `git diff --check` on the four affected
  production/test files — passed.

Round-5 regressions and retrospective RED/GREEN evidence (the implementation
preceded these tests; only the corresponding round-5 hunk was temporarily
restored for RED):

- **Selected operation substitution.** The production step selector resolves
  artifact A, then a hook at its actual preparation boundary changes the
  committed operation's valid result to artifact B. It asserts the precise
  `task_input_workspace_read_changed` refusal, no B byte verification, and no
  binding. RED:
  `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py 'tests/test_workspace_task_input_flow.py::test_real_workspace_read_publication_binds_for_consuming_step[sqlite]'`
  — **failed as expected** when only the reference-comparison hunk was
  temporarily restored: the test failed because no `HTTPException` was raised.
  GREEN: same command — **passed** after restoring the hunk. The comprehensive
  focused rerun below also passed it on SQLite and PostgreSQL.
- **Task deletion between preparation and writer.** The real step preparation
  completes for two inputs; a separate PostgreSQL session deletes the task
  with foreign-key cascades active before the writer phase. RED:
  `TEST_POSTGRES_URL=postgresql://<redacted>@127.0.0.1:55432/openship_test uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py 'tests/test_workspace_task_input_flow.py::test_real_workspace_read_publication_binds_for_consuming_step[postgres]'`
  — **failed as expected** when only the missing-task guard hunk was restored;
  the actual failure was `AttributeError` from dereferencing `None`. GREEN:
  same command — **passed** after restoring the guard. SQLite and PostgreSQL
  both confirm controlled `task_input_authority_changed` and no binding rows.
- **Frozen pre-I/O task identity through production step selection.** During
  actual byte verification, a separate transaction reparents the task and its
  validated plan to a same-scope run, adds the consumer continuation binding,
  and expires the preparation session's identity map. The test asserts the
  frozen original run identity wins and no binding is created. RED:
  `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py 'tests/test_workspace_task_input_flow.py::test_real_workspace_read_publication_binds_for_consuming_step[sqlite]'`
  — **failed as expected** when only the pre-I/O run/task scalar capture hunk
  was temporarily restored; the changed post-I/O ORM state was accepted.
  GREEN: the same test after restoring the hunk passed on SQLite and on the
  UUID-owned PostgreSQL schema.
- **Replay/batch behavior.** The production flow test now checks an all-existing
  replay returns exact persisted IDs without duplication, mixed-existing/new
  success performs exactly one real binding INSERT and reloads the exact IDs,
  and a later real INSERT failure preserves the existing row, rolls back the
  new row, and leaves unrelated caller work pending and unchanged in storage.
  This includes both successful mixed batch and late refusal coverage.
- **Pre-revoked staging.** Both SQLite and the UUID-owned PostgreSQL staging
  tests now require `read_attempts == []`. The focused combined command:
  `TEST_POSTGRES_URL=postgresql://<redacted>@127.0.0.1:55432/openship_test uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py 'tests/test_workspace_task_input_flow.py::test_real_workspace_read_publication_binds_for_consuming_step[sqlite]' 'tests/test_workspace_task_input_flow.py::test_real_workspace_read_publication_binds_for_consuming_step[postgres]' tests/test_task_input_bindings.py::test_sandbox_refuses_a_revoked_binding_before_reading_input_bytes tests/integration/test_task_input_authority_postgres.py`
  — **19 passed**. Separate broad focused suites passed **84 passed, 1
  skipped**; the safe owned-schema PostgreSQL module passed **16 passed**.

Final lint, format and whitespace checks passed after the regression edits.
The final safe full lane passed as recorded below. Round-5 scoped fixes are
verified; 8E remains unaccepted pending coordinator review/adjudication.

Final safe full lane on the final test tree, with the forbidden module
explicitly ignored:
`PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' uv run python scripts/run_selected_tests.py --full-lane`
— **2,558 passed, 1 skipped** across 8 shards. Final Ruff check,
Ruff format check, and `git diff --check` passed. Round-5 scoped work and its
verification are complete and ready for coordinator review, but 8E remains
**not accepted** pending that review/adjudication.
Repeated contention, saturated-pool behavior, deployed SQLite classification,
composed gateway qualification, and coordinator adjudication remain open.

## Historical evidence — fix round 4 (committed; not current status)

Base `409a61c`. This attempt changed public direct binding to use an independent
owned session and changed the step selector to stage operation bindings in one
session. It is incomplete and **not committed**:

- First reproduced root cause (from `apps/api`):
  `uv run pytest -q tests/test_workspace_task_input_flow.py::test_real_workspace_read_publication_binds_for_consuming_step\[sqlite\]`
  — **failed** after instrumentation observed a binding INSERT and an engine
  `commit`; an independent read found the first input persisted despite the
  later refusal. Inspection confirmed the nested commit was
  `_bind_workspace_read_input` calling public `bind_task_input` inside
  `bind_workspace_reads_for_step`.
- Stage 1 GREEN: that private helper now invokes the shared noncommitting
  `_bind_task_input`; the public operation binder is never called in the step
  batch. The late-failure assertion remains a real INSERT, confirms no commit,
  and confirms the independent database still contains only its pre-existing
  conflicting row.
- Stage 2: step selection now resolves committed operation evidence, captures
  frozen run/task/plan/session/artifact/binding snapshots and verifies every
  selected byte before opening the writer phase. The writer sorts artifacts
  deterministically, calls only the shared private validation/persistence
  primitive, runs the DB-clock lease check after flush and commits once. The
  maintained flow regression exercises two-input success, late refusal after a
  flushed insert, one-commit success, and lease expiry after both inserts. Its
  read/lock instrumentation asserts both byte reads precede authority locking.
- Direct binding tests cover success and refusal while an unrelated caller edit
  remains pending and unchanged. A PostgreSQL-owned-schema equivalent was added.
- Focused safe run:
  `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_workspace_task_input_flow.py tests/test_task_input_bindings.py`
  from `apps/api` — **84 passed, 1 skipped**, one existing SQLAlchemy warning.
- Ruff:
  `uv run ruff check src/openship/runs/tasks/inputs.py tests/test_task_input_bindings.py tests/test_workspace_task_input_flow.py tests/integration/test_task_input_authority_postgres.py`
  and `uv run ruff format --check` on the same four files — passed.
- PostgreSQL module attempt (with the forbidden module explicitly ignored):
  `TEST_POSTGRES_URL=postgresql://127.0.0.1:55432/openship_test uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/integration/test_task_input_authority_postgres.py`
  — initial run **15 passed, 1 failed** because the existing lease-expiry test
  monkeypatch invoked the newly public `bind_task_input`, causing an inner
  commit. The test double now uses the private noncommitting primitive, matching
  production ownership. The specific regression then passed (**1 passed**), and
  a fresh complete owned-schema module run passed (**16 passed**).
- PostgreSQL direct and production step matrix (same explicit forbidden-module
  ignore; password redacted):
  `TEST_POSTGRES_URL=postgresql://<redacted>@127.0.0.1:55432/openship_test uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/integration/test_task_input_authority_postgres.py::test_direct_bind_commits_away_from_caller_state 'tests/test_workspace_task_input_flow.py::test_real_workspace_read_publication_binds_for_consuming_step[postgres]'`
  — **2 passed**. The step test verifies two real INSERTs, one owned commit on
  success, rollback after a real first INSERT on later refusal, expiry after
  both INSERTs, and both byte reads before the first authority lock.
- Bounded repeated contention/staging run (same ignore; password redacted):
  `TEST_POSTGRES_URL=postgresql://<redacted>@127.0.0.1:55432/openship_test uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/integration/test_task_input_authority_postgres.py::test_authority_rows_are_unlocked_during_artifact_byte_read tests/integration/test_task_input_authority_postgres.py::test_lease_expiry_while_waiting_for_task_lock_refuses_without_binding tests/integration/test_task_input_authority_postgres.py::test_staging_rechecks_revocation_and_scope_around_byte_read`
  — **3 passed**.
- Final safe full lane (explicit ignore inherited by all shards):
  `PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' uv run python scripts/run_selected_tests.py --full-lane`
  — **2,558 passed, 1 skipped**, 8 shards, 192.7 seconds. This run started
  after production changes and SQLite regressions were final; the only later
  edit was additional assertions in a `postgres`-marked test, excluded from
  this credential-free lane.
- Implementation and tests committed in `b9500ac`; this report reconciles
  status after that commit. The changes are verified for this round, but 8E
  remains unaccepted pending Terra review. Repeated-contention qualification
  beyond the bounded rerun, saturated-pool behavior, deployed SQLite
  classification, and end-to-end gateway chain remain open.

No claim of 8E acceptance or PostgreSQL contention qualification is made.
V6 remains disabled. Repeated contention, saturated-pool behavior, deployed
SQLite classification, and the end-to-end gateway chain remain open. Migration
trigger suppression has two separate setup windows: one constructs the
pre-upgrade legacy row without identity columns; the other suppresses the
trigger again while creating migration-test pins. Neither setup window proves
trigger enforcement. The migration guard assertions themselves run with the
trigger enabled.

## Historical report status; fix round 3

The sections below are retained as historical evidence; their former
round-2-current status statements are superseded by the committed round-4
evidence above.

The status and residual gaps recorded at that historical point were summarized
in **Fix round 2 (base `2e4405f`)**. Earlier continuation sections are historical
records, not the current gap list; statements there that describe the revocation
case, lock probe, migration guard, or temporal check as absent have been
superseded. In particular, the existing revocation test deletes the binding
after byte verification, not before it; the existing staging scope test is a
bind-path test, not staging evidence.

## Continuation (base `feb1e09`)

Added three requested PostgreSQL regressions to
`apps/api/tests/integration/test_task_input_authority_postgres.py`:

- Artifact marked `unavailable` on a second connection is refused before
  `_verify_artifact_bytes` is called; no task-input binding is persisted.
- A task status changed on a second connection during artifact I/O is observed
  despite the contender's previously loaded ORM instance; no binding persists.
- A contender waits on a held PostgreSQL task row lock until the database-time
  lease expires. It is refused as `lease_lost` after lock acquisition and does
  not persist a binding.

The implementation now refreshes the initial artifact ORM row from the database
before checking readiness, and distinguishes lease expiry from other session
authority changes. The existing SQLite lease assertion was updated to the
precise `lease_lost` code.

### Exact RED / GREEN commands and results

Commands ran from `apps/api`. The disposable endpoint's password is redacted
from this committed report; the command shape, database, module, and results are
preserved.

- **RED — revocation/readiness regression:**
  `TEST_POSTGRES_URL=postgresql://<redacted>@127.0.0.1:55432/openship_test uv run pytest -q tests/integration/test_task_input_authority_postgres.py -x`
  — 3 passed, then failed because the contender's stale artifact instance
  masked the second-connection `unavailable` status (`task_input_changed`
  instead of the expected pre-read `task_input_unavailable`).
- **RED — lease-wait reason:**
  same command — 5 passed, then failed because an expired DB lease was mapped
  to generic `task_input_authority_changed` instead of `lease_lost`.
- **GREEN — focused PostgreSQL module:**
  same command — **6 passed**, one existing SQLAlchemy deprecation warning.
  Rerun after the test lock-wait synchronization refinement: **6 passed**, one
  existing SQLAlchemy deprecation warning.
- **Required full credential-free API lane, final run:**
  `uv run python scripts/run_selected_tests.py --full-lane`
  — **2,558 passed, 1 skipped, 0 failed** across 8 shards in 194.2 seconds.
  An earlier run exposed the expected SQLite assertion change (`lease_lost`);
  that assertion was updated and the full lane rerun passed.
- **Lint and whitespace:**
  `uv run ruff format tests/integration/test_task_input_authority_postgres.py`
  — 1 file reformatted.
  `uv run ruff check tests/integration/test_task_input_authority_postgres.py tests/test_task_input_bindings.py src/openship/runs/tasks/inputs.py`
  — passed.
  `git diff --check` — passed.

The task/plan-lock lease test proves refusal after a real PostgreSQL row-lock
wait and checks the DB lease at the post-lock admission check. It does not
constitute independent transaction review. PostgreSQL contention qualification
remains **open**, pending independent review.

The stale identity-map mutation regression passed in the first focused run
after being added; no failing behavior was observed for that case. Broader 8E
gaps listed below remain open.

## Continuation status

This continuation did not add the remaining contention cases. The fresh reruns
below confirm the existing two-test module and credential-free lane only; they
do not close the open 8E qualification matrix.

- Fresh owned-schema PostgreSQL module:
  `TEST_POSTGRES_URL=postgresql://<redacted>@127.0.0.1:55432/openship_test uv run pytest -q tests/integration/test_task_input_authority_postgres.py -x`
  from `apps/api` — **2 passed**, one pre-existing SQLAlchemy deprecation warning.
- Fresh full credential-free API lane:
  `uv run python scripts/run_selected_tests.py --full-lane`
  from `apps/api` — **2,558 passed, 1 skipped, 0 failed**, across 8 shards.

No additional RED/GREEN cycle was performed in this continuation because no
new regression test or production behavior was added.

Added `apps/api/tests/integration/test_task_input_authority_postgres.py`. Its
fixture creates a UUID-named schema, sets a schema-only `search_path`, runs the
current Alembic head there, and drops only that schema after validating its
owned-name pattern. The fixture never creates or drops a database and does not
use the prohibited fixed-database fixture.

The integration test drives `bind_task_input` against real PostgreSQL. During
artifact byte verification, a second session changes the task's persisted plan
digest. The binding then refuses the changed authority, and a fresh session
confirms that no binding row survived. This confirms the tested byte-I/O window
is not held under the task authority row lock: the concurrent update commits
before the binder proceeds to its post-I/O locked revalidation.

No production behavior was changed. The result is not a complete 8E
qualification: the cases listed under residual gaps below remain open. In
particular, PostgreSQL contention qualification is **not passed** and requires
independent transaction review.

## Exact RED / GREEN commands and results

Commands ran from `apps/api`.

- **Initial test invocation (RED attempt):**
  `TEST_POSTGRES_URL=postgresql://<redacted>@127.0.0.1:55432/openship_test uv run pytest -q tests/integration/test_task_input_authority_postgres.py -x`
  — failed, but the first failure was in the test's refusal-detail assertion
  (`detail` was a validation-error list), not a behavior failure. After making
  the regression assert the intended `HTTPException`, the next run exposed a
  fixture SQL table-name error (`tasks` instead of `task_records`); that was
  corrected in the test.
- **Post-correction PostgreSQL GREEN:**
  `TEST_POSTGRES_URL=postgresql://<redacted>@127.0.0.1:55432/openship_test uv run pytest -q tests/integration/test_task_input_authority_postgres.py -x`
  — **2 passed**, 1 existing SQLAlchemy deprecation warning. One test checks
  cleanup refuses a schema outside the owned namespace; the PostgreSQL test uses the authorized
  disposable endpoint and only the test's UUID-owned schema.
- **Final owned-schema module rerun after marker scoping:**
  same command — **2 passed**, 1 existing SQLAlchemy deprecation warning.
- **Hook-selection regression:**
  the first two commit-hook attempts selected the integration file but excluded
  every test as `postgres`, yielding exit 5 (first **1 deselected**, then
  **2 deselected**). The module-level marker was narrowed to the PostgreSQL
  race test; the schema-ownership cleanup regression is now credential-free
  and the API hook can select it.
- **Required full credential-free API lane:**
  `uv run python scripts/run_selected_tests.py --full-lane`
  — **2,558 passed, 1 skipped, 0 failed** across 8 shards.
- **Lint / format / whitespace:**
  `uv run ruff check tests/integration/test_task_input_authority_postgres.py`
  — passed.
  `uv run ruff format --check tests/integration/test_task_input_authority_postgres.py`
  — 1 file already formatted.
  `git diff --check` — passed.

The first Ruff format check found formatting differences; `uv run ruff format
tests/integration/test_task_input_authority_postgres.py` corrected them, and
the checks above were rerun successfully.

## Temporal guarantee

The implementation's binding check establishes lease validity using database
time after authority/resource lock acquisition. This report does not claim
lease validity at an arbitrary later point. The intended guarantee is validity
at the controlled authority commit boundary; a dedicated lock-wait/expiry
regression is still required to establish that timing on PostgreSQL. Until then,
the temporal guarantee is an open qualification item, not a proven result.

## Residual gaps

This test does **not** yet exercise the full required matrix:

- No real two-connection session-claim replacement (owner/fence takeover) test.
  A closed-session-during-I/O case was added in the continuation below, but
  does not qualify concurrent claim replacement semantics.
- No lease-expiry-during-lock-wait test proving PostgreSQL database time is
  checked after all relevant locks and immediately before a controlled commit.
- No PostgreSQL binding-revocation-before-byte-read test.
- No stale identity-map regression after concurrent binding/session mutation on
  this integration path.
- No staging comparison-to-lock scope-change test.
- No independent staging dispatch assertion that an authority loser cannot
  publish or dispatch.
- The no-row-lock-during-byte-read evidence is limited to the bind path and the
  concurrent task-digest update described above; storage staging's lock state
  was not independently inspected.
- Rollback/no-binding is asserted for this plan-change refusal, but no injected
  PostgreSQL failure after a flushed binding insert was tested here.
- Migration upgrade ran to head on an empty owned schema; populated-data
  upgrade/downgrade guards were not tested by this module.
- No multi-iteration/repeated contention run was performed.
- No independent transaction review has occurred.
- Session takeover, lease expiry after lock wait, revocation-before-byte-read,
  stale identity map, staging scope-change, staging no-row-lock evidence,
  injected post-flush rollback, and populated migration upgrade/downgrade
  guards remain unqualified. These are not implied by the passing full lane.

The schema was cleaned up by the fixture. The fixed-database integration test,
live/paid calls, production database, push, merge, and deployment were not used.
The coordinator-owned plan remains untouched by this task; the pre-existing
plan modification was present before work began and was not staged.

## Fix round 1 (base `e6576b5`)

### Addressed in this round

- **Lock order:** `bind_task_input` now locks a matching `TaskInputBinding`
  before its `Artifact`, matching the staging path's binding-then-artifact
  resource order. Scope/session/run/task/plan locks remain earlier in the
  canonical order.
- **No-row-lock probe:** the byte-read regression now captures
  `pg_backend_pid()` from the binder's own session before verification and
  inspects that PID from a separate observer connection. It checks relation
  locks (including `RowShareLock`) and tuple locks; it no longer checks the
  observer's PID or only heavyweight relation locks.
- **Lease reason:** admission distinguishes a missing/replaced owner from an
  expired lease, and binding maps only the explicit expired-lease error to
  `lease_lost`.
- **Temporal wording:** the binding code comments now state that the lease is
  checked at the binding decision/controlled write boundary, while the caller
  owns commit; no arbitrary later commit or dispatch validity is promised.
- **Migration evidence:** the populated migration regression documents that
  trigger suppression is only to construct a pre-planning045 legacy row whose
  identity columns did not exist. The populated guard checks and downgrade
  refusal are performed with enforcement enabled.

### Exact RED / GREEN commands and results

- **RED attempt — corrected binder-PID probe:**
  `TEST_POSTGRES_URL=postgresql://<redacted>@127.0.0.1:55432/openship_test uv run pytest -q tests/integration/test_task_input_authority_postgres.py::test_authority_rows_are_unlocked_during_artifact_byte_read -x`
  — failed before reaching the lock assertion due to an existing naive/aware
  datetime comparison in lease admission. This established a real failure but
  did not yet test the lock assertion.
- **GREEN — binder-PID probe after database-side lease comparison:** same
  command — **1 passed**, one pre-existing SQLAlchemy deprecation warning.
- **GREEN — owned-schema PostgreSQL module:**
  `TEST_POSTGRES_URL=postgresql://<redacted>@127.0.0.1:55432/openship_test uv run pytest -q tests/integration/test_task_input_authority_postgres.py -x`
  — **12 passed**, one pre-existing SQLAlchemy deprecation warning. Includes
  binding deletion during byte verification; the binder refuses and does not
  recreate the revoked row, and verifies the lease query runs before the new
  binding is attached to the session.
- **Required full credential-free API lane:** `uv run python
  scripts/run_selected_tests.py --full-lane` — **2,558 passed, 1 skipped,
  0 failed** across 8 shards in 290.7 seconds.

### Residual gaps — PostgreSQL qualification remains open

This round does **not** close all eight review findings or qualify 8E:

- The scope-change regression changes session epoch in the binding path; there
  is no real staging comparison-to-lock race test.
- The binder lock probe is corrected and passes, but staging's byte-read lock
  state has not been independently tested.
- Lease validity is not guaranteed at the caller-owned transaction's eventual
  commit or at later dispatch; the controlled binding decision is the stated
  boundary. A commit immediately following the helper return is not enforced by
  this API.
- The migration fixture's legacy-row setup bypass remains necessary because the
  old schema did not have the new identity columns; it is not evidence that the
  trigger itself was bypassed during the guard assertions.
- No independent transaction review has occurred. PostgreSQL contention
  qualification remains **open**, not passed.

### Follow-up evidence and remaining work

- Binding revocation is now exercised directly: a persisted binding is deleted
  on a second connection during byte verification; the binder refuses and does
  not recreate it. RED:
  `TEST_POSTGRES_URL=postgresql://<redacted>@127.0.0.1:55432/openship_test uv run pytest -q tests/integration/test_task_input_authority_postgres.py::test_binding_revocation_during_byte_read_refuses_without_recreating_binding -x`
  — failed because no refusal occurred. GREEN: same command — **1 passed**.
- Ownership replacement has its own reason-code regression. RED:
  `TEST_POSTGRES_URL=postgresql://<redacted>@127.0.0.1:55432/openship_test uv run pytest -q tests/integration/test_task_input_authority_postgres.py::test_claim_ownership_change_during_artifact_io_is_not_reported_as_expiry -x`
  — observed `lease_lost` instead of `task_input_authority_changed`. GREEN:
  same command — **1 passed**.
- The lease-check/autoflush regression was added after a RED run observed the
  pending binding in the session during the database-clock check. The fix checks
  the lease before constructing/attaching the binding, because assigning its
  artifact relationship can cascade the binding into the session. GREEN:
  `TEST_POSTGRES_URL=postgresql://<redacted>@127.0.0.1:55432/openship_test uv run pytest -q tests/integration/test_task_input_authority_postgres.py::test_lease_check_does_not_autoflush_pending_binding -x`
  — **1 passed**.
- Final focused owned-schema module:
  `TEST_POSTGRES_URL=postgresql://<redacted>@127.0.0.1:55432/openship_test uv run pytest -q tests/integration/test_task_input_authority_postgres.py -x`
  — **12 passed**, one existing SQLAlchemy deprecation warning, before the
  final lock-probe query expansion. The corrected binder-lock case was rerun
  separately and passed (**1 passed**, same warning).
- The earlier residual-gap statements above are historical at the time of the
  first report edit. The direct binding-revocation case is now covered and the
  lease-reason case is fixed. Still open: a real staging comparison-to-lock
  scope-change regression, staging-path lock-state evidence, and enforcement of
  the lease check at an owned commit boundary (the current public binder still
  returns within a caller-owned transaction). PostgreSQL qualification remains
  open pending these gaps and independent review.
- A final guard regression verifies the database-clock lease query runs before
  a pending binding can autoflush:
  `TEST_POSTGRES_URL=postgresql://<redacted>@127.0.0.1:55432/openship_test uv run pytest -q tests/integration/test_task_input_authority_postgres.py::test_lease_check_does_not_autoflush_pending_binding -x`
  — **1 passed**, one existing SQLAlchemy deprecation warning. This narrows the
  controlled-write timing but does not move transaction commit ownership into
  the binder.

## Continuation (base `7361369`)

Added a UUID-owned-schema PostgreSQL case,
`test_session_takeover_during_artifact_io_refuses_without_binding`. It closes
the active conversation session on an independent connection during verified
artifact I/O, then asserts binding refusal and that no binding row remains.
The exact focused command was:

`TEST_POSTGRES_URL=postgresql://<redacted>@127.0.0.1:55432/openship_test uv run pytest -q tests/integration/test_task_input_authority_postgres.py -x`

Result: **3 passed**, one existing SQLAlchemy deprecation warning. The added
test passed on its first run because current code already refuses the closed
session; no production behavior changed, so this is not claimed as a RED/GREEN
implementation cycle.

The required full lane was started with
`uv run python scripts/run_selected_tests.py --full-lane`. A foreground attempt
timed out at 120 seconds (exit 143). The background rerun completed
successfully: **2,558 passed, 1 skipped, 0 failed** across 8 shards in 196
seconds. This continuation does not establish the takeover,
lease-wait timing, revocation-before-read, stale ORM state, staging scope race,
staging lock state, injected post-insert rollback, or populated migration
guard requirements specified by 8E. Independent transaction review is also
outstanding. PostgreSQL contention remains open.

## Fix round 2 (base `2e4405f`)

### Addressed

- Added a PostgreSQL regression proving the final DB-clock lease check does not
  autoflush a pending `TaskInputBinding`. The previous order added the ORM row
  before the lease query; that query's implicit autoflush inserted the binding
  before authority was checked. The row is now added only after that check.
- The existing consistent binding-before-artifact lock order, binder-PID
  observer, explicit lease reason distinction, and populated-migration guard
  setup remain as described in Fix round 1. Migration trigger suppression is
  used only to construct the legacy pre-upgrade row with identity columns
  cleared; migration upgrade guard and downgrade refusal assertions run with
  the trigger enabled. This is not evidence that the trigger itself was
  exercised during legacy-row construction.

### Exact RED / GREEN commands and results

From `apps/api`:

- **RED — autoflush regression:**
  `TEST_POSTGRES_URL=postgresql://<redacted>@127.0.0.1:55432/openship_test uv run pytest -q tests/integration/test_task_input_authority_postgres.py::test_lease_check_does_not_autoflush_pending_binding -x`
  — **1 failed**, as expected: a pending binding was present at the lease check.
- **GREEN — focused owned-schema PostgreSQL module:**
  `TEST_POSTGRES_URL=postgresql://<redacted>@127.0.0.1:55432/openship_test uv run pytest -q tests/integration/test_task_input_authority_postgres.py -x`
  — **12 passed**, one existing SQLAlchemy deprecation warning.
- **Required full credential-free API lane:**
  `uv run python scripts/run_selected_tests.py --full-lane`
  — **2,558 passed, 1 skipped, 0 failed** across 8 shards in 196.1 seconds.

### Current residual gaps; qualification remains open

- Binding revocation is still performed after byte verification. The required
  assertion that a revoked binding is refused before byte reads is not met.
- The session-epoch scope test calls `bind_task_input`, not the staging path;
  staging comparison-to-lock scope-change behavior remains unqualified.
- The lock-state probe establishes binder-path row-lock evidence only. Staging
  has no independent no-row-lock evidence.
- Lease expiry contention holds only a task row lock (not a task/plan lock
  pair). It establishes refusal after that task-lock wait, but does not prove
  the final lease check is immediately before a controlled commit. The DB-clock
  check precedes insert/flush and the caller-owned commit; validity at the
  later commit or dispatch is not guaranteed.
- No independent transaction review has occurred. PostgreSQL contention
  qualification remains **open**, not passed.

Other prior tests cover plan mutation, session/claim changes, stale task ORM
state, rollback after binding flush, and populated migration backfill/downgrade
guards. They do not close the gaps above or imply full 8E qualification.

## Fix round 3 (base `67ad5e8`)

### Changes and verification

- Added a second, pre-storage-read binding identity lookup. If a binding existed
  at the first admission lookup and is revoked before byte verification starts,
  direct binding now refuses with `task_input_authority_changed` without reading
  artifact bytes or recreating the row.
- Added a PostgreSQL staging race against the operation-pin resolver used by
  dispatch. The test calls the production `resolve_operation_input_pins`
  resolver; it does not drive a complete external gateway invocation. A binding
  already deleted before staging's pre-read pin validation
  causes zero reads. In a separate read-window case, deletion during the read
  cannot undo that read but staging refuses at locked post-read validation and
  returns no `PreparedFiles`. A session epoch change in that same staging
  read-window is refused as `task_input_session_changed`. The staging
  connection's own `pg_backend_pid()` has no write/row-lock relation mode on
  task, run-job, session, operation, or binding tables during the blocked read;
  a concurrent session update also succeeds.
- Added the direct-path temporal caveat to the module docstring and added a
  database-clock ownership/lease check as the last query before the owned
  workspace-read path commits. An owned-path PostgreSQL regression expires the
  lease after the flushed binding insert and proves the wrapper refuses and
  rolls back without a binding row.

### Exact RED / GREEN commands

From `apps/api`:

- **RED — pre-read revocation (initial regression setup):**
  `TEST_POSTGRES_URL=postgresql://<redacted>@127.0.0.1:55432/openship_test uv run pytest -q tests/integration/test_task_input_authority_postgres.py::test_binding_revoked_before_byte_read_refuses_without_recreating_binding -x`
  — **1 failed**, because no refusal occurred and the test observed byte
  verification. The final regression injects revocation between the first and
  second binding lookup.
- **GREEN — pre-read revocation regression:**
  same command — **1 passed**, one existing SQLAlchemy deprecation warning.
- **RED — owned commit-boundary lease regression:**
  `TEST_POSTGRES_URL=postgresql://<redacted>@127.0.0.1:55432/openship_test uv run pytest -q tests/integration/test_task_input_authority_postgres.py::test_owned_workspace_binding_rechecks_expired_lease_before_commit -x`
  — **1 failed**, as expected: no refusal occurred after the lease expired
  between binding flush and the wrapper's commit.
- **GREEN — owned commit-boundary lease regression:**
  same command — **1 passed**, one existing SQLAlchemy deprecation warning.
- **GREEN — PostgreSQL staging revocation/scope/lock regression:**
  `TEST_POSTGRES_URL=postgresql://<redacted>@127.0.0.1:55432/openship_test uv run pytest -q tests/integration/test_task_input_authority_postgres.py::test_staging_rechecks_revocation_and_scope_around_byte_read -x`
  — **1 passed**, one existing SQLAlchemy deprecation warning.
- **GREEN — complete owned-schema module:**
  `TEST_POSTGRES_URL=postgresql://<redacted>@127.0.0.1:55432/openship_test uv run pytest -q tests/integration/test_task_input_authority_postgres.py -x`
  — **15 passed**, one existing SQLAlchemy deprecation warning.
- **Lint/format/whitespace:**
  `uv run ruff format src/openship/runs/tasks/inputs.py tests/integration/test_task_input_authority_postgres.py`
  — 2 files reformatted.
  `uv run ruff check src/openship/runs/tasks/inputs.py tests/integration/test_task_input_authority_postgres.py`
  — passed. `git diff --check` — passed.
- **Required full credential-free API lane, with the forbidden integration
  module explicitly excluded for every shard via inherited pytest options:**
  `PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' uv run python scripts/run_selected_tests.py --full-lane`
  — **2,558 passed, 1 skipped, 0 failed** across 8 shards in 193.3 seconds.
  Each child pytest command inherited the explicit `--ignore` option, so the
  prohibited fixed-database module was neither selected nor collected. The
  earlier unsafe invocation was interrupted with exit 143 before completion
  and is not counted as evidence.

### Residual gaps; PostgreSQL contention qualification remains open

- The direct public `bind_task_input` API remains caller-transaction-owned: its
  lease guarantee is at its decision point only, not a later caller commit or
  dispatch. It does not satisfy the plan's owned-transaction/controlled-commit
  requirement for direct binding; caller sessions are intentionally not
  committed implicitly because doing so could commit unrelated caller work.
- The owned workspace-read path performs the final DB-clock lease/ownership
  validation after binding flush and immediately before its own commit. This
  establishes validity at that final validation point; it is not a mathematical
  guarantee at the commit instant or after commit.
- The staging regression uses the real operation-pin resolver and maintained
  staging function, but not a complete gateway dispatch transaction that
  creates/persists the operation row. That end-to-end dispatch production of
  pins remains unqualified.
- PostgreSQL contention qualification remains **open**, pending the required
  independent review. No contention claim is considered passed.
