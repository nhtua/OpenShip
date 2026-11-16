# Task 8E Q3A — competing queue claim report

## Status and scope

Q3A's one competing-claim race is qualified by this focused PostgreSQL test.
This does not complete Q3: in-flight binding takeover (Q3B) and task/plan
lock-wait lease expiry (Q3C) remain open. No production source or coordinator
document was changed. The previous Q3 report-only commit is `a882135`; it did
not complete Q3A.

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
timeout, barrier timeout, completion event, and thread joins bound contention
and cleanup. Assertions require distinct backend PIDs, exactly one
`claimed` result, exactly one `defer` result with no code and no claim, and
fresh-session persisted run status/fence, job owner/fence/lease, and session
owner/fence all matching the winning worker. The loser has no second claim
token.

## Verification

Commands ran from `apps/api`. Every pytest invocation explicitly ignores
`tests/integration/test_tool_admission_postgres.py`; it was not collected or
run. The authorized PostgreSQL endpoint was supplied only through
`TEST_POSTGRES_URL`; credentials are omitted.

- `TEST_POSTGRES_URL=<authorized disposable endpoint> uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/integration/test_task_input_authority_postgres.py::test_competing_queue_workers_have_one_persisted_session_owner`
  — **3 passed**. The three parameter executions each used a newly created
  UUID-owned schema.
- `TEST_POSTGRES_URL=<authorized disposable endpoint> uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/integration/test_task_input_authority_postgres.py`
  — **19 passed**.
- `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_session_admission.py`
  — **32 passed**.
- `uv run ruff check tests/integration/test_task_input_authority_postgres.py`,
  `uv run ruff format --check tests/integration/test_task_input_authority_postgres.py`,
  and `git diff --check` — passed.
- Safe full-lane command:
  `PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' uv run python scripts/run_selected_tests.py --full-lane`
  — **2,565 passed, 2 skipped**; all eight shards exited successfully.

The successful pytest commands emitted the existing SQLAlchemy
`declarative_base()` deprecation warning. No production behavior failure was
observed. These results qualify only Q3A; they do not establish Q3, overall 8E,
or 8F/gateway acceptance.
