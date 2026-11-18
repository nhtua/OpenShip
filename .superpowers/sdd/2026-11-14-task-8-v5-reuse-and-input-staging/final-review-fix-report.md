# Final whole-branch review fix report (C1 + I1)

Branch `task/planning-v2-conversation-spec`, base head `283a91f`. Both authorized
fix-wave findings addressed in one wave; nothing else touched.

## C1 — credential redaction (tracked doc)

`task-8B-report.md` lines 45, 120, 126, 136 quoted the authorized test endpoint
verbatim. Redacted the credential-bearing value on exactly those four lines to the
established sibling convention — `task-8D3-report.md:52` renders
`postgresql://<authorized-test-credentials>@127.0.0.1:55432/openship_test`, so the
same `<authorized-test-credentials>` placeholder was substituted for the credential
segment here. Rest of the report untouched.

Verification (tree-wide, after the edit; the searched token spelling is itself
redacted here so this report stays credential-free):

```
$ git grep -n '<authorized-test-password-token>'
grep exit: 1   # zero hits in the tracked tree
```

## I1 — downgrade guards (own-refusal pattern)

`039_conversation_sessions.py` and `043_task_allowances.py` dropped their v6 tables
unconditionally on downgrade. Added own-table row-count guards mirroring the
maintained pattern of `040_task_run_bindings.py:152-168` /
`044_task_allowance_clock_ownership.py:131-151` (`bind = op.get_bind()`;
`SELECT COUNT(*)` on the tables the migration owns; `raise RuntimeError("refusing
to downgrade: ...")` before the drop path). Empty tables keep the existing drop
path unchanged. Upgrade paths and all other migration files untouched; no
alembic revision wiring changed.

- `039`: refuses while `conversation_sessions`, `session_checkpoint_receipts`,
  `session_entries` or `session_stage_records` hold rows
  ("refusing to downgrade: v6 conversation-session, checkpoint-receipt,
  session-entry or stage-record data would be discarded").
- `043`: refuses while `task_allowances` or `task_work_reservations` hold rows
  ("refusing to downgrade: v6 task allowance or work-reservation data
  would be discarded").

Test coverage extended in `apps/api/tests/test_task_state.py`, following the
maintained pinned-revision downgrade pattern (upgrade to the pinned revision,
seed one row in an owned table, pinned downgrade target, refusal text asserted in
stderr, no-mutation + unchanged `alembic_version` assertions):

- `test_planning039_downgrade_refuses_owned_session_rows_without_mutation`
  (4 parametrizations, `planning039` → `inbox038`)
- `test_planning039_downgrade_drops_empty_session_tables` (empty drop path stays green)
- `test_planning043_downgrade_refuses_owned_allowance_rows_without_mutation`
  (2 parametrizations, `planning043` → `planning042`)
- `test_planning043_downgrade_drops_empty_allowance_tables` (empty drop path stays green)

## Focused test outputs (every invocation with the `--ignore` opt)

New-case selection first:

```
$ uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py -m "not postgres and not provider_live and not full_stack and not jetstream" tests/test_task_state.py -k "planning039 or planning043_downgrade"
8 passed, 32 deselected, 1 warning in 12.06s
```

Focused migration/state + session-lane modules (the shared-SQLite modules that
downgrade across 039/043 in one process, plus `test_task_state.py`):

```
$ uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py -m "not postgres and not provider_live and not full_stack and not jetstream" tests/test_task_state.py tests/test_conversation_session_models.py tests/test_session_admission.py tests/test_session_history.py tests/test_session_stage_replay.py tests/test_task_input_bindings.py tests/test_task_current_lifecycle.py
188 passed, 1 warning in 102.79s (0:01:42)
```

## Credential-free FULL LANE, run LAST

Command (from `apps/api`, endpoint removed from the environment):

```
$ env -u TEST_POSTGRES_URL PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' uv run python scripts/run_selected_tests.py --full-lane
full-lane
--full-lane: the whole credential-free lane
uv run pytest -q -m not postgres and not provider_live and not full_stack and not jetstream
lane shards: 8
uv run pytest -q -m not postgres and not provider_live and not full_stack and not jetstream -p scripts.pytest_shard
shard 1/8 exit 0: 333 passed, 2587 deselected, 2 warnings in 166.35s (0:02:46)
shard 2/8 exit 0: 333 passed, 2587 deselected, 2 warnings in 170.18s (0:02:50)
shard 3/8 exit 0: 332 passed, 2588 deselected, 8 warnings in 159.36s (0:02:39)
shard 4/8 exit 0: 331 passed, 1 skipped, 2588 deselected, 2 warnings in 159.71s (0:02:39)
shard 5/8 exit 0: 332 passed, 2588 deselected, 51 warnings in 160.94s (0:02:40)
shard 6/8 exit 0: 332 passed, 2588 deselected, 43 warnings in 182.12s (0:03:02)
shard 7/8 exit 0: 331 passed, 1 skipped, 2588 deselected, 2 warnings in 227.13s (0:03:47)
shard 8/8 exit 0: 332 passed, 2588 deselected, 2 warnings in 156.74s (0:02:36)
lane total: 2 skipped, 2656 passed, in 229.6s across 8 shards
```

All 8 shards exit 0; 0 failed; 2 skipped (unchanged). 2,656 passed = baseline
2,648 + the 8 new SQLite guard/refusal/cleanup cases. Floor ≥2,647 / 2 / 0 met.
