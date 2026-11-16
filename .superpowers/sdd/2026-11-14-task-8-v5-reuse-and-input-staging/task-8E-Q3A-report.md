# Task 8E Q3A — competing queue claim report

## Status and scope

The competing-claim race and its failure-cleanup assertions have been run
against the current implementation. Results are recorded for independent
review; **Q3A acceptance is pending**. This does not complete Q3: in-flight
binding takeover (Q3B) and task/plan lock-wait lease expiry (Q3C) remain open.
No production source or coordinator document was changed. The previous Q3
report-only commit is `a882135`; the initial Q3A test/report commit is
`2c17276`.

## Test lifecycle and assertions

`test_competing_queue_workers_have_one_persisted_session_owner` is parameterized
for three independent invocations. Each uses the existing `authority_pg`
UUID-owned schema fixture and a real PostgreSQL connection. Setup persists an
active v6 session with no owner, a queued v6 run, its unowned queue job, and a
maintained command outbox entry for the persisted generation and transport
epoch. Normal schema constraints remain enabled.

Two workers use distinct IDs and their own SQLAlchemy sessions. Each obtains and
records its actual `pg_backend_pid()`, then meets a bounded two-party barrier
immediately before production `claim_run`. A 10-second database statement
timeout, barrier timeout, completion event, and thread joins bound contention.
Workers are non-daemon and own their sessions. On timeout or partial thread
start failure, cleanup aborts the barrier, requests cancellation only for
recorded still-open worker backend PIDs with the test's unique application
names, then joins every started worker. The orchestration rethrows the original
failure only after worker thread exit/session closure is established. If an
owned worker still cannot be joined, the fixture is marked to preserve its
engine and UUID schema rather than dispose/drop them under a live worker; the
test raises a cleanup-blocker error.

Two deterministic orchestration tests inject a second-thread start failure and
a completion timeout. They assert the session context exits and every started
thread is dead before the helper propagates the original error. These tests do
not mock `claim_run` in the PostgreSQL race.

Assertions require distinct backend PIDs, exactly one
`claimed` result, exactly one `defer` result with no code and no claim, and
fresh-session persisted run status/fence, job owner/fence/lease, and session
owner/fence all matching the winning worker. The loser has no second claim
token. The persisted job lease is compared to the winning claim lease after
explicit UTC normalization; non-nullness alone is not treated as a match.

## Verification

Commands ran from `apps/api`. Every pytest invocation explicitly ignores
`tests/integration/test_tool_admission_postgres.py`; it was not collected or
run. The authorized PostgreSQL endpoint was supplied only through
`TEST_POSTGRES_URL`; credentials are omitted.

- `TEST_POSTGRES_URL=<authorized disposable endpoint> uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/integration/test_task_input_authority_postgres.py::test_competing_queue_workers_have_one_persisted_session_owner`
  — **3 passed**. The three parameter executions each used a newly created
  UUID-owned schema.
- `TEST_POSTGRES_URL=<authorized disposable endpoint> uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/integration/test_task_input_authority_postgres.py`
  — **21 passed**.
- `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/integration/test_task_input_authority_postgres.py::test_worker_start_failure_waits_for_owned_session_exit tests/integration/test_task_input_authority_postgres.py::test_worker_timeout_cancels_and_joins_before_returning`
  — **2 passed**. The injected partial-start and timeout paths each verified
  session exit and thread death before propagating their original error.
- `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_session_admission.py`
  — **32 passed**.
- `uv run ruff check tests/integration/test_task_input_authority_postgres.py`,
  `uv run ruff format --check tests/integration/test_task_input_authority_postgres.py`,
  and `git diff --check` — passed.
- Safe full-lane command:
  `PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' uv run python scripts/run_selected_tests.py --full-lane`
  — initial Q3A run: **2,565 passed, 2 skipped**; this cleanup fix-round run:
  **2,567 passed, 2 skipped**. All eight shards exited successfully in both.
- Previous Q3A commit hook command:
  `PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' git commit --file '/tmp/openship-task-8e-q3a-commit-message.txt'`
  — file-based message had a fresh `rayloc scan` with **0 findings** immediately
  before use; **API Ruff Lint passed, API Unit Tests passed, staged Rayloc secret
  scan passed**; hooks for unrelated paths reported no files to check.

The successful pytest commands emitted the existing SQLAlchemy
`declarative_base()` deprecation warning. No production behavior failure was
observed. Independent re-review remains necessary. No Q3, overall 8E, or
8F/gateway acceptance is claimed.
