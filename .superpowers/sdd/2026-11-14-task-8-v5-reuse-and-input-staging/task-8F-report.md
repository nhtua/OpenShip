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
