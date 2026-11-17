# 8E-Q5 round 2 — deployed SQLite committed-evidence classification

**Status: round-2 evidence completed; no claim of 8E overall, 8F, or parent
Task 8 acceptance.** This round changed tests and this report only. There is no
production-source change relative to `13b9786`.

## Engine shape and environment boundary

`apps/api/tests/test_task_input_deployed_engine.py` mirrors
`apps/api/src/openship/database/session.py:6-13`: `create_engine(url)`, the
SQLite connect listener enabling `PRAGMA foreign_keys=ON`, and
`sessionmaker(autocommit=False, autoflush=False, bind=engine)`.

The plain file URL using the default engine options produced `QueuePool`. The
guard passed, used a different DBAPI connection from the caller, reported
`read_uncommitted=0` on that evidence connection, and returned the committed
row without exposing the caller's pending insert.

For the shared-cache memory URI, direct observation on the installed SQLite /
SQLAlchemy was:

```text
url: sqlite:///file%3Aprobe-c1d87012b8c34a7db807fba9ef3b7d88?cache=shared&mode=memory&uri=true
pool: QueuePool
database_list: [(0, 'main', '')]
caller ru before: 0
reader ru: 1
caller driver id: 140221909922288
reader driver id: 140221910308304
dirty reader observed: 'dirty-visible'
```

That experiment explicitly enabled `read_uncommitted=1` on the distinct raw
reader. It **did read** the caller's uncommitted row. In the maintained test,
the reader's pragma is reset to zero before return to the pool. An event on the
guard's subsequent evidence checkout observed a distinct DBAPI connection with
`read_uncommitted=0`; `_independent_session` then raised the structured
`task_input_committed_read_unavailable` refusal and yielded no evidence session
because the shared-cache URL is refused. The test separately asserts the dirty
reader's observed value, the checkout identity/pragma, the exact refusal, and
that rollback leaves no row.

The installed library's **default** `create_engine` pool for a `mode=memory`
shared-cache URI was separately observed as `SingletonThreadPool` (with a
SQLAlchemy deprecation warning). The hazard test explicitly uses `QueuePool`
with the same foreign-key connect listener and sessionmaker binding to obtain
two physically distinct connections and exercise the dirty-reader hazard and
the SQLite shared-cache refusal branch. This makes clear which pool shape is
being observed rather than attributing QueuePool to that default memory URL.
The default memory URL would be refused earlier by the guard's unsupported
pool-class branch.

The file-backed `NullPool` case is safe: the test demonstrates distinct DBAPI
connections over the same file and the committed-only evidence view. This
matches the coordinator's ruling and the accepted
`test_file_sqlite_real_connections_provide_committed_only_view[NullPool]`
regression. No blanket `NullPool` refusal was introduced. The unsafe shared
cache shape is refused by its SQLite configuration check.

No live deployed SQLite instance was observed. `Settings.database_url` defaults
to PostgreSQL at `apps/api/src/openship/config.py:131`; the tests classify
SQLite engine shapes only and do not claim the product runs on SQLite.

## Exact refusal-copy and guard-limit evidence

The test extracts refusal messages from the source AST and keys each site by
its source branch context plus refusal code. It checks exact equality for the
pool-class `if`, `SQLAlchemyTimeoutError` acquisition handler, caller/evidence
driver-identity `if`, and SQLite shared-cache/database-list `if`. There are no
hand-typed refusal-copy literals. `ProviderError.safe_message` and its public
message are also compared to source-produced `SAFE_MESSAGES`; the refusal code
is asserted absent from `RETRYABLE_ERROR_CODES`.

The proven guard boundary in `apps/api/src/openship/runs/tasks/inputs.py` is:

- physical driver identity comparison (`:111-118`);
- evidence-side `PRAGMA read_uncommitted` and `PRAGMA database_list` main-file
  presence (`:119-136`);
- a pool `_creator` name/module heuristic (`:137-142`);
- the mode, creator heuristic, nonempty main-file and shared-cache URL checks
  (`:143-152`).

The guard does **not** compare caller and evidence database filenames. The
creator name/module test is a heuristic, not proof that customized connections
target the same database. The tests establish the stated deployed-shape and
fixture observations, not a guarantee for arbitrary customized engines or
unobserved deployment environments.

## Verification on the final tree

Every pytest invocation included
`--ignore=tests/integration/test_tool_admission_postgres.py`; that fixed-
database module was never collected, run, or cleaned. PostgreSQL runs used only
the process `TEST_POSTGRES_URL` setting for the authorized disposable endpoint
and the tests' fresh UUID-owned schemas. No database was created or dropped;
credentials are omitted here.

- New module alone: **6 collected, 6 passed, 0 skipped**.
- New module + committed-read pool + workspace task-input flow:
  **37 passed, 10 skipped** (the skips are existing flow/pool skip cases).
- With endpoint, gateway chain: **16 passed, 0 skipped**.
- With endpoint, task-input authority PostgreSQL module:
  **40 passed, 0 failed**.
- With endpoint, accepted 13-module focused set:
  `test_workspace_task_input_flow.py`,
  `test_task_input_dispatch_staging.py`,
  `test_task_input_bindings.py`,
  `test_task_input_authority_migration.py`,
  `test_task_state.py`,
  `execution/test_gateway.py`,
  `sandboxes/test_tool.py`,
  `sandboxes/test_python_tool.py`,
  `test_sandbox_task_input_compatibility.py`,
  `test_task8_gateway_input_chain.py`,
  `test_lock_sandbox_dependencies.py`,
  `test_task_graph.py`, and `test_provider_worker.py`:
  **331 passed, 0 skipped**.
- Ruff check and format check passed on the Python test module;
  `git diff --check` passed. Ruff does not lint/format Markdown reports.
- Source diff from `13b9786` is empty:
  `git diff --name-only 13b9786..HEAD` lists only
  `.superpowers/sdd/2026-11-14-task-8-v5-reuse-and-input-staging/task-8E-Q5-report.md`
  and `apps/api/tests/test_task_input_deployed_engine.py`.

Exactly one credential-free full-lane run was made with no
`TEST_POSTGRES_URL`. Its verbatim final line:

```text
lane total: 2 skipped, 2629 passed, in 203.4s across 8 shards
```

The full-lane invocation preceded the final Ruff formatting-only normalization
of the test module. The final formatted module was rerun alone afterward
(6 passed); the lane was not repeated because the contract permits exactly one
full-lane invocation. Thus the lane result is from behavior-identical code, but
not a byte-for-byte run of the final formatted tree.

## Remaining boundary

Observed: a distinct shared-cache SQLite reader with its own
`read_uncommitted=1` did read the uncommitted row (`'dirty-visible'` in the
pre-test direct observation; `'uncommitted'` in the passing maintained test).
The guard's checked-out evidence connection was physically distinct and had
`read_uncommitted=0`, but the guard refused the shared-cache URL and yielded no
evidence session. The plain-file QueuePool and NullPool cases passed with
committed-only reads.

Still unproven: behavior of any live deployed SQLite instance; equivalence of
the caller/evidence database files for arbitrary customized engines (the
guard does not compare their filenames); and that the `_creator` heuristic
proves connection provenance. No guard or other production code was changed.

Expected `git diff --name-only HEAD^..HEAD` for this round's commit:

```text
.superpowers/sdd/2026-11-14-task-8-v5-reuse-and-input-staging/task-8E-Q5-report.md
apps/api/tests/test_task_input_deployed_engine.py
```
