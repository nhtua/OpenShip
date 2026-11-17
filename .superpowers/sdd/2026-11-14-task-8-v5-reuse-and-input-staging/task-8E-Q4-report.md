# Task 8E Q4 qualification report

## Status

**Q4 round 2 in progress; no 8E overall, 8F, or parent Task 8 acceptance is
claimed.**

## Projection contract

Round 2 follows the coordinator authorization in the brief: the round-1
provider-contract blocker is superseded. The step-0 docstring landed in
`b92503b` and states that caller-held, uncommitted operations refuse as
`task_input_workspace_read_uncommitted` (`inputs.py:712-724`).

The gateway task-step refusal set from the brief is
`task_input_workspace_read_required`, `task_input_workspace_read_ambiguous`,
`task_input_workspace_read_changed`, `task_input_workspace_read_incomplete`,
`task_input_workspace_read_uncommitted`, `task_input_authority_changed`,
`task_input_session_changed`, `lease_lost`, `tool_input_unavailable`,
`unsupported_capability`, and `task_input_committed_read_unavailable`.
`ProviderError.SAFE_MESSAGES` now includes the nine task-input codes not
previously in its vocabulary; existing `lease_lost` and
`unsupported_capability` entries and every existing entry's copy are unchanged.
No new code was added to `RETRYABLE_ERROR_CODES`; all nine new classifications
are authority/selection/state refusals that require refreshed user input or
state, not retry-in-place.

First round-2 commit changed paths:

```text
apps/api/src/openship/providers/errors.py
.superpowers/sdd/2026-11-14-task-8-v5-reuse-and-input-staging/task-8E-Q4-report.md
```

## Regression evidence

Provider vocabulary regression:

- `test_task_input_refusal_codes_are_safe_nonretryable_provider_errors`:
  **RED** at `b92503b`, all 9 parameter cases raised
  `ValueError: unknown provider error code`; implementation is now present and
  awaits GREEN verification.

Accepted 8D3-G chain assertions were not changed or weakened.

## Verification

The focused RED command explicitly ignored
`tests/integration/test_tool_admission_postgres.py`: 9 failed as expected from
unknown provider codes, 30 deselected. No endpoint was required for this unit
test. Final verification is pending. The fixed-database module was not run or
collected.

## Remaining blockers

- Deployed SQLite classification.
- Public-binding saturation.
- Connector-credential lookup.
- The composed 8F journey.

The required Q4 task-graph regressions and verification matrix remain pending.
