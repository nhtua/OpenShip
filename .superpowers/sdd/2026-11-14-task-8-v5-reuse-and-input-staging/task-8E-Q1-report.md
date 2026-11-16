# Task 8E Q1 qualification report

## Current status

The initial Q1 test attempt stopped on an incorrect test expectation, not a
production defect. Coordinator code inspection adjudicated the binding-path
taxonomy: `inputs.py` maps session/epoch authority changes to
`task_input_authority_changed`; `task_input_session_changed` belongs to the
separate staging boundary in `sandboxes/tool.py`. This Q1 test now asserts the
exact binding-path code. No production source was changed. Overall 8E acceptance
is not claimed.

## Attempted evidence

From `apps/api`, with the forbidden fixed-database test module explicitly
ignored:

`uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py 'tests/test_workspace_task_input_flow.py::test_real_workspace_read_publication_binds_for_consuming_step[sqlite]'`

The run reached the real `bind_workspace_reads_for_step` path. The valid-existing
mixed batch rollback case completed its assertions: a valid committed binding
replayed successfully, one real new binding INSERT was observed before the
injected `after_cursor_execute` exception, a fresh session found the existing
binding unchanged and the new row absent, and caller pending work remained
uncommitted. The plan-identity mutation during byte verification was also
refused as `task_input_step_unapproved`, with no binding row.

The initial run's session-epoch-during-byte-verification assertion failed
because the test expected the staging-specific refusal code:

- The mutation hook ran from `_verify_artifact_bytes` after real production
  selection, and committed an incremented `ConversationSession.epoch` through a
  separate session.
- The test expected `task_input_session_changed`, but the binding path correctly
  returned `task_input_authority_changed`.
- The test raised at
  `tests/test_workspace_task_input_flow.py:1813`; initial pytest summary:
  **1 failed, 1 warning**.
- That first run did not reach the following no-binding assertion. The commit
  hook independently reproduced the same test-expectation failure (**16 passed,
  1 failed, 1 deselected, 1 warning**) and blocked the commit; no hook bypass was
  used.

The coordinator ruling is consistent with the existing PostgreSQL direct-bind
epoch regression, which expects `task_input_authority_changed`; the staging
specific `task_input_session_changed` code is not mandated for this binding
path. The test expectation is corrected, and Q1 verification resumes below.

## Coverage limits and next action

The new step-flow cases use the existing production selector and maintained
SQLite/PostgreSQL parameterized fixture. Resumed verification follows. No claim
of overall 8E acceptance is made.

## Verification after correcting the test expectation

All commands ran from `apps/api`; every pytest command explicitly ignored
`tests/integration/test_tool_admission_postgres.py`. PostgreSQL commands used
the authorized endpoint through process environment only; its credential is
omitted here and was not written to files.

- SQLite production-step matrix:
  `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py 'tests/test_workspace_task_input_flow.py::test_real_workspace_read_publication_binds_for_consuming_step[sqlite]'`
  — **1 passed, 1 warning**. This run reached the post-refusal no-binding
  assertion for the actual during-byte-I/O epoch mutation.
- PostgreSQL production-step matrix, first run and three bounded repeats:
  same command with `[postgres]` and `TEST_POSTGRES_URL` set in the process
  environment — **1 passed, 1 warning on each of four runs**. Each run used the
  fixture's UUID-owned schema. All three Q1 scenarios run within this
  parameterized test, including plan mutation during verification, session
  epoch mutation during verification, and valid-existing mixed rollback.
- Focused suites:
  `TEST_POSTGRES_URL=<authorized endpoint, redacted> uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_workspace_task_input_flow.py tests/test_task_input_bindings.py tests/integration/test_task_input_authority_postgres.py`
  — **101 passed, 1 warning** in 58.30 seconds.
- Final safe full credential-free lane:
  `PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' uv run python scripts/run_selected_tests.py --full-lane`
  — **2,558 passed, 1 skipped** across 8 shards in 193.3 seconds. The
  inherited ignore excluded the forbidden module from every shard.
- `uv run ruff check tests/test_workspace_task_input_flow.py` — passed.
- `uv run ruff format --check tests/test_workspace_task_input_flow.py` — passed.
- `git diff --check` — passed.

The mixed rollback case first obtains a valid committed binding and successfully
replays it as a control. It then observes a real new binding INSERT before the
injected `after_cursor_execute` exception. A fresh session verifies the existing
binding is unchanged and the new binding is absent; the caller's pending value
remains unchanged in memory and absent from persisted state. The exception is
injected after the database executes the INSERT, before the single owned commit.

These results qualify only the three Q1 cases and the listed suites. They do not
close the remaining 8E review, contention, gateway, or deployment gates.
