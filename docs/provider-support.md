---
type: reference
summary: Which provider tuples OpenShip can claim to serve, at which state, and the evidence each state rests on.
status: proposed
date: 2026-10-20
---

# Provider Support

This is the only place OpenShip states what it can serve. A claim here is a
claim about a **tuple** — one adapter, one endpoint implementation, one
requested model — never about a family or a brand. Anything the matrix does
not state, the product does not assume.

## How to read the matrix

Three states, in order. A tuple moves forward only on evidence, and the
evidence is named next to it.

| State | What it means | What it does **not** mean |
| --- | --- | --- |
| `fixture-tested` | The shared conformance suite passes for this adapter against a synthetic transport: text, stream, error, cancel, and usage cases all behave. | Nothing about a real deployment. No model was observed, no ceiling was measured, no price was incurred. |
| `live-qualified` | The opt-in test named in the row completed against the declared tuple and destination. | That a person accepts the result. Qualification is necessary, not sufficient. |
| `accepted` | A person reviewed that live result and chose **accept**. Only then does the tuple become one the browser offers as a default. | — |

Credentials are resolved from operator bindings and are never recorded in this
document. The current local checkout has completed the bounded qualifications
listed below; no tuple is marked `accepted` until a person reviews the evidence.

## The matrix

| Tuple | Adapter | Endpoint implementation / API version | Requested model | Observed model | SDK | Effective capabilities | Mandatory test results | Live qualification | User acceptance | State |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `openai` · Chat Completions, fixture tuple | `openai` | `chat-completions` | *not stated* | *not observed* | `openai` 3.24.0 | streaming and usage reporting; other capabilities depend on the exact declared profile | shared conformance, OpenAI adapter tests and tool-call contract fixtures pass | no model tuple claimed | n/a | `fixture-tested` |
| `openai` · Chat Completions · GPT-6 Luna tool use | `openai` | `chat-completions` | `gpt-6-luna` | `gpt-6-luna` | `openai` 3.24.0 | streaming, usage reporting, one function call per response with parallel calls disabled; JSON-mode output when a turn asks for it (fixture-tested; not live-qualified); no token counting or attachments | OpenAI adapter/tool contract tests pass; opt-in model → Brave call → final-answer smoke passed | `tests/live/test_tool_provider_smoke.py`, one declared destination, no fallback, two model requests and one bounded Brave invocation; 2026-10-20 UTC | pending | `live-qualified` |
| `openai` · Responses · GPT-6.1 Sol tool use | `openai` | `responses` | `gpt-6.1-sol` | `gpt-6.1-sol` | `openai` 3.24.0 | streaming, usage reporting (including cached-input and reasoning counts), one function call per response with parallel calls disabled, pinned reasoning effort `low` (`none` is refused for this model at this endpoint); encrypted reasoning stays in a bounded private continuation replayed statelessly; JSON-mode output when a turn asks for it (fixture-tested; not live-qualified); no token counting or attachments | Responses adapter/continuation and durable-continuation tests pass; opt-in Responses qualification passed | `tests/live/test_responses_qualification.py`, one text turn and one tool-call→local-result→continued-turn journey at `api.openai.com`, `store=False` and no provider-stored state asserted; 2026-11-06 UTC | pending | `live-qualified` |
| `openai` · Responses · GPT-6.1 Terra tool use | `openai` | `responses` | `gpt-6.1-terra` | `gpt-6.1-terra` | `openai` 3.24.0 | as above with pinned reasoning effort `low` | as above | as above; 2026-11-06 UTC | pending | `live-qualified` |
| `openai` · Responses · GPT-6 Luna tool use | `openai` | `responses` | `gpt-6-luna` | `gpt-6-luna` | `openai` 3.24.0 | as above with pinned reasoning effort `low` | as above | as above; 2026-11-06 UTC | pending | `live-qualified` |
| `brave_web_search` · Brave Search API | maintained OpenShip capability | `GET /res/v1/web/search` | n/a | n/a | none (`httpx` transport) | one fixed query, at most one normalized result, fixed HTTPS destination, immutable result artifact in full-stack lane | contract and provider conformance pass; live bounded request passed | `tests/live/test_search_tools.py`; 2026-10-20 UTC; manifest `93b2e49bdd5962ca6af25b6e05f9ced5e2c73843d87bdbf837f83700eaa00414`; implementation `9baf5986aa371c037dedc4cb9b4076926b3c7cb3235a7e5a83c0df7bf90ccf8d` | pending | `live-qualified` |
| `tavily_web_search` · Tavily Search API | maintained OpenShip capability | `POST /search` | n/a | n/a | none (`httpx` transport) | one fixed query, at most one normalized result, fixed HTTPS destination, immutable result artifact in full-stack lane | contract and provider conformance pass; live bounded request passed | `tests/live/test_search_tools.py`; 2026-10-20 UTC; manifest `03f92df233d262242ac1006b920a5b8c095ad28ed76464d44cdfb77c3e80d2ac`; implementation `65869a7bf59c926c190aaf69ea31f7cf603d35ad1d539a9a309e1a3169f62ca0` | pending | `live-qualified` |
| `anthropic` · Messages | `anthropic` | `messages` | *not stated* | *not observed* | `anthropic` 1.13.0 (the version this environment resolves) | streaming, usage reporting (per-field counts; this API reports no total), token counting through the provider's own counter; no tool calls, no structured output, no attachments | 10 of the 11 conformance cases (the eleventh is a shape only Chat Completions produces) + 20 adapter cases green (`tests/providers/test_conformance.py`, `tests/providers/test_anthropic.py`) | pending — no credential configured | pending | `fixture-tested` |
| `google` · Gemini Developer API | `google` | `generate-content` streaming over `v1` | *not stated* | *not observed* | `google-genai` 2.30.1 (the version this environment resolves) | streaming, usage reporting (per-field counts, including this API's own total, a cached count, and a thought count), token counting through the provider's own counter; no tool calls — a predicted call is never executed here — no structured output, no attachments | 10 of the 11 conformance cases (the eleventh is a shape only Chat Completions produces) + 24 adapter cases green (`tests/providers/test_conformance.py`, `tests/providers/test_google.py`) | pending — no credential configured | pending | `fixture-tested` |
| `openai_compatible` · Chat Completions at a declared endpoint | `openai_compatible` | `chat-completions` / the profile's own `api_version` | *not stated* | *not observed* | none — the adapter reads HTTP directly (`httpx` 0.28.1, already a declared dependency) | streaming, usage reporting only where the profile declares the endpoint reports it; tool calls (single function call per response with `parallel_tool_calls=false`), JSON-mode `structured_output`, and optional `reasoning_budget_tokens` / `reasoning_effort` (fixture-tested); no token counting or attachments | 11 of the 11 conformance cases + 20 adapter cases green (`tests/providers/test_conformance.py`, `tests/providers/test_openai_compatible.py`) | pending — no such endpoint is installed in this checkout | pending | `fixture-tested` |

The requested/observed model columns stay empty on a `fixture-tested` tuple
on purpose. The conformance suite runs against a fixture model at a fixture
endpoint, so no real model name belongs in that row. **Model context and
output limits, tokenizer and pricing schedules, and accepted aliases come only
from a tuple's own evidence** — a ceiling an operator declared is a
declaration, not a qualification, and it stays marked as such until a live
turn confirms it.

## Task execution is a separate claim from tool use

The tool-use rows above qualify **one model request → one tool call → one
continued answer**. Phase 7A's agentic tasks are a different claim: a plan the
server validates, several admitted steps, pinned sandbox profiles, verification
against recorded evidence, and explicit recovery choices. Nothing in the matrix
above says a tuple can run tasks, and no tuple may be offered for tasks until
its own live agentic journey passes.

That claim has its own selector and its own evidence:
`OPENSHIP_LIVE_AGENTIC_TASKS=1` with an explicitly named tool-capable profile
(`OPENSHIP_LIVE_TOOL_PROFILE_ID`), fallbacks disabled, the operator's pinned
profiles file, the authorized OpenSandbox endpoint and key file, and a
disposable PostgreSQL service and broker. The command is in the
[agentic task runbook](operations/opensandbox.md#agentic-task-activation-rollback-and-crash-recovery--2026-11-10).

**Status: not run.** The Phase 7A fixture journeys qualify the product's
behaviour against a scripted model transport; they qualify no tuple here, and
they are recorded as fixture evidence in
[validations](validations.md#phase-7a-agentic-task-journeys--qualification-boundary-2026-11-10).
Task admission stays disabled per deployment (`AGENTIC_TASKS_ENABLED`,
`AGENTIC_TASK_PROFILE_IDS`) until a tuple earns the row. A profile that
declares `tool_calls` is **not** thereby qualified for tasks, and enabling a
profile for tasks is an operator decision with its own cost shape: one turn
bills planning, per-step, verification and repair calls.
## Declaring a profile (redacted)

Profile configuration is non-secret. `MODEL_PROFILES_JSON` is a JSON array;
every field the adapter needs is explicit, and arbitrary SDK kwargs are not
accepted. The supplied OpenAI example uses `gpt-6-luna`; it names no real key.

```json
[
  {
    "id": "primary",
    "label": "OpenAI GPT-6 Luna",
    "adapter": "openai",
    "model": "gpt-6-luna",
    "endpoint": "https://api.openai.com/v1",
    "api_version": "chat-completions",
    "credential_ref": "OPENAI_API_KEY",
    "capabilities": {
      "streaming": true,
      "usage_reporting": true,
      "max_output_tokens": 4096,
      "tool_calls": true,
      "parallel_tool_calls": false
    },
    "allowed_fallback_profile_ids": ["backup"],
    "qualified_model_aliases": [],
    "adapter_options": {
      "adapter": "openai",
      "output_limit_parameter": "max_completion_tokens",
      "tool_call_reasoning_effort": "none"
    }
  }
]
```

`adapter_options` is discriminated by adapter, and the contract refuses a
profile that omits or invents one: `openai` needs `output_limit_parameter`
(because some models reject `max_tokens`) and may declare
`tool_call_reasoning_effort: "none"` for Chat Completions models that require
it on function calls. For `api_version: "responses"` the shape is different
and required: `output_limit_parameter` must be `max_output_tokens` and
`reasoning_effort` must be one of `none`, `low`, `medium`, `high` or `xhigh`
(`none` is refused for `gpt-6.1-sol`, whose Chat Completions function calls
are refused at this endpoint anyway), and `tool_call_reasoning_effort` must
not appear. The pinned API version selects the adapter; no request is routed
between the two shapes on its own. GPT-6 Luna's Chat Completions function
calls require this setting ([model documentation](https://developers.openai.com/api/docs/models/gpt-6-luna)).
`anthropic` needs
`server_side_fallback`, `google` needs `native_api_version` and
`automatic_function_calling`, and `openai_compatible` needs
`endpoint_implementation`, `authentication`, `stream_usage_supported` and
`output_limit_parameter` (with optional `reasoning_budget_tokens` and `reasoning_effort`).

## What `structured_output` means on the wire (2026-11-11)

`structured_output` is a request-level capability, not a profile-wide mode: a
turn asks for it by adding the name to its capability requirements, and
`validate_request` refuses a profile that does not declare it before any
dispatch - the same rule that already governs `tool_calls`. Prose chat turns
ask for nothing, so their wire request is unchanged.

| API version | Wire form when a turn asks | What it buys |
| --- | --- | --- |
| `chat-completions` | `response_format={"type": "json_object"}` | the provider is asked for one JSON object |
| `responses` | `text={"format": {"type": "json_object"}}` | the provider is asked for one JSON object |

JSON mode guarantees valid JSON, not the envelope's shape: a truncated answer
is still an output-limit failure, and the run's own validators remain the only
authority on which keys and values a task stage may publish. Strict
`json_schema` output would additionally constrain that shape, but the request
contract has no per-request schema carrier yet, so it is a proposal rather than
an implemented claim.

Evidence: the adapter pins (`tests/providers/test_openai.py`,
`tests/providers/test_openai_responses.py`) assert both wire forms and that a
prose turn sends neither; the stage pin (`tests/test_task_inference.py`)
asserts a task stage's own request carries the requirement;
`tests/providers/test_contracts.py` pins the refusal for a profile that does
not declare it. None of this live-qualifies a tuple: the live lanes above stay
`pending`.

## Environment mapping

| Variable | Read where | Secret? |
| --- | --- | --- |
| `MODEL_PROFILES_JSON` | at startup, once per process, when the registry is built | no |
| `MODEL_DEFAULT_PROFILE_ID` | the profile that answers when the browser chooses nothing | no |
| `MODEL_MAX_TOKENS` | the output ceiling a turn asks for, when a profile declares none | no |
| `WORKFLOW_RUN_TIMEOUT_SECONDS` | installation run deadline in seconds (default 1800; range 1–3600), pinned at submission for chat and model-free tools | no |
| `MODEL_CONTEXT_TOKENS` | default declared context window (128000); explicit provider declarations can only reduce it | no |
| `MODEL_MAX_CONTEXT_BYTES` | normalized request byte guard (default 2097152), pinned with model limits | no |
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, and any name a profile's `credential_ref` gives | only where a client is constructed | **yes** |
| `BRAVE_SEARCH_API_KEY`, `TAVILY_API_KEY` | only inside the selected search handler | **yes** |
| `TEST_POSTGRES_URL` | the durable-pipeline test lane | throwaway |
| `OPENSHIP_LIVE_SEARCH_TOOL_ID` | exactly one explicitly selected Brave or Tavily qualification | n/a |
| `OPENSHIP_LIVE_TOOL_PROFILE_ID` | the explicitly selected OpenAI tool-capable profile qualification | n/a |
| `OPENSHIP_LIVE_PROFILE_ID` | the legacy text-only provider smoke test | n/a |
| `OPENSHIP_LIVE_QUALIFICATION=responses-tool-call` | selects the Responses text-and-tool-call qualification; `OPENSHIP_LIVE_PROFILE_ID` names the pinned Responses profile it qualifies | n/a |

A credential is named by reference and its value is read in exactly one place.
That is what lets a catalog, an event, a checkpoint, a log line, and a
browser all speak about a profile without ever carrying what it costs to
serve it.

## Keyless local compatibility

A profile may declare no credential at all — the shape is
`openai_compatible` with `authentication: "none"` pointed at a private host
(`localhost`, a loopback, a bare container name, or a private IP). Plain `http`
is accepted only for those hosts; for a public host it is refused, because an
insecure public destination is a mistake an operator cannot see in a catalog.

The adapter that serves this shape is in this build. A keyless profile is
offered as usable — there is no binding to be missing — and its request carries
no authorization at all, because the installation's own environment is never
read for a destination the operator named separately. What is still refused is
a declaration that cannot be used: a profile that asks for bearer
authentication but names no binding for it is a configuration error, stated in
the catalog rather than guessed at.

## Default and fallback behaviour

* **Default.** `MODEL_PROFILES_JSON` must declare at least one profile and
  `MODEL_DEFAULT_PROFILE_ID` must name one of them. A missing declaration or
  unknown default produces an actionable configuration error. Model names and
  endpoints belong in profiles; `OPENAI_MODEL` and `OPENAI_BASE_URL` do not
  configure this application.
* **Fallback.** A fallback is only offered where the profile that answers
  declares it in `allowed_fallback_profile_ids`. The browser shows the opt-in
  only then, the store refuses a fallback that profile does not allow, and the
  runner admits a fallback on its own merits before asking it. A fallback is
  never taken silently.
* **Unavailable profiles are shown, not hidden.** A profile this installation
  cannot serve appears in the catalog with a reason (`missing_credentials`,
  `adapter_unavailable`, `configuration_error`) and no button. The service
  boots with the reason rather than failing, so a missing key is something a
  person can act on.

## Limits

One shared budget spans the initial call, every retry, and any fallback:
`max_attempts` (default 3), `run_timeout_seconds` (1800),
`request_timeout_seconds` (45), `max_context_bytes` (2 MiB), and optional
`max_total_tokens` / `max_cost_usd` ceilings. No SDK retries on its own —
`max_retries=0` on the OpenAI and Anthropic clients, one attempt in the
Gemini client's transport options — and the Gemini adapter also disables the
two SDK behaviours that would make one attempt into several requests
(`automatic_function_calling`, `automatic_continuation`). So the number of
generation requests a turn makes is the number the tests count. A provider
that reports usage only when asked is asked.

Set `WORKFLOW_RUN_TIMEOUT_SECONDS` to adjust the overall deadline without
editing profile JSON. For tool-enabled chat, admission pins the smaller of
this setting and the selected profile's timeout into its execution snapshot;
model-free tool runs pin the installation setting directly. Tool network
timeouts remain separate. Restart both API and worker to apply changes to new
runs; existing run snapshots and persisted deadlines are preserved.

`MODEL_CONTEXT_TOKENS=128000` supplies `capabilities.context_tokens` when it is
omitted. Explicit provider declarations are capped by the installation value,
never inflated. Remove an older explicit `8192` declaration to inherit the
new default. Profile JSON may be formatted across multiple lines inside a
single-quoted `.env` value, as shown in both `.env.example` files.

The context declaration is not an exact local token counter. The OpenAI
adapter still has no qualified counter; local admission uses
`MODEL_MAX_CONTEXT_BYTES` over UTF-8 messages, function schemas and tool
results, and the provider validates its actual token window. These are
independent ceilings, without a claimed bytes-per-token conversion or silent
history truncation. Explicit profile byte limits may reduce the installation
guard.

Supported OpenAI models enable prompt caching by default. The adapter retains
that behavior, sends unchanged message prefixes, and preserves reported
`cached_input_tokens`; it does not force retention options across models.
Prefix reuse is required for a hit, and cached input still occupies context.
See [OpenAI prompt caching](https://developers.openai.com/api/docs/guides/prompt-caching).

## Tool-enabled chat

Chat-v2 uses the qualified OpenAI Chat Completions adapter to expose only the
exact search capabilities pinned to the run and still enabled by the
installation. Each completed tool call goes through the same audited
`ToolGateway` as an explicitly attached search; tool arguments, results and
provider call IDs are saved as complete transcript entries before the next
model turn. A disabled tool is omitted from later function definitions while
its already completed call/result remains valid conversation history.

One durable budget covers all model turns and retries: at most three model
turns, three generation attempts, two tool calls, 1800 seconds by default, 4,000 output
tokens per request and 12,000 reserved output tokens for the run. Context
admission counts the UTF-8 JSON size of normalized messages, function schemas
and tool results. Output reservations are not refunded when the provider omits
usage. A profile's optional total-token and cost ceilings also apply across
every turn and retry, using the run's durable reservations. These limits are
implementation guardrails, not a claim that an exact provider invoice or model
context ceiling has been measured. The `gpt-6-luna` OpenAI Chat Completions
tuple passed one opt-in tool-call qualification with exactly one selected
Brave capability. This is transport and contract evidence, not model-quality
or ranking evidence. The direct live handler checks do not create durable
operation IDs. Separately, the synthetic PostgreSQL chat, manual-search, and
workspace-restore lanes passed against the local PostgreSQL 15 service on
2026-10-20; those prove durable pipeline behavior, not a provider-backed browser
journey. The profile remains `live-qualified`, not `accepted`. The original
live qualification recorded its UTC date but no exact wall-clock timestamp.

Before each generation attempt, durable budget admission checks whether another
tool could still be followed by a final answer. It accounts for the remaining
tool calls, model turns, attempts (including retries), and output reservations.
When no such allowance remains, the OpenAI adapter sends `tool_choice: "none"`
with the same tool definitions and completed results, so the model can answer
from what it has collected. It retains the profile's tool reasoning setting.
This uses the documented [Chat Completions tool-choice control](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create).
An unexpected tool request on that final attempt is rejected before gateway
dispatch with `tool_limit_exceeded`, and is recorded as a failure rather than
a timeout. The independent tool-admission call-count guard remains enforced.

A pinned `api_version: "responses"` profile is served by a separate Responses
adapter: `store=False`, `parallel_tool_calls=False`, an explicit `reasoning.effort`
from the pinned option, and `include=["reasoning.encrypted_content"]`. Every
completed model turn persists a bounded private continuation (at most 128
items and 512 KiB per turn, counted against `max_context_bytes`) under the
run's transcript fence; resuming a tool call replays that saved provider
items plus the local tool result, never a provider-stored
`previous_response_id`, and a continuation whose profile revision, model, or
destination no longer matches the pinned run is refused before any request.
Encrypted reasoning stays inside that private record: it never reaches
published events, logs, or browser projections. Tool schemas that strict mode
cannot express (dynamic-map `additionalProperties`) send `strict=False` while
the canonical server-side validation of arguments stays authoritative.

The Terra docs-vs-observed gap is recorded, not relied on: model
documentation pins Terra to Responses, and a live Chat Completions turn with
`reasoning_effort: none` also answered at this endpoint on 2026-11-06
([research notes](reviews/2026-11-06-openai-model-protocol-research.md)); the product
follows the documented Responses shape. Sol refuses Chat Completions function
calls at this endpoint and refuses `none`, so Responses is its only qualified
shape. Rolling out is an operator decision: a run's pinned model snapshot
never migrates between API versions, and switching an installation's profiles
means editing `.env` and restarting services, which needs explicit permission.

## Credential rotation and revocation

Because a credential is read where a client is built, rotating a value needs
no code change and no run rewrite: a run already executing keeps the snapshot
it pinned, and the next turn resolves whatever the binding now holds.
Revoking a value leaves the profile in the catalog as unavailable with
`missing_credentials` — the browser explains it, and an already-pinned run is
not re-pinned to something else.

## Migration and rollback constraints

Profile ids and their pinned snapshots are UUID-keyed and the id/foreign-key
columns are native `uuid` on PostgreSQL (see the alembic chain). Rolling back
a revision that introduced profiles drops the pinned snapshots of runs that
were mid-flight; the durable record of those runs stays, and their provider
claim becomes "not recorded" rather than a guess. Rollback is therefore safe
for history and lossy for in-flight runs — which is why a running worker is
reconciled rather than resumed across a schema change.

## Where provider data goes

A destination is an origin and a path, never a place to hide a secret: an
endpoint may not carry userinfo, a query string, or a fragment, and `http` is
refused for a public host. What a browser may see is a **destination label**
(host and path), never the endpoint's own shape. Provider content is stored in
the record (events, messages, attempts) and never in a checkpoint's
serialization; the checkpoint test reads the saver's own tables to prove no
credential value reaches them.

## Cancellation is not a stopped meter

Closing a stream is not the same as stopping a generation. When OpenShip
cancels, it stops consuming and closes the connection; a provider may keep
generating after that point and may bill for work that was never read. The
bounded behaviour this repo guarantees is about **local** I/O — the stream
closes within two seconds of an observed cancellation, and no late assistant
message or further retry is published. Nothing here claims the remote meter
stopped.

## Qualification record

Live qualification is opt-in and contacts the exact configured provider. The
bounded tests require explicit destination IDs, refuse missing prerequisites
before network access, never print credentials, and do not assert stable search
rankings:

```bash
cd apps/api && OPENSHIP_LIVE_SEARCH_TOOL_ID=brave_web_search \
  uv run pytest tests/live/test_search_tools.py -m provider_live -q

cd apps/api && OPENSHIP_LIVE_SEARCH_TOOL_ID=tavily_web_search \
  uv run pytest tests/live/test_search_tools.py -m provider_live -q

cd apps/api && OPENSHIP_LIVE_TOOL_PROFILE_ID=primary \
  OPENSHIP_LIVE_SEARCH_TOOL_ID=brave_web_search \
  uv run pytest tests/live/test_tool_provider_smoke.py -m provider_live -q

cd apps/api && OPENSHIP_LIVE_QUALIFICATION=responses-tool-call \
  OPENSHIP_LIVE_PROFILE_ID=sol-responses \
  MODEL_PROFILES_JSON='[ ...one or more pinned api_version "responses" profiles... ]' \
  uv run pytest tests/live/test_responses_qualification.py -m provider_live -q
```

The Responses lane re-declares its profile from `MODEL_PROFILES_JSON` because
the shared test installation otherwise declares only synthetic profiles; the
credential binding still resolves from the environment. On 2026-11-06 the
lane passed for `sol-responses`, `terra-responses` and `luna-responses`
(two model requests each: one text turn and one
tool-call→local-result→continued-turn journey), and a selected lane missing
its profile prerequisite failed rather than skipping.

Run without a credential configured, it fails with the reason the
installation cannot serve that profile rather than skipping — which is the
honest state, and the reason names the binding, never a value.


## Chat API

Chat uses one durable path: `POST /api/runs/{conversation_id}/turns` accepts
an idempotent turn and returns HTTP 202. The worker executes its pinned model
profile, and the browser reads the run and replays conversation events through
`GET /api/conversations/{conversation_id}/events/stream`. Conversation listing,
message history, and worker-generated conversation titles use this same path.
There is no Phase 1 `POST /api/chat/{conversation_id}/messages` endpoint or
direct OpenAI chat service. Historical database migrations preserve stored
conversations and runs; they do not enable an alternate chat implementation.
