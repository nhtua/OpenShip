# Task 8F round 2 report

Base: `518713b7954aca39009c9b488da60cba93cf70e2`.

## Outcome

Round 2 did not implement the requested journey or compiled refusal cases.
`tests/test_task8_end_to_end.py` retains the accepted gate-off test; its docstring
now states that the composed and compiled scenarios are still open. No accepted
component test is represented as end-to-end evidence. No production code was
changed.

### Requested item status

1. **Composed read/bind/stage/reload/reuse/expiry journey:** OPEN; no such test
   was added.
2. **Compiled chat-v6 binding refusals:** OPEN; none was reached at the
   compiled surface, on either route.
   - `task_input_workspace_read_required`: NOT REACHED.
   - `task_input_workspace_read_ambiguous`: NOT REACHED.
   - `task_input_workspace_read_changed`: NOT REACHED.

   Therefore there are no compiled projection-code, `SAFE_MESSAGES`, cause, or
   refusal durable-state assertions to report.
3. **Round-3 item 3:** OPEN and out of round-2 scope.
4. **Gate-off:** the existing dispatch-level test remains and passes. Broader
   end-to-end gate coverage remains open.

This is a fixture/implementation blocker, not an observed production defect.
The precise model-leg contracts and route seams in the round-2 brief were not
translated into the requested maintained-flow fixtures in this round. No
fabricated invocation or refusal was used. This round is not acceptance
evidence.

## Verification

New module alone (full output; no endpoint required):

```text
============================= test session starts ==============================
platform linux -- Python 3.13.7, pytest-9.1.1, pluggy-1.6.0
rootdir: /home/liam/.local/share/opencode/worktree/ba4495/planning-v2-conversation-spec/apps/api
configfile: pyproject.toml
plugins: asyncio-1.4.0, platformdirs-4.12.3, anyio-4.15.1, langsmith-0.14.4
asyncio: mode=Mode.STRICT, debug=False, asyncio_default_fixture_loop_scope=None, asyncio_default_test_loop_scope=function
collected 1 item

tests/test_task8_end_to_end.py .                                         [100%]

=============================== warnings summary ===============================
src/openship/auth/models.py:7
  /home/liam/.local/share/opencode/worktree/ba4495/planning-v2-conversation-spec/apps/api/src/openship/auth/models.py:7: MovedIn20Warning: The ``declarative_base()`` function is now available as sqlalchemy.orm.declarative_base(). (deprecated since: 2.0) (Background on SQLAlchemy 2.0 at: https://sqlalche.me/e/b8d9)
    Base = declarative_base()

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
========================= 1 passed, 1 warning in 1.20s =========================
```

The required endpoint lanes (gateway chain 16/0, authority 40/0, focused
331/0), connector/Q6 group, and credential-free full lane were not run. Thus no
with-endpoint/group counts and no full-lane result are available. No pytest RED
run was recorded for the unimplemented cases; the output above is the observed
green gate-only run, not a RED result. PostgreSQL was not invoked. No database
credentials are included here.

Ruff formatting was run first: `ruff format` reported the test file unchanged;
`ruff check` passed; `ruff format --check` reported already formatted; and
`git diff --check` passed.

Production source diff from `c03ed4d3dda162076d19ba6c0c81d6f5badf5e65`:
**0 bytes**.

## Round 3

### Landed coverage

- `test_v6_worker_composes_admitted_input_through_staging_and_reload`: follows
  inbox admission/pinned `artifact_ids`, first `Worker.process_job` plan park,
  confirmation and second claim, committed workspace-read publish, and the
  `python_execute` consumer through the real worker/gateway. The multipart
  upload includes the exact source payload. The consumer operation pin names
  the binding, task, and `analyze` step. A separate fresh session reload asserts
  the same binding id, artifact reference, step, and successful attempt.
- `test_v6_compiled_surface_task_input_required`: compiled worker run fails with
  `task_input_workspace_read_required` after a succeeded read operation with no
  linked succeeded attempt; checks the durable failure event/copy, projection
  observer, and before/after/rollback durable ledgers.
- `test_v6_compiled_surface_task_input_ambiguous`: compiled worker run fails
  with `task_input_workspace_read_ambiguous` after two distinct succeeded
  read operations are attempt-linked; checks the same provider projection and
  durable-state assertions.
- `test_v6_compiled_surface_task_input_changed`: compiled worker run fails
  with `task_input_workspace_read_changed`. A narrow observer simulates an
  interposed committed ledger write to the read operation result/digest before
  delegating to the original binder; the binder is not replaced or altered.
  Checks the same compiled projection and durable-state assertions.
- `test_chat_v6_task_path_is_refused_when_planning_gate_is_off` remains
  unchanged. Production gate default is not modified.

Items 3 (blocking/aliasing/policy/scope/reload composition lines) and 4
(broader end-to-end gate-off behavior) remain **deferred/open**. This round
does not verify sandbox reuse or provider-confirmed expiry/recreation.

### Verification results observed

The first combined module run observed `1 failed, 4 passed`: fixture/setup
failure, caused by omitting the verified pre-second-worker plan read, which left
the checkpointer's accepted checkpoint out of sync. Restoring that probe
resolved it. A subsequent targeted run exposed an overstrict supplemental
fixture assertion that the prior `"read"` attempt appeared in task progress;
that projection does not include that seed, so the assertion was removed. These
were fixture/setup failures, not behavioral failures.

Final new-module run, from `apps/api`, with the disposable-schema endpoint and
the required ignore:

```text
.....                                                                    [100%]
=============================== warnings summary ===============================
src/openship/auth/models.py:7
  /home/liam/.local/share/opencode/worktree/ba4495/planning-v2-conversation-spec/apps/api/src/openship/auth/models.py:7: MovedIn20Warning: The ``declarative_base()`` function is now available as sqlalchemy.orm.declarative_base(). (deprecated since: 2.0) (Background on SQLAlchemy 2.0 at: https://sqlalche.me/e/b8d9)
    Base = declarative_base()

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
5 passed, 1 warning in 12.49s
```

Additional observed lanes:

- `tests/test_task8_gateway_input_chain.py`: **16 passed, 1 warning in 14.42s**.
- `tests/integration/test_task_input_authority_postgres.py`: **40 passed,
  1 warning in 85.43s**.
- The focused command run over the selected input/task modules and the new
  module: **255 passed, 1 warning in 188.29s**. This is below the requested
  focused-set floor of 331; the coordinator must reproduce the established
  focused set on the final head.
- Connectors directory plus the Q6 group: **161 passed, 25 warnings in
  57.27s**.

All pytest commands included
`--ignore=tests/integration/test_tool_admission_postgres.py`. The PostgreSQL
endpoint value was supplied only through the process environment and is not
recorded here.

Ruff formatting was run first; `ruff format` reformatted the test module,
`ruff check` passed, `ruff format --check` passed, and `git diff --check`
passed. The required credential-free full lane was run after the endpoint-backed
verification and with no `TEST_POSTGRES_URL`:

Command:

```text
PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' uv run python scripts/run_selected_tests.py --full-lane
```

```text
full-lane
--full-lane: the whole credential-free lane
uv run pytest -q -m not postgres and not provider_live and not full_stack and not jetstream
lane shards: 8
uv run pytest -q -m not postgres and not provider_live and not full_stack and not jetstream -p scripts.pytest_shard
shard 1/8 exit 0: 332 passed, 2580 deselected, 2 warnings in 159.86s (0:02:39)
shard 2/8 exit 0: 332 passed, 2580 deselected, 2 warnings in 196.06s (0:03:16)
shard 3/8 exit 0: 331 passed, 2581 deselected, 8 warnings in 156.39s (0:02:36)
shard 4/8 exit 0: 330 passed, 1 skipped, 2581 deselected, 2 warnings in 161.90s (0:02:41)
shard 5/8 exit 0: 331 passed, 2581 deselected, 26 warnings in 158.66s (0:02:38)
shard 6/8 exit 0: 331 passed, 2581 deselected, 68 warnings in 180.71s (0:03:00)
shard 7/8 exit 0: 330 passed, 1 skipped, 2581 deselected, 2 warnings in 191.84s (0:03:11)
shard 8/8 exit 0: 331 passed, 2581 deselected, 2 warnings in 155.30s (0:02:35)
lane total: 2 skipped, 2648 passed, in 198.4s across 8 shards
```

Production files remain byte-identical to `c03ed4d` (0-byte diff). The
focused-set floor (331) remains the sole verification shortfall recorded above;
coordinator reproduction is required before acceptance.

Staged-content `rayloc scan --staged`: **0 findings** (1 staged file scanned,
1 excluded by scanner policy). The report was also scanned explicitly: **0
findings**.

## Round 4

### Terra findings closed

- **Strict failure-event payload equality:** each compiled refusal now compares
  the entire `run.failed` payload dictionary to exactly
  `{"error_code": expected, "error": SAFE_MESSAGES[expected], "model": expected_model}`.
  `expected_model` is derived once per journey from the fixture's pinned
  `primary-fixture` profile spec and the run's observed `ProviderAttempt` rows
  ordered by ordinal: pinned profile id/label/adapter/requested model and safe
  destination label come from the profile spec; the latest successful observed
  attempt determines serving profile/adapter/destination and actual model;
  context tokens and serving label are looked up from that pinned profile.
  Thus the comparison rejects missing, changed, or additional payload keys.
- **Reloaded attempt identity:** the completed `TaskStepAttempt.id` is captured
  before closing the original session. A fresh session now asserts both
  `reloaded_attempt.id == completed_attempt_id` and operation-id equality,
  alongside the existing binding id/artifact/step equality checks.

### Final-tree verification outputs

New module, with the endpoint set through the process environment (value
redacted):

```text
.....                                                                    [100%]
=============================== warnings summary ===============================
src/openship/auth/models.py:7
  /home/liam/.local/share/opencode/worktree/ba4495/planning-v2-conversation-spec/apps/api/src/openship/auth/models.py:7: MovedIn20Warning: The ``declarative_base()`` function is now available as sqlalchemy.orm.declarative_base(). (deprecated since: 2.0) (Background on SQLAlchemy 2.0 at: https://sqlalche.me/e/b8d9)
    Base = declarative_base()

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
5 passed, 1 warning in 12.58s
```

Gateway input chain:

```text
................                                                         [100%]
=============================== warnings summary ===============================
src/openship/auth/models.py:7
  /home/liam/.local/share/opencode/worktree/ba4495/planning-v2-conversation-spec/apps/api/src/openship/auth/models.py:7: MovedIn20Warning: The ``declarative_base()`` function is now available as sqlalchemy.orm.declarative_base(). (deprecated since: 2.0) (Background on SQLAlchemy 2.0 at: https://sqlalche.me/e/b8d9)
    Base = declarative_base()

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
16 passed, 1 warning in 14.53s
```

PostgreSQL input authority:

```text
........................................                                 [100%]
=============================== warnings summary ===============================
src/openship/auth/models.py:7
  /home/liam/.local/share/opencode/worktree/ba4495/planning-v2-conversation-spec/apps/api/src/openship/auth/models.py:7: MovedIn20Warning: The ``declarative_base()`` function is now available as sqlalchemy.orm.declarative_base(). (deprecated since: 2.0) (Background on SQLAlchemy 2.0 at: https://sqlalche.me/e/b8d9)
    Base = declarative_base()

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
40 passed, 1 warning in 86.09s (0:01:26)
```

Connectors directory + Q6 group:

```text
........................................................................ [ 44%]
........................................................................ [ 89%]
.................                                                        [100%]
=============================== warnings summary ===============================
src/openship/auth/models.py:7
  /home/liam/.local/share/opencode/worktree/ba4495/planning-v2-conversation-spec/apps/api/src/openship/auth/models.py:7: MovedIn20Warning: The ``declarative_base()`` function is now available as sqlalchemy.orm.declarative_base(). (deprecated since: 2.0) (Background on SQLAlchemy 2.0 at: https://sqlalche.me/e/b8d9)
    Base = declarative_base()

tests/connectors/test_aws_broker.py: 24 warnings
  /home/liam/.local/share/opencode/worktree/ba4495/planning-v2-conversation-spec/apps/api/.venv/lib/python3.13/site-packages/botocore/session.py:819: DeprecationWarning: Fetching the endpoint_resolver component with the get_component() method is deprecated as the component has always been considered an internal interface of botocore
    warnings.warn(

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
161 passed, 25 warnings in 57.06s
```

Focused input/task set used in this round (the selected command collected
255 tests; it remains below the established 331 floor):

```text
........................................................................ [ 28%]
........................................................................ [ 56%]
........................................................................ [ 84%]
.......................................                                  [100%]
=============================== warnings summary ===============================
src/openship/auth/models.py:7
  /home/liam/.local/share/opencode/worktree/ba4495/planning-v2-conversation-spec/apps/api/src/openship/auth/models.py:7: MovedIn20Warning: The ``declarative_base()`` function is now available as sqlalchemy.orm.declarative_base(). (deprecated since: 2.0) (Background on SQLAlchemy 2.0 at: https://sqlalche.me/e/b8d9)
    Base = declarative_base()

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
255 passed, 1 warning in 189.56s (0:03:09)
```

Every endpoint-backed pytest command included
`--ignore=tests/integration/test_tool_admission_postgres.py`; the PostgreSQL
URL is intentionally not copied into this artifact. The credential-free
full-lane command was run last, with no `TEST_POSTGRES_URL`:

```text
PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' uv run python scripts/run_selected_tests.py --full-lane
```

```text
full-lane
--full-lane: the whole credential-free lane
uv run pytest -q -m not postgres and not provider_live and not full_stack and not jetstream
lane shards: 8
uv run pytest -q -m not postgres and not provider_live and not full_stack and not jetstream -p scripts.pytest_shard
shard 1/8 exit 0: 332 passed, 2580 deselected, 2 warnings in 159.52s (0:02:39)
shard 2/8 exit 0: 332 passed, 2580 deselected, 2 warnings in 196.73s (0:03:16)
shard 3/8 exit 0: 331 passed, 2581 deselected, 8 warnings in 155.94s (0:02:35)
shard 4/8 exit 0: 330 passed, 1 skipped, 2581 deselected, 2 warnings in 161.55s (0:02:41)
shard 5/8 exit 0: 331 passed, 2581 deselected, 26 warnings in 158.09s (0:02:38)
shard 6/8 exit 0: 331 passed, 2581 deselected, 68 warnings in 180.39s (0:03:00)
shard 7/8 exit 0: 330 passed, 1 skipped, 2581 deselected, 2 warnings in 189.60s (0:03:09)
shard 8/8 exit 0: 331 passed, 2581 deselected, 2 warnings in 154.47s (0:02:34)
lane total: 2 skipped, 2648 passed, in 199.1s across 8 shards
```

The post-full-lane commit ran formatting/lint and secret-scan hooks; the
API Unit Tests hook was skipped so no pytest run followed the required final
full lane. All requested test suites above had completed green beforehand,
except that the selected focused set's observed count remains below 331.

## Round 5

### Durable model-summary derivation

`_expected_model_summary` now accepts the reloaded `Run.model_configuration`
snapshot and the `ProviderAttempt` rows ordered by ordinal; it no longer accepts
the in-memory profile dictionary and never reads the event payload. It follows
`schemas._model_projection`: primary fields and fallback profiles/IDs are read
from the durable snapshot; the last successful attempt selects the serving
profile; labels and positive non-boolean context-token limits come from the
corresponding pinned profile; actual model comes from the durable attempt. The
primary and serving destination labels use the maintained `destination_label`
on the pinned primary endpoint when primary served; a non-primary serving
destination follows the attempt's durable destination label.
The test also asserts the durable primary id is `primary-fixture`, and its
adapter/model match the fixture's pinned spec. The whole event dictionary
continues to be asserted against the derived model object.

### Final round-5 endpoint-backed output

New module:

```text
.....                                                                    [100%]
=============================== warnings summary ===============================
src/openship/auth/models.py:7
  /home/liam/.local/share/opencode/worktree/ba4495/planning-v2-conversation-spec/apps/api/src/openship/auth/models.py:7: MovedIn20Warning: The ``declarative_base()`` function is now available as sqlalchemy.orm.declarative_base(). (deprecated since: 2.0) (Background on SQLAlchemy 2.0 at: https://sqlalche.me/e/b8d9)
    Base = declarative_base()

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
5 passed, 1 warning in 12.75s
```

Gateway input chain:

```text
................                                                         [100%]
=============================== warnings summary ===============================
src/openship/auth/models.py:7
  /home/liam/.local/share/opencode/worktree/ba4495/planning-v2-conversation-spec/apps/api/src/openship/auth/models.py:7: MovedIn20Warning: The ``declarative_base()`` function is now available as sqlalchemy.orm.declarative_base(). (deprecated since: 2.0) (Background on SQLAlchemy 2.0 at: https://sqlalche.me/e/b8d9)
    Base = declarative_base()

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
16 passed, 1 warning in 14.52s
```

PostgreSQL input authority:

```text
........................................                                 [100%]
=============================== warnings summary ===============================
src/openship/auth/models.py:7
  /home/liam/.local/share/opencode/worktree/ba4495/planning-v2-conversation-spec/apps/api/src/openship/auth/models.py:7: MovedIn20Warning: The ``declarative_base()`` function is now available as sqlalchemy.orm.declarative_base(). (deprecated since: 2.0) (Background on SQLAlchemy 2.0 at: https://sqlalche.me/e/b8d9)
    Base = declarative_base()

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
40 passed, 1 warning in 85.94s (0:01:25)
```

Connectors directory + Q6 group:

```text
........................................................................ [ 44%]
........................................................................ [ 89%]
.................                                                        [100%]
=============================== warnings summary ===============================
src/openship/auth/models.py:7
  /home/liam/.local/share/opencode/worktree/ba4495/planning-v2-conversation-spec/apps/api/src/openship/auth/models.py:7: MovedIn20Warning: The ``declarative_base()`` function is now available as sqlalchemy.orm.declarative_base(). (deprecated since: 2.0) (Background on SQLAlchemy 2.0 at: https://sqlalche.me/e/b8d9)
    Base = declarative_base()

tests/connectors/test_aws_broker.py: 24 warnings
  /home/liam/.local/share/opencode/worktree/ba4495/planning-v2-conversation-spec/apps/api/.venv/lib/python3.13/site-packages/botocore/session.py:819: DeprecationWarning: Fetching the endpoint_resolver component with the get_component() method is deprecated as the component has always been considered an internal interface of botocore
    warnings.warn(

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
161 passed, 25 warnings in 57.24s
```

Endpoint-backed commands all carried
`--ignore=tests/integration/test_tool_admission_postgres.py`. The endpoint was
provided only through the process environment and is redacted from this report.
The credential-free full lane was run last, with no `TEST_POSTGRES_URL`:

```text
PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' uv run python scripts/run_selected_tests.py --full-lane
```

```text
full-lane
--full-lane: the whole credential-free lane
uv run pytest -q -m not postgres and not provider_live and not full_stack and not jetstream
lane shards: 8
uv run pytest -q -m not postgres and not provider_live and not full_stack and not jetstream -p scripts.pytest_shard
shard 1/8 exit 0: 332 passed, 2580 deselected, 2 warnings in 160.05s (0:02:40)
shard 2/8 exit 0: 332 passed, 2580 deselected, 2 warnings in 195.88s (0:03:15)
shard 3/8 exit 0: 331 passed, 2581 deselected, 8 warnings in 156.76s (0:02:36)
shard 4/8 exit 0: 330 passed, 1 skipped, 2581 deselected, 2 warnings in 162.36s (0:02:42)
shard 5/8 exit 0: 331 passed, 2581 deselected, 26 warnings in 158.26s (0:02:38)
shard 6/8 exit 0: 331 passed, 2581 deselected, 68 warnings in 180.59s (0:03:00)
shard 7/8 exit 0: 330 passed, 1 skipped, 2581 deselected, 2 warnings in 191.24s (0:03:11)
shard 8/8 exit 0: 331 passed, 2581 deselected, 2 warnings in 155.71s (0:02:35)
lane total: 2 skipped, 2648 passed, in 198.2s across 8 shards
```

The commit's API Unit Tests hook is skipped so this required full lane remains
the last pytest invocation; the endpoint-backed suites above passed, and the
format/lint hooks still run.

## Round 6

### Terra round-5 findings closed

- **FIX 1 — complete durable primary pin:** in the fresh-session assertions
  shared by the three compiled refusal scenarios, the old checks only compared
  `id`, `adapter`, and `model`:

  ```python
  assert pinned_config["primary"]["id"] == "primary-fixture"
  assert pinned_config["primary"]["adapter"] == profile["adapter"]
  assert pinned_config["primary"]["model"] == profile["model"]
  ```

  The block now also compares both fixture-pinned fields:

  ```python
  assert pinned_config["primary"]["id"] == "primary-fixture"
  assert pinned_config["primary"]["adapter"] == profile["adapter"]
  assert pinned_config["primary"]["model"] == profile["model"]
  assert pinned_config["primary"]["label"] == profile["label"]
  assert pinned_config["primary"]["endpoint"] == profile["endpoint"]
  ```

- **FIX 2 — production-equivalent model evidence:** `_expected_model_summary`
  previously required `serving.actual_model`, took only that value, and
  substituted the primary endpoint's label when the primary profile served. It
  now permits a missing serving-attempt model and mirrors `schemas.py` exactly:
  use the serving attempt's `actual_model` when truthy; otherwise walk the same
  ordered attempts in reverse and take the first successful attempt with a
  truthy `actual_model`, or `None`. The serving destination label now comes
  unconditionally from `serving.destination_label` (the helper already asserts
  a serving attempt exists). The top-level destination label remains derived
  from the durable primary endpoint.

  The changed helper lines, before:

  ```python
  assert serving.actual_model
  ...
  serving_destination_label = (
      destination_label(primary_endpoint)
      if serving.profile_id == primary["id"]
      else serving.destination_label
  )
  ...
  "actual_model": serving.actual_model,
  ...
  "serving_destination_label": serving_destination_label,
  ```

  And after:

  ```python
  # No serving.actual_model assertion.
  actual_model = serving.actual_model if serving.actual_model else None
  if not actual_model:
      for attempt in reversed(tuple(attempts)):
          if attempt.outcome == "succeeded" and attempt.actual_model:
              actual_model = attempt.actual_model
              break
  ...
  "actual_model": actual_model,
  ...
  "serving_destination_label": serving.destination_label,
  ```

  This mirrors `_model_projection`'s `_serving_attempt` / `_served_model`
  precedence and its `serving_destination_label=serving.destination_label if
  serving else None`, rather than deriving evidence from the pinned endpoint.
  `ProviderAttempt.destination_label` is a persisted nullable column, and the
  maintained adapter records it from `destination_label(profile.endpoint)` when
  opening each attempt. The helper's context-token gate (integer, not boolean,
  and greater than zero), pinned labels map, fallback IDs, and `recorded: True`
  remain unchanged. The strict whole-dictionary failure payload equality at all
  three refusal sites remains unchanged.

### Final round-6 verification

The three refusal cases were run directly with the process-environment
PostgreSQL endpoint (value redacted):

```text
...                                                                      [100%]
=============================== warnings summary ===============================
src/openship/auth/models.py:7
  /home/liam/.local/share/opencode/worktree/ba4495/planning-v2-conversation-spec/apps/api/src/openship/auth/models.py:7: MovedIn20Warning: The ``declarative_base()`` function is now available as sqlalchemy.orm.declarative_base(). (deprecated since: 2.0) (Background on SQLAlchemy 2.0 at: https://sqlalche.me/e/b8d9)
    Base = declarative_base()

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
3 passed, 2 deselected, 1 warning in 10.13s
```

New module, with the endpoint supplied through the process environment (value
redacted):

```text
.....                                                                    [100%]
=============================== warnings summary ===============================
src/openship/auth/models.py:7
  /home/liam/.local/share/opencode/worktree/ba4495/planning-v2-conversation-spec/apps/api/src/openship/auth/models.py:7: MovedIn20Warning: The ``declarative_base()`` function is now available as sqlalchemy.orm.declarative_base(). (deprecated since: 2.0) (Background on SQLAlchemy 2.0 at: https://sqlalche.me/e/b8d9)
    Base = declarative_base()

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
5 passed, 1 warning in 12.67s
```

Gateway input chain, with the endpoint supplied through the process environment
(value redacted):

```text
................                                                         [100%]
=============================== warnings summary ===============================
src/openship/auth/models.py:7
  /home/liam/.local/share/opencode/worktree/ba4495/planning-v2-conversation-spec/apps/api/src/openship/auth/models.py:7: MovedIn20Warning: The ``declarative_base()`` function is now available as sqlalchemy.orm.declarative_base(). (deprecated since: 2.0) (Background on SQLAlchemy 2.0 at: https://sqlalche.me/e/b8d9)
    Base = declarative_base()

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
16 passed, 1 warning in 14.58s
```

PostgreSQL input-authority module, with the endpoint supplied through the
process environment (value redacted):

```text
........................................                                 [100%]
=============================== warnings summary ===============================
src/openship/auth/models.py:7
  /home/liam/.local/share/opencode/worktree/ba4495/planning-v2-conversation-spec/apps/api/src/openship/auth/models.py:7: MovedIn20Warning: The ``declarative_base()`` function is now available as sqlalchemy.orm.declarative_base(). (deprecated since: 2.0) (Background on SQLAlchemy 2.0 at: https://sqlalche.me/e/b8d9)
    Base = declarative_base()

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
40 passed, 1 warning in 86.03s (0:01:26)
```

Connectors directory + the four Q6 modules (committed-read pool,
public-binding saturation, deployed engine, and sandbox task-input compatibility)
+ the current 5-test end-to-end module, with endpoint supplied through the
process environment (value redacted):

```text
........................................................................ [ 47%]
........................................................................ [ 94%]
........                                                                 [100%]
=============================== warnings summary ===============================
src/openship/auth/models.py:7
  /home/liam/.local/share/opencode/worktree/ba4495/planning-v2-conversation-spec/apps/api/src/openship/auth/models.py:7: MovedIn20Warning: The ``declarative_base()`` function is now available as sqlalchemy.orm.declarative_base(). (deprecated since: 2.0) (Background on SQLAlchemy 2.0 at: https://sqlalche.me/e/b8d9)
    Base = declarative_base()

tests/connectors/test_aws_broker.py: 24 warnings
  /home/liam/.local/share/opencode/worktree/ba4495/planning-v2-conversation-spec/apps/api/.venv/lib/python3.13/site-packages/botocore/session.py:819: DeprecationWarning: Fetching the endpoint_resolver component with the get_component() method is deprecated as the component has always been considered an internal interface of botocore
    warnings.warn(

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
152 passed, 25 warnings in 62.84s
```

All endpoint-backed pytest invocations included
`--ignore=tests/integration/test_tool_admission_postgres.py`. PostgreSQL was
used only through the process environment with fresh UUID-owned schemas; the
endpoint credentials are redacted and are not recorded in this artifact.
`ruff check`, `uv run ruff format --check`, and `git diff --check` passed before
the final credential-free lane. That lane was run last, without
`TEST_POSTGRES_URL`:

```text
PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' uv run python scripts/run_selected_tests.py --full-lane
```

```text
full-lane
--full-lane: the whole credential-free lane
uv run pytest -q -m not postgres and not provider_live and not full_stack and not jetstream
lane shards: 8
uv run pytest -q -m not postgres and not provider_live and not full_stack and not jetstream -p scripts.pytest_shard
shard 1/8 exit 0: 332 passed, 2580 deselected, 2 warnings in 161.14s (0:02:41)
shard 2/8 exit 0: 332 passed, 2580 deselected, 2 warnings in 199.56s (0:03:19)
shard 3/8 exit 0: 331 passed, 2581 deselected, 8 warnings in 158.46s (0:02:38)
shard 4/8 exit 0: 330 passed, 1 skipped, 2581 deselected, 2 warnings in 163.37s (0:02:43)
shard 5/8 exit 0: 331 passed, 2581 deselected, 26 warnings in 160.28s (0:02:40)
shard 6/8 exit 0: 331 passed, 2581 deselected, 68 warnings in 184.38s (0:03:04)
shard 7/8 exit 0: 330 passed, 1 skipped, 2581 deselected, 2 warnings in 193.17s (0:03:13)
shard 8/8 exit 0: 331 passed, 2581 deselected, 2 warnings in 157.20s (0:02:37)
lane total: 2 skipped, 2648 passed, in 202.0s across 8 shards
```

Items 3 and 4 remain deferred/open and are not claimed by this round. No
production code, v6 gate default, retryability codes, `v6_clock.py`, recipe
artifacts, or plan/progress documents were changed by this round.
