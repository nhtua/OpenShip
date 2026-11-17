# 8E-Q7 unit report — structural connector boundary qualification

## Result and scope

The new module is `apps/api/tests/test_task_input_bound_consumer_connector_denials.py`.
No production code changed. The maintained-code conjunction “bound step-input
consumer reaches the search credential broker” is structurally absent; this
change records that boundary instead of changing the broker or widening gateway
error handling.

## Bound workspace-read: binding present, not consumed

The fixture persists a producer run, a produced artifact, and its
`TaskInputBinding` before dispatch. Producer run, consumer run, connector, and
credential identifiers are distinct. The consumer executes the matching
`workspace_read_file` capability reference against an unavailable artifact and
receives the maintained `artifact_not_found` refusal. The consumer operation
does not consume the persisted binding. This case proves binding presence only;
the separate Python case below proves consumption. It observes that no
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

## Bound `python_execute`: binding consumed

The new end-to-end case uses the accepted `PythonLane`, `_v6_task`, and
`_prior_run` helpers. It enables `planning_v2_enabled` in the test only, pins
the `python_execute` reference, persists the producer artifact binding, and
passes its artifact id through `input_ids` plus the current task-step context.
The gateway admits the matching operation; `resolve_chat_inputs` authorizes
the selected artifact and `resolve_operation_input_pins` resolves its durable
binding (`admission.py:394-441`). The test verifies the persisted operation pin
identifies that binding and step, and observes the staged input bytes reaching
the sandbox preparation.

The consumer operation succeeds with no error (there is no connector
classification); the `SearchCredentialBroker` constructor observer records
zero constructions. The precise broker eligibility gate is
`gateway.py:254-255`: the Python manifest has schema version 1 and no
`connector_kinds`, so the schema-v2/v3 connector guard is false. The consuming
step reaches and passes input resolution but does not reach a broker call.

The durable-state comparison uses row counts and these specific fields:
producer `ToolOperation` `(id, status)`; producer `Artifact`
`(id, sha256, size_bytes, originating_operation_id)`; task binding
`(id, producer_run_id, artifact_id, artifact_sha256)`; and producer
`TaskStepAttempt` `(id, operation_id, status)`. Those values and counts are
equal before dispatch, after dispatch, and after rollback followed by a fresh
session. These assertions establish no new rows in those scopes and those
listed fields unchanged; they do not assert every field of every row is
unchanged. The consumer operation is separate and contains the exact durable
input pin. Producer run, consumer run, connector, credential, artifact, and
binding identifiers are distinct.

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

Therefore the broker denial family is UNREACHABLE from a bound consumer: the
only capability that consumes bound step inputs is `python_execute`, whose
manifest cannot select the connector branch. Binding PRESENT is established by
the workspace-read case; binding CONSUMED is established only by the successful
Python case above. The new module separately exercises real
`SearchCredentialBroker` lookups against persisted connector rows for revoked
credential, disabled connector, expired credential, missing credential, missing
revision, kind mismatch, and unavailable store. The separate gateway
pre-dispatch projection cases inject each closed broker refusal and are not
evidence of a real broker denial during bound-input consumption.

Plainly: the real broker is proven to return `connector_revoked`,
`connector_unavailable` (disabled connector), `connector_expired`,
`connector_scope_denied` (missing credential/revision and kind mismatch), and
`credential_store_unavailable` for the cases above. Credential state is
constrained to `active` or `revoked` (`connectors/models.py:137-139`), and the
persistable `revoked` credential state is checked before the non-active
fallback (`broker.py:87-96`). Other non-active states are excluded by that
constraint. The gateway projection cases use an injected error and are
explicitly not presented as real broker lookups. The broker denial family is
UNREACHABLE from a bound consumer.

## Fixture/setup failures (not behavioral RED evidence)

There was no behavioral RED evidence: production code was never changed.
Round-one setup failures were fixture/setup failures: the first binding attempt
had no persisted producer and refused with `task_input_scope_mismatch`; an
assumption that a schema-v1 workspace manifest had `connector_kinds` raised
`AttributeError`; and a test attempted an invalid non-active credential value,
which the database check constraint rejected.

In round two, the initial bound-Python attempt failed before exercising binding
authority because its fixture omitted the submission-pinned `selected_artifacts`
reference. The observed refusal was `tool_input_unavailable` in
`resolve_chat_inputs` (`admission.py:190-191`), before
`resolve_operation_input_pins`. Adding the accepted submission pin corrected
the fixture; the end-to-end consuming case then passed. This was a fixture/setup
failure, not a production defect, and no production files were modified.
One subsequent test run also caught an `UnboundLocalError` from placing the
distinct-artifact/binding assertion before those fixture rows were created;
moving the assertion after fixture creation resolved this test-setup error.

## Verification

Every pytest invocation included
`--ignore=tests/integration/test_tool_admission_postgres.py`. That fixed-database
module was not run, collected, or cleaned.

- New module: **14 collected, 14 passed**.
- Gateway input chain with PostgreSQL endpoint configured:
  **16 passed, 0 skipped**.
- `tests/integration/test_task_input_authority_postgres.py`:
  **40 passed, 0 failed**.
- Accepted 13-module focused set with PostgreSQL endpoint configured:
  **331 passed, 0 skipped**.
- Connector + pool/public-saturation/deployed-engine/compatibility group with
  PostgreSQL endpoint configured plus the new module: **161 passed, 0 skipped**.
- Ruff check: passed. Ruff format check: passed. `git diff --check`: passed.
- Credential-free full lane (run once, last, without `TEST_POSTGRES_URL`):
  `lane total: 2 skipped, 2647 passed, in 198.1s across 8 shards`.
  The command exited successfully and met the ≥2,646 passed baseline.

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
