# Task 8E Q3A — competing queue claim report

## Status and scope

The competing-claim race and its failure-cleanup assertions have been run
against the current implementation. Results are recorded for independent
review; **Q3A acceptance is pending**. This does not complete Q3: in-flight
binding takeover (Q3B) and task/plan lock-wait lease expiry (Q3C) remain open.
No production source or coordinator document was changed. The previous Q3
report-only commit is `a882135`; the initial Q3A test/report commit is
`2c17276`; cleanup fix-round 1 is `31a0d6b`, cleanup fix-round 2 is
`dacdd21`, and cleanup fix-round 3 is `b10886e`.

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
unique application names still match `pg_stat_activity`. Every attempted
worker's completion event is registered before `start`; its wrapper sets that
event only after the worker returns, including after its owned SQLAlchemy
session context has closed. Every join and cancel exception is captured so
final cleanup can continue. `Thread.is_alive()` and the backend-registration
map are diagnostic only: schema disposal/drop is authorized only after every
attempted worker's explicit completion acknowledgment and the empty
session/backend tracker. If that proof is unavailable, permission stays false,
the fixture preserves its engine/schema, and the test raises a cleanup-blocker.
The original triggering exception is retained as the cause or re-raised after
safe cleanup.

Six deterministic orchestration tests cover partial thread start, completion
timeout, join interruption on both the original-error and completion-event
paths, the Python 3.11 false-stopped/empty-backend-map window, and an
unjoinable-worker quarantine. They use real started threads and owned-context
exit events. Quarantine tests release their workers and wait on explicit
completion/session-exit events, not `is_alive()`. The false-stopped case is
deterministic emulation, not an actual interrupted join in pytest. An isolated
Python 3.11.16 probe separately delivered a real signal-raised
`KeyboardInterrupt` during `Thread.join()`: it reported `is_alive=False` while
the worker's exit event was still false, then released the worker and observed
its exit. Exact isolated probe command/source:

```sh
python3.11 - <<'PY'
import signal
import threading

release = threading.Event()
entered = threading.Event()
exited = threading.Event()

def worker():
    entered.set()
    release.wait(timeout=3)
    exited.set()

thread = threading.Thread(target=worker, daemon=True)
thread.start()
assert entered.wait(timeout=1)

def interrupt_join(_signum, _frame):
    raise KeyboardInterrupt("isolated join interruption")

signal.signal(signal.SIGALRM, interrupt_join)
signal.setitimer(signal.ITIMER_REAL, 0.05)
try:
    try:
        thread.join()
    except KeyboardInterrupt:
        pass
finally:
    signal.setitimer(signal.ITIMER_REAL, 0)

print(f"join_reported_alive={thread.is_alive()} worker_exited={exited.is_set()}")
release.set()
assert exited.wait(timeout=1)
thread.join(timeout=1)
print(f"after_release_worker_exited={exited.is_set()}")
PY
```

The PostgreSQL race still uses real production `claim_run`.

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
  — current fix-round: **25 passed**.
- `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/integration/test_task_input_authority_postgres.py::test_worker_start_failure_waits_for_owned_session_exit tests/integration/test_task_input_authority_postgres.py::test_worker_timeout_cancels_and_joins_before_returning`
  — earlier fix-round check: **2 passed**.
- `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/integration/test_task_input_authority_postgres.py::test_worker_start_failure_waits_for_owned_session_exit tests/integration/test_task_input_authority_postgres.py::test_worker_timeout_cancels_and_joins_before_returning tests/integration/test_task_input_authority_postgres.py::test_join_error_on_original_failure_proves_exit_before_authorizing_cleanup tests/integration/test_task_input_authority_postgres.py::test_join_error_after_completion_event_still_proves_exit tests/integration/test_task_input_authority_postgres.py::test_unterminated_worker_keeps_schema_cleanup_quarantined`
  — previous fix-round check: **5 passed**.
- Current cleanup proof focused set (partial start, timeout, both join-error
  cases, false-stopped/empty-backend-map, and quarantine) — **6 passed** on the
  `uv` interpreter, Python **3.13.7**. The authority module's **25 passed** and
  session-admission's **32 passed** also ran under Python **3.13.7**. The
  false-stopped behavior is emulated as described;
  the isolated actual interrupted-join probe used Python **3.11.16**.
- `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_session_admission.py`
  — **32 passed**.
- `uv run ruff check tests/integration/test_task_input_authority_postgres.py`,
  `uv run ruff format --check tests/integration/test_task_input_authority_postgres.py`,
  and `git diff --check` — passed.
- Safe full-lane command:
  `PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' uv run python scripts/run_selected_tests.py --full-lane`
  — initial Q3A run: **2,565 passed, 2 skipped**; fix-round 1:
  **2,567 passed, 2 skipped**; fix-round 2: **2,570 passed, 2 skipped**.
  Two fix-round 3 invocations were accidentally launched concurrently:
  `sh_1e545f563001WqMtZW0PKqJcZb` and
  `sh_1e546d72e001f4K3y5KqmDl1fV`. The available shell interface did not expose
  safe cancellation for one exact job, so neither was killed or polled; both
  were allowed to complete via harness notifications. They overlapped in time.
  `sh_1e545f563001WqMtZW0PKqJcZb` completed with **2,571 passed, 2 skipped**
  (all eight shards exit 0). It began before final test-file edits, so it is
  not final-tree evidence. `sh_1e546d72e001f4K3y5KqmDl1fV` completed with the
  same **2,571 passed, 2 skipped** (all eight shards exit 0). It began after
  final test-file edits and is the final-tree lane evidence. Both commands
  explicitly ignored `tests/integration/test_tool_admission_postgres.py`.
  There is no observed fixture interference; these are credential-free /
  non-PostgreSQL lanes, though temporal/resource overlap is disclosed. Neither
  run reported shard failures.
- Fix-round 3 commit hook command:
  `PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' git commit --file '/tmp/openship-task-8e-q3a-fixround3-commit-message.txt'`
  — a fresh Rayloc scan of the message file had **0 findings** immediately
  before commit; **API Ruff Lint passed, API Unit Tests passed, staged Rayloc
  secret scan passed**; hooks for unrelated paths reported no files to check.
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
  check. This is historical hook evidence for cleanup fix-round 2, retained for
  the record. The fix-round 3 hook entry above is the current final-tree hook
  evidence. Report correction: clarified the cleanup fix-round 2 hook result as
  historical and identified the fix-round 3 hook result as current final-tree
  evidence.

The successful pytest commands emitted the existing SQLAlchemy
`declarative_base()` deprecation warning. No production behavior failure was
observed. Independent re-review remains necessary. No Q3, overall 8E, or
8F/gateway acceptance is claimed.
