# Task 8F round 1 report

Base and final production tree: `c03ed4d3dda162076d19ba6c0c81d6f5badf5e65`.
No production source files were changed. The required production diff is empty.

## Verified

- The new chat-v6 dispatch path refuses when `settings.planning_v2_enabled` is
  false: `test_chat_v6_task_path_is_refused_when_planning_gate_is_off` passes.
  The flag is monkeypatched only in this test; the production default remains
  unchanged.
- New module: 1 collected, 1 passed.

## Blockers / acceptance status

This round does **not** prove the composed journey or close 8F. In particular:

1. **Composed read → binding → staging → reload → sandbox reuse/expiry:** open.
   The new test does not compose these steps. Existing unit/component evidence
   was not substituted for the required single maintained-flow journey.
2. **Compiled chat-v6 binding refusals:** all three are open and were **not**
   reached at the compiled surface:
   - `task_input_workspace_read_required`: not reached.
   - `task_input_workspace_read_ambiguous`: not reached.
   - `task_input_workspace_read_changed`: not reached.

   This round did not establish a sufficiently supplied fake-model sequence
   that passes task assessment, planning, tool-call transcript admission, and
   reaches `task_graph.py` step preparation (`:1097-1104`). No refusal,
   provider projection, `SAFE_MESSAGES` equality, structured cause, or durable
   before/after/rollback state is claimed.
3. **Blocking-only-current-work, no same-name aliasing, policy/profile and
   foreign-scope refusal, committed-operation reload without redispatch:** open.
   These are not exercised in the new module.
4. **Gate-off refusal:** verified only at `resolve_graph` dispatch. The
   broader end-to-end gate behavior remains open.

The missing coverage is a test-fixture/workflow limitation in this round; no
production defect was demonstrated. Per the brief, production code was not
modified. No PostgreSQL credential or URL is included in this report.

## Verification

New-module run (full output):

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
========================= 1 passed, 1 warning in 1.29s =========================
```

Ruff formatting was run first; `ruff format` reported the file unchanged,
`ruff check` passed, `ruff format --check` reported already formatted, and
`git diff --check` passed. The full required focused lanes, connector/Q6 group,
and credential-free full-lane run were not run. This round therefore remains
incomplete and must not be treated as acceptance evidence.
