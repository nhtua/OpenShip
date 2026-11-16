# Task 8E Q2 qualification report

## Result and scope

Q2 adds tests for real bounded-pool exhaustion and installed-runtime local SQLite
committed-read behavior. No production source or coordinator-owned report/plan
was changed. This does not claim overall 8E acceptance, independent Terra
acceptance, deployment verification, or completion of the other 8E/8D3/8F
gates.

## Pool exhaustion

`tests/test_task_input_committed_read_pool.py` uses a real SQLAlchemy QueuePool
with `pool_size=1`, `max_overflow=0`, and `pool_timeout=0.25`; the caller holds
the one checked-out connection. `_independent_session` then attempts the actual
second checkout and refuses with exact code
`task_input_committed_read_unavailable` and the safe actionable pool-capacity
message. There is no mocked `connect`, synthetic timeout, or elapsed-time
threshold assertion.

The caller has an actually flushed, uncommitted sentinel row and a pending ORM
edit. The test checks caller activity and connection usability after refusal,
then rolls back as the caller's owner, verifies an independent session cannot
see the sentinel/edit, and checks `QueuePool.checkedout()` plus pool checkout/
checkin events for clean returns. It repeats this sequence three times per test.
The same test runs with file SQLite and against the authorized PostgreSQL
endpoint, each PostgreSQL invocation creating and ownership-pattern-checking a
fresh UUID schema only. No database create/drop is performed.

This exercises the maintained committed-evidence acquisition helper. The
public binding API is not separately driven through a saturated pool in this
test; assertions about storage reads/new bindings/owned commits at that public
boundary therefore remain outside the direct test evidence. The helper refuses
before yielding an evidence session; the public caller's later owned-write
block is downstream of this preflight in the current implementation. This
limited helper-level result is not represented as full binding-path proof.

## SQLite runtime classification

Installed runtime observed in `apps/api`:

- Python `3.13.7`; SQLAlchemy `2.1.3`.
- Python `sqlite3` module `2.6.0`, SQLite runtime `3.50.4`, DBAPI
  `sqlite3.Connection`.
- PostgreSQL driver evidence for the pool run: psycopg `3.3.6`, DBAPI module
  `psycopg`, libpq driver version integer `180006`.

The tests create temporary private-cache file SQLite databases. The repository-
equivalent default file-engine construction produces a real `QueuePool`
(`size=5`, `max_overflow=10`); the alternate explicit pool is `NullPool`.
Connections use `check_same_thread=False`, and the repository's SQLite
foreign-key connect behavior is applied and checked as `PRAGMA foreign_keys=1`.
On actual distinct caller/evidence DBAPI connections, both pools observed
`PRAGMA read_uncommitted=0`; a committed row was visible to the evidence
session, while the caller's flushed uncommitted row and pending edit were not.
Caller transaction state remained active and the caller connection remained
usable; the helper did not commit or roll back caller work.

Existing refusal tests were rerun for explicit shared-cache plus
`read_uncommitted=1`, custom creator hiding shared cache, and connection-bound
Session. These reject with the committed-read-unavailable path and retain
caller state. They supplement, rather than replace, the real-connection
private-cache and pool tests. A heuristic check of URL/creator/PRAGMA cannot
prove all possible SQLite cache arrangements; custom wrappers and environmental
runtime differences beyond these cases remain uncertainty.

This is local installed-runtime evidence only. The repository's configured
default database is PostgreSQL; no deployed SQLite environment was accessed or
qualified.

## Verification

Commands were run from `apps/api`. Every pytest command explicitly ignored
`tests/integration/test_tool_admission_postgres.py`; it was never run, collected,
or cleaned.

- `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_task_input_committed_read_pool.py -k 'not postgres'`
  — **3 passed, 1 deselected**.
- `TEST_POSTGRES_URL=<authorized endpoint, supplied only in process environment> uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_task_input_committed_read_pool.py`
  — **4 passed** (SQLite and PostgreSQL matrix).
- Three separate bounded PostgreSQL saturation invocations of
  `test_saturated_queuepool_refuses_without_disturbing_caller[postgres]`
  — **1 passed each**. Each used a fresh UUID-owned schema.
- `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_workspace_task_input_flow.py::test_shared_cache_read_uncommitted_is_refused_without_rolling_back_pending_work tests/test_workspace_task_input_flow.py::test_custom_shared_cache_sqlite_creator_is_refused tests/test_workspace_task_input_flow.py::test_connection_bound_session_refuses_without_independent_commit_boundary`
  — **3 passed**.
- Focused combined rerun of the new pool module and the three existing SQLite
  refusal tests — **6 passed, 1 skipped** (PostgreSQL parameter skipped without
  the endpoint in that credential-free command).
- `PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' uv run python scripts/run_selected_tests.py --full-lane`
  — **2,561 passed, 2 skipped**, 8 shards; all exited successfully.
- `uv run ruff check tests/test_task_input_committed_read_pool.py`,
  `uv run ruff format --check tests/test_task_input_committed_read_pool.py`,
  and `git diff --check` — passed after formatting.

Pytest emitted the existing SQLAlchemy declarative-base deprecation warning.
The full lane also reported its existing shard warnings. No test failure exposed
a production defect; no production edit was made.
