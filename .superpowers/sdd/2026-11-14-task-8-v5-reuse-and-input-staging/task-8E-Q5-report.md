# 8E-Q5 round 4 — report correction

**Status:** report-only correction. The test module and all production files
remain byte-identical to `8955f98`; there was no production-code RED/GREEN
cycle. This report does not claim 8E overall, 8F, or parent Task 8 acceptance.

## Matcher evidence and honest RED accounting

The round-1 module RED was **3 failed, 1 passed**. It exposed mismatches between
the initial tests and the already-existing guard (including the guard refusing
shared-cache memory at an earlier pool check and the safe file-backed
`NullPool` case passing). It did not demonstrate a production defect, and no
production code was changed.

The round-2 matcher defect was reproduced from the unchanged test module at
`8a041d2`, in a temporary detached worktree, using a guard-shaped inline
function with two `_refused` calls in one `if` body and one in its `else`. For
the body key, the unchanged round-2 lookup evaluated
`any(all(part in context for part in branch_context) for context in contexts)`.
Inside `visit_If`, the round-2 module made the else marker with this in-place
update at `8a041d2:apps/api/tests/test_task_input_deployed_engine.py:51`
(`visit_If`, `:46-54`):

```python
self.context[-1] += ":else"
```

The same list element that held the if-body marker `"if:flag"` was extended to
`"if:flag:else"` while visiting the `else` arm. Since `context` is a string,
`part in context` is substring containment, so the body-key part `"if:flag"`
also matches the else context. The observed assertion failure was:

```text
round-2 body-key matcher failure: AssertionError((('if:flag',), ['body-two', 'else']))
```

The round-2 dict assignment
`sites[(context_tuple, code)] = message` also collapsed both body calls,
retaining only `body-two`. The observed duplicate-count failure text was:

```text
round-2 matcher self-check observed: expected 3 refusal sites, found 2
round-2 matcher retained 2 distinct key(s): {(('if:flag',), 'task_input_committed_read_unavailable'): 'body-two', (('if:flag:else',), 'task_input_committed_read_unavailable'): 'else'}
```

No body/else conflation was observed in the real guard: none of the four
`task_input_committed_read_unavailable` sites under test is inside an `if`
having an `else` arm. Round 3's structural `(kind, source_test, arm)` contexts,
per-site list, and whole-context equality remove the lookup ambiguity; they do
not fix a product defect. Inline self-checks prove body and else keys select
disjoint sites, a missing key raises, and two same-branch calls remain two
sites (and make the single-site helper raise). The temporary worktree at
`8a041d2` was removed; `git worktree list` showed only the pre-existing
worktree, and no temporary worktree remained.

Each of the four real guard keys is checked to resolve to exactly one source
site: pool-class `if`, `SQLAlchemyTimeoutError` handler, caller/evidence driver
identity `if`, and the nested SQLite shared-cache/database-list `if`. The
observed structured refusal code is checked, and its exact internal message is
compared to the source-extracted message for that specific branch. The
maintained public `ProviderError.safe_message`/public message is compared to
source-produced `SAFE_MESSAGES`; the code remains absent from
`RETRYABLE_ERROR_CODES`.

## SQLite observations and boundaries

The test helper in `apps/api/tests/test_task_input_deployed_engine.py` mirrors
`apps/api/src/openship/database/session.py:6-13`: `create_engine(url)`, the
SQLite connect listener enabling `PRAGMA foreign_keys=ON`, and
`sessionmaker(autocommit=False, autoflush=False, bind=engine)`.

The plain file URL with default engine options uses `QueuePool`. The evidence
connection is physically distinct, has `read_uncommitted=0`, and sees the
committed row but not the caller's pending insert. The safe file-backed
`NullPool` variant likewise uses distinct DBAPI connections over the same
file and keeps the committed-only view. No blanket `NullPool` refusal was
introduced; this agrees with the accepted
`test_file_sqlite_real_connections_provide_committed_only_view[NullPool]`
regression.

For shared-cache memory, a raw distinct reader with `read_uncommitted=1` read
the caller's uncommitted row. The maintained test asserts that row value, then
resets that reader's pragma before returning it to the pool. During the guard
call, the evidence checkout was physically distinct and had
`read_uncommitted=0`; the guard raised the structured refusal and yielded no
evidence session. The test also asserts the caller's row is absent after
rollback.

The refusal is attributed to the **combined OR** in
`apps/api/src/openship/runs/tasks/inputs.py:143-152`, not to one operand alone.
For this fixture, the evidence-side `mode` is zero and `creator_known` is true;
the `PRAGMA database_list` main filename is empty, so `not main_database` is
true, and the URL has `cache=shared`, so the final operand is also true. Either
of those latter operands is sufficient to make the OR refuse this fixture;
this test does not isolate either as the sole cause.

The installed SQLAlchemy default for the `mode=memory` shared-cache URI was
observed to be `SingletonThreadPool`, with a deprecation warning. The dirty
reader demonstration explicitly uses `QueuePool` with the same connect event
and sessionmaker binding to obtain distinct connections and reach the SQLite
configuration branch. The default memory URI would be refused earlier by the
unsupported-pool branch; it is not mislabeled as deployed `QueuePool`.

The connection-identity test uses a custom `creator` that returns one reused
DBAPI object. It is **branch-reachability evidence on a customized engine, not
a deployed configuration**.

Guard limits: `inputs.py:111-118` compares physical driver identity;
`:119-136` checks the evidence-side pragma and requires a nonempty main-file
name; `:137-142` uses a creator name/module heuristic; and `:143-152` applies
the combined SQLite conditions. The guard does not compare caller and evidence
database filenames. The creator heuristic does not prove provenance for
arbitrary customized engines. No live deployed SQLite instance was observed;
`apps/api/src/openship/config.py:131` has a PostgreSQL default. These tests
classify local SQLite engine shapes and do not claim the product runs on
SQLite.

## Verification on the final tree

Every pytest invocation carried
`--ignore=tests/integration/test_tool_admission_postgres.py`; that fixed-
database module was never run, collected, or cleaned. PostgreSQL tests used the
authorized endpoint only through the process environment and their fresh
UUID-owned schemas. No database was created or dropped; credentials are
redacted from this report.

- New module alone: **8 collected, 8 passed, 0 skipped**.
- New module + committed-read pool + sandbox task-input compatibility, with
  endpoint: **17 passed, 0 skipped**.
- With endpoint, gateway chain: **16 passed, 0 skipped**.
- With endpoint, authority PostgreSQL module: **40 passed, 0 failed**.
- With endpoint, accepted 13-module focused set: **331 passed, 0 skipped**:
  workspace flow, dispatch staging, bindings, authority migration, task state,
  execution gateway, sandbox tool and python tool, sandbox task-input
  compatibility, gateway chain, lock sandbox dependencies, task graph, and
  provider worker.
- Ruff check and format check passed on the touched Python module;
  `git diff --check` passed. The Markdown report is not a Ruff Python input.
- `git diff --name-only 13b9786..HEAD` contains only this report and
  `apps/api/tests/test_task_input_deployed_engine.py`; the production-source
  diff is empty.

The credential-free full lane is the final test verification, run once after
all checks and edits, with no `TEST_POSTGRES_URL`. Its verbatim final line:

```text
lane total: 2 skipped, 2631 passed, in 193.6s across 8 shards
```

`git diff --name-only HEAD^..HEAD` for this report-only round:

```text
.superpowers/sdd/2026-11-14-task-8-v5-reuse-and-input-staging/task-8E-Q5-report.md
```
