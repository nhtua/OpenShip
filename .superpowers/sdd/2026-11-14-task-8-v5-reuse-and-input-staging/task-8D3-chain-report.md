# Task 8D3-G chain qualification report

## Status

Partial; **not accepted**. This attempt confirmed and minimally fixed the
gateway's task-input refusal-code allowlist. The full gateway → persisted pin →
maintained Python handler → staging → sandbox-provider chain, the actual
gateway-driven denial matrix, and the PostgreSQL chain variant were not
implemented or qualified. No 8D3, 8E, 8F, or parent Task 8 acceptance is
claimed.

## Production path and change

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

## RED / GREEN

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

## Chain bytes, fresh reload, and consumer authority

Not qualified in this unit. No distinct producer/consumer gateway runs were
connected in a new chain test; no provider-route upload bytes or exact
`ArtifactRef` (`id`, SHA-256, size, media type) were asserted from that route;
no fresh-session pin/binding chain reload was performed. Distinct producer vs
consumer profile/connector/credential identifiers and actual gateway denials
through profile resolution, capability admission, and executable-source
authorization remain unproven here.

## PostgreSQL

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
