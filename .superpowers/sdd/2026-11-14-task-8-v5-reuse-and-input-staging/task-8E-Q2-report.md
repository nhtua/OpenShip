# Task 8E Q2 qualification report

## Current status

Q2's tests-only fix round 1 strengthens the evidence gaps identified in the
independent review. No production code or coordinator-owned document was
changed. Q2 is not represented as overall 8E acceptance; Terra review and the
remaining 8E, 8D3, and 8F gates remain open.

## Corrected assertions and limits

### Saturated pool and public binding

`tests/test_task_input_committed_read_pool.py` exercises a real bounded
`QueuePool` (`pool_size=1`, `max_overflow=0`, `pool_timeout=0.25`) with the
caller holding the sole connection. It covers file SQLite and PostgreSQL via
fresh UUID-owned schemas. No `connect` mock or synthetic timeout is used.
Three cycles per saturation test check the exact
`task_input_committed_read_unavailable` code, actionable pool-capacity message,
generous 10-second completion ceiling, checkout/checkin balance, returned pool
capacity, and successful independent reads after caller-owned rollback.

Before helper refusal, the caller flushes an actual sentinel row and changes a
separate committed ORM row without flushing that edit. Before the caller
voluntarily rolls back, assertions now verify in that same transaction:

- Session is active and still uses the original caller connection.
- ORM state holds the exact pending edit.
- ORM scalar queries see the persisted base value and flushed sentinel; the
  pending edit is checked separately on the ORM object for its exact value.
- Raw SQL in that transaction sees the prior persisted value for the unflushed
  edit.
- The caller connection remains usable.

After caller-owned rollback, a new session sees only the original committed
value, and the pool has no leaked checkout.

The supported-pool `:memory:` branch is also tested with standard SQLAlchemy
creators and each of `QueuePool` and `NullPool`, `read_uncommitted=0`. It proves
the pool type and standard SQLAlchemy creator, captures the actual evidence
DBAPI connection at checkout, checks it is distinct from the held caller
connection, and inspects `PRAGMA database_list` on that evidence connection to
confirm the main filename is empty. The helper refuses with the exact
committed-read-unavailable code and private-cache-file message. The caller-local
table is created on its held connection: the setup deliberately has no
committed seed because a NullPool `:memory:` checkout has a separate database.
It checks a flushed sentinel, a separate flushed row with an unflushed ORM edit,
the persisted base values via scalar/raw SQL, active/usable caller state, and no
owned Session commit/rollback before caller cleanup.

A separate public `bind_workspace_read_input` saturation test uses a real
persisted task, claim, artifact, and successful workspace-read operation. It
asserts exact refusal before any `LocalArtifactStore.open_verified` call, before
any non-caller Session commit/rollback, and before any binding row appears. It
also checks the caller sentinel/edit and raw persisted value before caller
cleanup, then confirms no binding after cleanup. This public-entry test is local
file SQLite; PostgreSQL qualification directly exercises the maintained
`_independent_session` acquisition helper, not a PostgreSQL public binding path.

### SQLite classification and refusal evidence

The file-SQLite success matrix constructs a repository-equivalent private-cache
file engine without a forced pool class, and separately constructs one with
`NullPool`. Each test holds actual, distinct caller/evidence DBAPI connections.
Both connections are checked in place for `PRAGMA foreign_keys=1` and
`PRAGMA read_uncommitted=0`. A committed row is visible to evidence; a flushed
uncommitted sentinel and a distinct unflushed ORM edit are not. Caller state is
checked before owner rollback. Default file SQLite pool behavior is asserted
as `QueuePool`, size 5, overflow 10; NullPool is explicit. Both use
`check_same_thread=False`.

The following refusal cases now check actual caller pending rows and the
in-memory edit before caller cleanup, with raw SQL confirming the persisted
pre-edit value where meaningful:

- Explicit shared-cache file URL with `read_uncommitted=0`.
- Private-cache file URL with `read_uncommitted=1` (separate test; not combined
  with the shared-cache condition).
- Custom creator hiding a shared-cache in-memory URI.
- Connection-bound caller Session.
- In-memory shared-connection `StaticPool` through the maintained public step
  binding entry.

The PostgreSQL fixture's `try/finally` now begins before schema creation and
covers subsequent engine construction and metadata setup. Cleanup requires a
successful-create flag plus a strict UUID-owned schema-name match, disposes a
scoped engine only if created, and never drops a database. A PostgreSQL
setup-failure regression injects a metadata setup exception and verifies
`to_regnamespace` finds no remaining owned schema.

The earlier tests did not assert the flushed sentinel or exact pending edit
before owner rollback; their passing results therefore did not establish those
properties. The strengthened assertions pass against the current guards. The
initial test-fixture failures during Q2 fix round 1 were setup defects, not
production behavior failures:

1. Public fixture PRAGMA check observed `foreign_keys=0`; its custom SQLite
   engine had omitted the repository-equivalent connect hook. The test now
   installs and checks the hook before schema creation.
2. Public fixture setup hit a real FK integrity error because it assigned an
   originating operation ID before inserting that operation. The valid
   operation is now committed first.
3. A later post-cleanup assertion tried to reload an expired task ID through
   the still-open one-connection caller Session and correctly timed out. The
   test now captures the scalar task ID before saturation.

None of these is counted as a production defect. No classifier was weakened.
SQLite URL/creator/PRAGMA classification is still heuristic, not universal
proof of every possible cache wrapper or runtime configuration.

## Installed-runtime and deployment scope

Runtime observed in `apps/api`: Python `3.13.7`; SQLAlchemy `2.1.3`; Python
`sqlite3` module `2.6.0`; SQLite runtime `3.50.4`; DBAPI `sqlite3.Connection`.
PostgreSQL driver evidence: psycopg `3.3.6`, DBAPI module `psycopg`, libpq
version integer `180006`.

Current Context7 SQLAlchemy pooling docs describe QueuePool's bounded
`pool_size`/`max_overflow` and timeout behavior, public checkout/checkin pool
events, SQLite file-engine QueuePool defaults, and StaticPool's single shared
connection. Those references guided the tests; the results above come from
actual local runtime connections.

The repository default database is PostgreSQL. The SQLite results are local
installed-runtime evidence only; no deployed SQLite or other external
environment was accessed.

## Verification

Commands below ran from `apps/api`. Every pytest invocation explicitly ignores
`tests/integration/test_tool_admission_postgres.py`; that forbidden module was
never run, collected, or cleaned. PostgreSQL endpoint credentials were supplied
only through the process environment and are omitted here.

- `TEST_POSTGRES_URL=<authorized endpoint, process environment only> uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_task_input_committed_read_pool.py`
  — **8 passed**. Includes SQLite/PostgreSQL pool matrix and the owned-schema
  setup-failure cleanup regression.
- `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_task_input_committed_read_pool.py::test_memory_sqlite_supported_pool_refuses_after_real_private_cache_classification`
  — **2 passed** (standard creator, QueuePool and NullPool).
- Two additional separate invocations of
  `TEST_POSTGRES_URL=<authorized endpoint, process environment only> uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py 'tests/test_task_input_committed_read_pool.py::test_saturated_queuepool_refuses_without_disturbing_caller[postgres]'`
  — **1 passed each**. Together with the module run, three independent
  PostgreSQL runs used fresh UUID-owned schemas; each test itself repeats three
  saturation/refusal/cleanup cycles.
- `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_workspace_task_input_flow.py::test_unsafe_sqlite_visibility_refused_with_actual_pending_rows tests/test_workspace_task_input_flow.py::test_custom_shared_cache_sqlite_creator_is_refused tests/test_workspace_task_input_flow.py::test_connection_bound_session_refuses_without_independent_commit_boundary tests/test_workspace_task_input_flow.py::test_shared_connection_engine_refuses_before_owned_binding_session`
  — **5 passed**. This explicitly includes the StaticPool regression.
- `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_task_input_committed_read_pool.py -k 'not postgres' tests/test_workspace_task_input_flow.py::test_unsafe_sqlite_visibility_refused_with_actual_pending_rows tests/test_workspace_task_input_flow.py::test_custom_shared_cache_sqlite_creator_is_refused tests/test_workspace_task_input_flow.py::test_connection_bound_session_refuses_without_independent_commit_boundary tests/test_workspace_task_input_flow.py::test_shared_connection_engine_refuses_before_owned_binding_session`
  — **11 passed, 2 deselected** (PostgreSQL-only cleanup case and PostgreSQL
  fixture parameter excluded by `-k`).
- `PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py -rs' uv run python scripts/run_selected_tests.py --full-lane`
  — **2,565 passed, 2 skipped**, all 8 shards exited successfully. Skip
  identities/reasons were confirmed by repeating those same eight shard commands
  with `-rs`:
  - `tests/integration/test_task10_migration_postgres.py:27` — `TEST_POSTGRES_URL
    is required for PostgreSQL migration evidence`.
  - `tests/test_task_input_committed_read_pool.py` PostgreSQL fixture parameter
    — `TEST_POSTGRES_URL is
    required for PostgreSQL coverage`.
- `uv run ruff check tests/test_task_input_committed_read_pool.py tests/test_workspace_task_input_flow.py`,
  `uv run ruff format --check tests/test_task_input_committed_read_pool.py tests/test_workspace_task_input_flow.py`,
  and `git diff --check` — passed.

The pytest runs emitted the existing declarative-base deprecation warning and
other dependency/test-suite warnings. These results qualify only the listed
local tests and safe lane; they do not establish overall 8E acceptance.
