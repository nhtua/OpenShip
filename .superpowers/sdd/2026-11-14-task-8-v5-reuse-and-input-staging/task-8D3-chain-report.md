# Task 8D3-G chain qualification report

## Status

Round 4 addresses two independent-review evidence gaps only. The scoped
round-3 Gates A–D evidence remains unchanged. Round-4 targeted verification and
the required final safe full lane passed; 8D3-G acceptance is pending
independent review. No
8D3, 8E, 8F, or parent Task 8 acceptance is claimed. Round-1 and round-2 status
below is historical and superseded by later evidence.

## Round 1 baseline call-path map and projection test (historical)

Mapped production path:

`ToolGateway.execute_tool` (`src/openship/execution/gateway.py:181`) →
`_admit` / `admit_operation` (`src/openship/execution/admission.py:282`,
operation pins resolved at `:196-252`, persisted at `:533`) →
`_resolve_dispatch` (`gateway.py:638-708`) → handler (`gateway.py:459`) →
`python_execute` (`src/openship/sandboxes/python_tool.py:274`, persisted pins
rehydrated at `:295-306`) → `prepare_execution`
(`src/openship/sandboxes/tool.py:268`, pre-read validation at `:380`,
post-read validation at `:436`) → maintained sandbox selection and client.

The new test only exercises gateway interruption projection; it does **not**
traverse the mapped chain above. The approved synthetic provider transport
pattern remains `OpenSandboxClient(..., http=httpx.AsyncClient(transport=httpx.MockTransport(route)))`
as in `tests/sandboxes/test_tool.py:326-334`; no real-provider behavior is
claimed.

`gateway.py`'s `_PRE_DISPATCH_MESSAGES` previously omitted task-input failure
codes, and `_finish_failure` / `_interrupted` converted unknown codes into
`provider_unavailable` / `execution_interrupted`. The scoped change extends
that existing map with actionable safe messages for the staging authority,
binding, plan/session, availability, and digest codes; it adds no adapter and
does not change refusal conditions.

### Round-1 RED / GREEN

From `apps/api`, RED:

`uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_task8_gateway_input_chain.py -x`

Result: failed as expected on `task_input_binding_revoked`; actual projected
code was `execution_interrupted`.

GREEN used the same command after extending `_PRE_DISPATCH_MESSAGES`; the new
projection cases passed in the focused run below. Limitation: these cases invoke
`_interrupted` directly, not `execute_tool` with a staging refusal. The required
real-gateway RED/GREEN evidence remains outstanding.

Codes specifically covered by the new regression: `task_input_binding_revoked`,
`task_input_scope_mismatch`, `task_input_plan_changed`,
`task_input_session_changed`, and `task_input_digest_changed`. Additional
staging authority/binding codes were added to the message map, but not all
possible `task_input_*` codes were individually verified through a real
gateway dispatch. Unknown codes still intentionally project generically.

### Round-1 chain bytes, fresh reload, and consumer authority

Not qualified in this unit. No distinct producer/consumer gateway runs were
connected in a new chain test; no provider-route upload bytes or exact
`ArtifactRef` (`id`, SHA-256, size, media type) were asserted from that route;
no fresh-session pin/binding chain reload was performed. Distinct producer vs
consumer profile/connector/credential identifiers and actual gateway denials
through profile resolution, capability admission, and executable-source
authorization remain unproven here.

### Round-1 PostgreSQL

The required new PostgreSQL chain variant, contention between pin rehydration
and staging, zero-staged-byte assertion, and full-column preservation check
were not added. Existing authority integration module verification:

`TEST_POSTGRES_URL` supplied through the process environment:
`uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/integration/test_task_input_authority_postgres.py`

Result: **39 passed**. This is existing authority-module evidence, not evidence
for the missing gateway chain or its contention variant.

## Verification performed

The seven previously focused suites plus the new projection test, with the
required ignore:

`uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_task8_gateway_input_chain.py tests/test_workspace_task_input_flow.py tests/test_task_input_dispatch_staging.py tests/test_task_input_bindings.py tests/execution/test_gateway.py tests/sandboxes/test_tool.py tests/sandboxes/test_python_tool.py tests/test_sandbox_task_input_compatibility.py`

Result: **185 passed, 1 skipped** (one existing SQLAlchemy deprecation warning).

Ruff check passed for the production and test files. Ruff format check passed
for the new test; checking the whole touched gateway file reports existing
formatting differences in unrelated sections, which were not reformatted to
avoid broad unrelated churn. `git diff --check` passed. The successful commit
hooks also passed API Ruff Lint, API Unit Tests, and staged Rayloc scan.

Final safe credential-free lane:

`PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' uv run python scripts/run_selected_tests.py --full-lane`

Result: **2,576 passed, 2 skipped**, across 8 shards. The prohibited test module
was explicitly ignored; it was not run or collected.

## Residual gates / blockers

- Real full-chain test with actual staged bytes observed at the mock provider
  route, exact artifact identity, distinct runs, and fresh-session reload.
- Real gateway-driven staging refusal projection RED/GREEN.
- Distinct producer/consumer authority identifiers and actual gateway denial
  proof for profile, capability, and executable-source checks.
- PostgreSQL chain/contention variant with no staged bytes and full-column
  evidence preservation.
- 8F composed worker scope; separate entry-point consolidation.
- `runs/task_graph.py:1148-1151` admission HTTP 409 swallowing into
  `ProviderError("unsupported_capability")` is 8F scope and was not changed.
- Deployed SQLite qualification and public-binding saturation remain open.

The v6 feature gate remains production-disabled; no `v6_clock.py` changes or
Task 12 allowances/grants were made. The coordinator's existing unstaged plan
and Task 8E report were not intentionally edited. The prohibited
`tests/integration/test_tool_admission_postgres.py` was never run or collected.

## Round 2 continuation — stopped at Gate A production blocker

Round 1 remains committed in `465236f` and report correction `77b2d45`.
The gateway refusal-map extension and helper-level `_interrupted` regression
remain useful historical/current projection coverage, but they do not establish
real-gateway projection behavior.

Gate A was started incrementally with an actual producer
`workspace_read_file` gateway publication, maintained
`bind_workspace_reads_for_step`, and a distinct successor consumer run. The
consumer dispatch used `ToolGateway.execute_tool` with `task_step_context`,
persisted input refs on its operation row, and reached the maintained
`python_execute` handler. The sandbox transport was configured as the required
client-level `OpenSandboxClient` plus `httpx.MockTransport`; no upload or command
reached the mock provider.

The Gate A SQLite RED command, from `apps/api`, was:

`uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_task8_gateway_input_chain.py::test_gateway_dispatch_rehydrates_persisted_task_pin_and_stages_exact_bytes -x`

It fails at the fresh-session pin rehydration assertion. Captured persisted
`input_artifact_refs` contains the expected artifact and a serialized pin, but
`OperationInputPin.model_validate(item["pin"])` raises five Pydantic validation
errors because `binding_id`, `task_id`, `plan_id`, `session_id`, and the nested
artifact UUID are JSON strings rather than Python `UUID` instances. The real
`python_execute` handler catches that validation error at
`src/openship/sandboxes/python_tool.py:294-308` and raises
`ProviderError("invalid_response")`; the actual gateway then projects this to
`provider_unavailable` at `src/openship/execution/gateway.py:478-480`.
Instrumented evidence confirms `prepare_execution` was never called and the
mock route received no upload or command. Thus exact-byte staging, pin
re-hydration, and gateway-driven refusal projection cannot be qualified on this
tree.

This is a real production defect on the required chain, not a fixture-only
failure. In accordance with the round-2 stop rule, no production fix was made,
no gateway RED/GREEN was claimed, and Gates B, C, and D were not attempted.
No PostgreSQL chain schema was created. The continuation has no commit.

The known whole-file Ruff-format exception is unchanged: coordinator verification
established that `uv run ruff format --check src/openship/execution/gateway.py`
fails identically on the base blob `d59fb22`, with the same unrelated compact
formatting differences. No unrelated gateway sections were reformatted. The new
chain test file passes Ruff check and format check; `git diff --check` passes.

## Round 3 — authorized minimal pin rehydration fix and qualification

The coordinator adjudicated the Gate A failure and authorized one minimal
production change. `OperationInputPin` is strict/frozen and forbids extras;
persisted pins are JSON-mode values. Python `model_validate` therefore rejected
UUID strings even though the equivalent JSON payload validates strictly. The
single production rehydration site, now at
`src/openship/sandboxes/python_tool.py:393`, now uses
`OperationInputPin.model_validate_json(json.dumps(item["pin"]))`, matching the
adjacent `ArtifactRef.model_validate_json` call. The persisted JSON shape and
strict model were not changed.

TDD and regression evidence:

- The round-2 RED remains recorded above: the real gateway chain produced
  `invalid_response` in the handler and generic `provider_unavailable` at the
  gateway, with no preparation or provider upload.
- GREEN after the one-site fix:
  `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_task8_gateway_input_chain.py`
  — **13 passed** on the final module tree, including SQLite and the
  UUID-owned PostgreSQL cases.
- The positive test asserts the JSON round-trip pin equals the exact admitted
  `OperationInputPin`, the fresh-session operation row contains its persisted
  pin, the binding reload matches its exact artifact reference, and the
  provider's multipart route receives the committed artifact bytes exactly
  once as an individual uploaded part. Artifact `id`, SHA-256, `size_bytes`,
  and media type are asserted from the pin and reloaded binding/artifact.
- The malformed-UUID case changes the persisted pin to `task_id="not-a-uuid"`
  after admission and before handler rehydration. JSON validation still raises
  Pydantic `ValidationError`; the handler records `ProviderError("invalid_response")`,
  the gateway refuses with `provider_unavailable`, and neither preparation nor
  provider upload occurs. This verifies strict malformed-input refusal without
  weakening validation.
- Round-4 strengthens “neither preparation nor provider upload occurs” with
  an explicit `preparation_calls` counter. Its wrapper increments before
  delegating to the real `sandbox_tool.prepare_execution`; the malformed-pin
  assertion requires `preparation_calls == 0`, while retaining the negative
  JSON `ValidationError`, handler `invalid_response`, gateway
  `provider_unavailable`, and empty actual-upload capture. Thus zero calls to
  preparation (not merely zero preparation exceptions) is demonstrated. Other
  no-upload cases in this report do not claim that preparation was skipped;
  staging-refusal cases do call preparation and assert their exact staging
  result.

The actual chain hops exercised are `ToolGateway.execute_tool`
(`execution/gateway.py:193-223`) → `_admit` / `admit_operation`
(`gateway.py:627-632`, `execution/admission.py:282-291`, pins resolved at
`:426-441` and serialized on the operation row) → `_resolve_dispatch`
(`gateway.py:650-708`) → the registered `python_execute` handler →
`sandboxes/python_tool.py:356-394` (fresh operation-row read and JSON pin
rehydration) → `prepare_execution` (`sandboxes/python_tool.py:458`,
`sandboxes/tool.py:268`, pin checks at
`:316-380`, bytes loaded at `:383-435`, locked recheck at `:436`) →
`get_or_create_sandbox` and the maintained HTTP client. The client-level
synthetic `OpenSandboxClient`/`httpx.MockTransport` captures actual multipart
file-part bytes; internal staging buffers are not used as byte-proof.

Gateway projection RED/GREEN evidence:

- For RED, the `_PRE_DISPATCH_MESSAGES` entry for
  `task_input_plan_changed` was temporarily removed to restore base behavior.
  Command:
  `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py 'tests/test_task8_gateway_input_chain.py::test_gateway_dispatch_rehydrates_persisted_task_pin_and_stages_exact_bytes[plan-change]' -x`
  — **failed as expected**: real `ToolPublicationError("task_input_plan_changed")`
  was observed in preparation, but the gateway returned
  `provider_unavailable`. The message-map entry was immediately restored.
- GREEN: real gateway chain mutation scenarios for binding revocation, plan
  revision change, and session epoch change each returned the exact
  `task_input_*` code and actionable safe message, with no upload reaching the
  mock provider. They passed in the 13-test module run above.
- Round-4 adds the required second real-gateway RED demonstration using the
  committed `task_input_session_changed` map entry. On the test process only,
  the test temporarily removes that entry immediately before invoking the
  epoch-change consumer `execute_tool` call and restores it in `finally`
  immediately after the call. Exact command:
  `TASK8D3_GATEWAY_MAP_RED=task_input_session_changed uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py 'tests/test_task8_gateway_input_chain.py::test_gateway_dispatch_rehydrates_persisted_task_pin_and_stages_exact_bytes[epoch-change]' -x`
  — **1 passed** with assertions observing underlying preparation staging code
  `task_input_session_changed` and gateway projection `provider_unavailable`,
  zero upload, and one preparation call. The map entry is restored even if
  `execute_tool` raises; the passing test confirms the expected generic
  projection during this temporary RED demonstration. GREEN restoration
  command:
  `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py 'tests/test_task8_gateway_input_chain.py::test_gateway_dispatch_rehydrates_persisted_task_pin_and_stages_exact_bytes[epoch-change]' -x`
  — **1 passed**, observing the mapped `task_input_session_changed` projection.
  This is temporary pre-fix-behavior evidence against the committed map, not a
  changed or weakened production state.
- PostgreSQL plan-change interleaving mutates through a second session after
  handler pin rehydration and before preparation. The observer sees revision
  2; staging returns `task_input_plan_changed`, and no upload is recorded.
  Full-column snapshots show the pre-existing binding, plan row, and artifact
  unchanged; the task row differs only in the intentionally changed revision
  and digest.

Denial and authority outcomes:

- **Profile:** proven through a real `execute_tool` call. The consuming profile
  is admitted against its pinned profile catalog, then the mounted runtime
  profile changes before dispatch. Gateway profile resolution returns `changed`;
  the provider creates no sandbox and executes no command.
- **Capability:** proven through consumer `execute_tool`; a producer-only
  `workspace_read_file` ref is refused as `unsupported_capability`.
- **Executable source:** proven through consumer `execute_tool`; a second
  producer-published artifact, absent from consumer admitted refs, is refused
  as `tool_input_unavailable` when supplied as `source_id`.
- **No producer identifier leakage:** producer and consumer profile,
  connector, and credential identifiers are textually distinct. The consumer's
  persisted admitted inputs and `_resolve_dispatch`-resolved execution config
  contain the consumer markers and none of the producer markers. This is
  configuration/admission evidence; no actual connector credential lookup is
  part of this Python execution.

PostgreSQL chain qualification uses the existing `authority_pg` fixture from
`tests/integration/test_task_input_authority_postgres.py`, which provisions and
cleans a fresh UUID-owned migrated schema only. The chain module with the
authorized endpoint passed **13 passed** including SQLite and both PostgreSQL
cases. The authority module independently passed **39 passed**. No database
was created or dropped.

Focused verification on the completed implementation:

- Seven focused suites:
  `uv run pytest -q --ignore=tests/integration/test_tool_admission_postgres.py tests/test_workspace_task_input_flow.py tests/test_task_input_dispatch_staging.py tests/test_task_input_bindings.py tests/execution/test_gateway.py tests/sandboxes/test_tool.py tests/sandboxes/test_python_tool.py tests/test_sandbox_task_input_compatibility.py`
  — **180 passed, 1 skipped**.
- Combined with the five round-1 projection cases this preserves the requested
  **185 passed, 1 skipped** focused baseline; the complete new module adds
  eight chain/denial/PostgreSQL cases.
- Ruff check passed on `gateway.py`, `python_tool.py`, and the new module.
  Ruff format check passed on `python_tool.py` and the new module.
  `python_tool.py` required whole-file formatting (style-only changes outside
  the one-line fix) to meet the requested format gate. The whole-file
  `gateway.py` exception is unchanged and verified on base `d59fb22` as
  described above; it was not reformatted.
- `git diff --check` passed.
- Round 4 reran the chain module (**13 passed**), seven focused suites
  (**180 passed, 1 skipped**), and PostgreSQL authority module (**39 passed**),
  each with the explicit prohibited-test ignore. Ruff check passed for the
  changed test module; Ruff format check passed for it. The pre-existing
  `gateway.py` whole-file format exception remains unchanged.
- Final safe credential-free full lane on the round-4 test tree:
  `PYTEST_ADDOPTS='--ignore=tests/integration/test_tool_admission_postgres.py' uv run python scripts/run_selected_tests.py --full-lane`
  — **2,582 passed, 2 skipped**, across 8 shards in 210.8 seconds. The
  prohibited fixed-database module was explicitly excluded and never run or
  collected.

Round 2's stop condition is superseded by the authorized single-site fix and
later evidence above. Still residual: entry-point consolidation;
`runs/task_graph.py:1148-1151` 409 swallowing (8F scope); deployed SQLite
qualification; public-binding saturation; actual connector-credential lookup;
and the broader 8F composed worker journey. No 8D3, 8E, 8F, or parent Task 8
acceptance is claimed.
