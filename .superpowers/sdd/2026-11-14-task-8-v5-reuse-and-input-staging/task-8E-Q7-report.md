# 8E-Q7 unit report — structural connector boundary qualification

## Result and scope

The new module is `apps/api/tests/test_task_input_bound_consumer_connector_denials.py`.
No production code changed. The maintained-code conjunction “bound step-input
consumer reaches the search credential broker” is structurally absent; this
change records that boundary instead of changing the broker or widening gateway
error handling.

## Bound workspace-read consumer case

The fixture persists a producer run, a produced artifact, and its
`TaskInputBinding` before dispatch. Producer run, consumer run, connector, and
credential identifiers are distinct. The consumer executes the matching
`workspace_read_file` capability reference against an unavailable artifact and
receives the maintained `artifact_not_found` refusal. The consumer operation
does not produce a `TaskStepAttempt`, and the fixture asserts counts for
producer operations, producer artifacts, task attempts, and bindings before,
after, and after rollback in a fresh session. It also observes that no
`SearchCredentialBroker` was constructed.

The earlier 8C identity failures were:

- `admission.py:319-324`: a capability outside the run’s pinned
  `allowed_capabilities` is refused as `unsupported_capability`.
- `gateway.py:659-669`: the admitted operation’s capability id, version, and
  manifest digest must match its reference or dispatch is `changed`.

This fixture pins and dispatches the same `workspace_read_file` reference, so
those identity checks pass. The next maintained boundary is the local workspace
handler’s artifact lookup, which refuses the deliberately unavailable artifact.
The broker is not constructed.

## Structural reachability and denial evidence

Bound input resolution is gated to `python_execute` in
`apps/api/src/openship/execution/admission.py:347-400`. The
`python_execute` manifest is schema version 1, has no credential binding, and
has no `connector_kinds` at `apps/api/src/openship/capabilities/catalog.py:612-635`.
The broker branch requires schema version 2 or 3 plus `connector_kinds` at
`apps/api/src/openship/execution/gateway.py:254-255` (the corresponding
publication check is at `:1176-1177`). Search manifests are schema version 2,
carry the connector kind and `web_search` operation at
`apps/api/src/openship/capabilities/catalog.py:215-244`.

Therefore the broker denial family cannot be exercised by a bound
`python_execute` consumer: that is an absent path in maintained code, not a
reachable conjunction lacking a test. The new module separately exercises the
real `SearchCredentialBroker` lookup against persisted connector rows for
revoked credential, disabled connector, expired credential, missing credential,
missing revision, kind mismatch, and unavailable store. It also exercises the
gateway’s maintained pre-dispatch projection for every closed broker code;
that projection test injects the broker refusal and is not evidence that a
bound consumer reached the broker. Existing accepted connector and gateway
tests remain the evidence for other broker/gateway behaviors.

Plainly: the real broker is proven to return `connector_revoked`,
`connector_unavailable` (disabled connector), `connector_expired`,
`connector_scope_denied` (missing credential/revision and kind mismatch), and
`credential_store_unavailable` for the cases above. A non-active credential
state cannot be persisted under the current database check constraint
(`connector_credentials.state IN ('active', 'revoked')`); the disabled
connector branch proves the required `connector_unavailable` code. All
connector denials remain upstream of a bound consumer because no maintained
bound-consumer-to-broker path exists. The gateway projection cases use an
injected error and are explicitly not presented as real broker lookups.

## RED observation

The first new-module run failed as expected while establishing fixture
authority: binding refused with `task_input_scope_mismatch` because the
artifact’s producer run did not yet exist. After adding a persisted,
distinct producer run, the next run exposed that workspace-read schema-v1
manifests do not define `connector_kinds`; the test was corrected to treat the
field as absent. A later non-active-state case hit the database check constraint
before broker execution; that case was removed, and the valid disabled
connector case remains.

## Verification

Every pytest invocation included
`--ignore=tests/integration/test_tool_admission_postgres.py`. That fixed-database
module was not run, collected, or cleaned.

- New module: **13 collected, 13 passed**.
- New module + `test_task_input_bindings.py` + all `tests/connectors/` modules:
  **208 passed, 0 skipped**.
- Gateway input chain with PostgreSQL endpoint configured:
  **16 passed, 0 skipped**.
- `tests/integration/test_task_input_authority_postgres.py`:
  **40 passed, 0 failed**.
- Accepted 13-module focused set with PostgreSQL endpoint configured:
  **331 passed, 0 skipped**.
- Pool/public-saturation/deployed-engine/compatibility group with PostgreSQL
  endpoint configured: **19 passed, 0 skipped**.
- Ruff check: passed. Ruff format check: passed. `git diff --check`: passed.
- Credential-free full lane (run once, last, without `TEST_POSTGRES_URL`):
  `lane total: 2 skipped, 2646 passed, in 220.2s across 8 shards`.
  The command exited successfully; this exceeds the ≥2,633 passed baseline.

PostgreSQL verification used the process environment URL against the existing
test database and UUID-owned test schemas only. No database was created or
dropped. This report contains no credential values.

## Production diff and commit paths

`git diff 8353541864f34ff8e8a06f34deb63adff90364c6 -- apps/api/src/openship`
produced zero bytes. Production code was not changed. The only intended commit
paths are:

- `apps/api/tests/test_task_input_bound_consumer_connector_denials.py`
- `.superpowers/sdd/2026-11-14-task-8-v5-reuse-and-input-staging/task-8E-Q7-report.md`

No plan documents or the parent `task-8E-report.md` are included.

The final commit's `git diff --name-only HEAD^..HEAD` is:

```text
apps/api/tests/test_task_input_bound_consumer_connector_denials.py
.superpowers/sdd/2026-11-14-task-8-v5-reuse-and-input-staging/task-8E-Q7-report.md
```
