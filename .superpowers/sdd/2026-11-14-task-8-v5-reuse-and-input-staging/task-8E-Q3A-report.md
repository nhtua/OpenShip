# Task 8E Q3A — competing queue claim report

## Status and scope

The competing-claim race and its failure-cleanup assertions have been run
against the current implementation. Results are recorded for independent
review; **Q3A acceptance is pending**. This does not complete Q3: in-flight
binding takeover (Q3B) and task/plan lock-wait lease expiry (Q3C) remain open.
No production source or coordinator document was changed. The previous Q3
report-only commit is `a882135`; the initial Q3A test/report commit is
`2c17276`; cleanup fix-round 1 is `31a0d6b`, and this cleanup fix-round 2 is
`dacdd21`.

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
timeout, barrier timeout, completion event, and bounded joins limit contention.
Before constructing or starting either worker, this test marks its fixture
engine/schema cleanup permission false. Workers are daemon threads to prevent
an unbounded test-process hang if the bounded cancellation path itself cannot
recover; they are still never detached as a successful test outcome.

On timeout, partial start, or join failure, cleanup aborts the barrier and
requests cancellation only for recorded, still-open worker backend PIDs whose
unique application names still match `pg_stat_activity`. Every join and cancel
exception is captured so final cleanup can continue. Permission to dispose the
engine/drop the UUID schema is granted only after all started threads are dead
and the worker-owned session tracker is empty. If that proof is unavailable,
permission stays false, the fixture preserves its engine/schema, and the test
raises a cleanup-blocker containing surviving worker names and owned backend
PIDs. The original triggering exception is retained as the cause or re-raised
after safe cleanup.

Five deterministic orchestration tests cover partial thread start, completion
timeout, join interruption on both the original-error and completion-event
paths, and an unjoinable owned-worker quarantine. They use real started threads
and session-exit events; the survivor test explicitly releases and joins its
own thread after proving cleanup permission remained false while it was alive.
They do not mock `claim_run` in the PostgreSQL race.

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
  — **24 passed**.
- `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/integration/test_task_input_authority_postgres.py::test_worker_start_failure_waits_for_owned_session_exit tests/integration/test_task_input_authority_postgres.py::test_worker_timeout_cancels_and_joins_before_returning`
  — earlier fix-round check: **2 passed**.
- `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/integration/test_task_input_authority_postgres.py::test_worker_start_failure_waits_for_owned_session_exit tests/integration/test_task_input_authority_postgres.py::test_worker_timeout_cancels_and_joins_before_returning tests/integration/test_task_input_authority_postgres.py::test_join_error_on_original_failure_proves_exit_before_authorizing_cleanup tests/integration/test_task_input_authority_postgres.py::test_join_error_after_completion_event_still_proves_exit tests/integration/test_task_input_authority_postgres.py::test_unterminated_worker_keeps_schema_cleanup_quarantined`
  — **5 passed**. The injected start, timeout, and join-error cases verified
  session exit/thread termination or remained quarantined while the injected
  survivor was alive, then safely released/joined that owned worker.
- `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_session_admission.py`
  — **32 passed**.
- `uv run ruff check tests/integration/test_task_input_authority_postgres.py`,
  `uv run ruff format --check tests/integration/test_task_input_authority_postgres.py`,
  and `git diff --check` — passed.
- Safe full-lane command:
  `PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' uv run python scripts/run_selected_tests.py --full-lane`
  — initial Q3A run: **2,565 passed, 2 skipped**; prior cleanup fix-round:
  **2,567 passed, 2 skipped**; this fix-round: **2,570 passed, 2 skipped**.
  All eight shards exited successfully in each run.
- Historical initial-Q3A commit hook command (not the current fix-round result):
  `PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' git commit --file '/tmp/openship-task-8e-q3a-commit-message.txt'`
  — file-based message had a fresh `rayloc scan` with **0 findings** immediately
  before use; **API Ruff Lint passed, API Unit Tests passed, staged Rayloc secret
  scan passed**; hooks for unrelated paths reported no files to check.
- Cleanup fix-round 2 commit hook command:
  `PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' git commit --file '/tmp/openship-task-8e-q3a-round2-commit-message.txt'`
  — the file-based message had a fresh `rayloc scan` with **0 findings**
  immediately before use; **API Ruff Lint passed, API Unit Tests passed, staged
  Rayloc secret scan passed**; hooks for unrelated paths reported no files to
  check. This is the current fix-round result; the historical hook result above
  is retained only as historical evidence.

The successful pytest commands emitted the existing SQLAlchemy
`declarative_base()` deprecation warning. No production behavior failure was
observed. Independent re-review remains necessary. No Q3, overall 8E, or
8F/gateway acceptance is claimed.
