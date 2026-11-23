---
type: story
summary: Community validation of OpenShip concepts against DevOps pain points gathered from Reddit, Hacker News, and developer forums.
status: approved
date: 2026-09-22
---

# OpenShip Ideas — Community Validation

Based on online discussions from Reddit, Hacker News, and DevOps communities, this document validates OpenShip's core ideas against real user feedback and pain points.

---

## Strongly Validated Concepts

### 1. Co-Pilot, Not Replacement ✅

- "AI is more reliable as a decision-support layer rather than a full automation engine"
- "Agentic DevOps has a place, but not as full automation. More like copilots that watch, summarize, and propose, while engineers retain control"
- "AI to automatically manage infra? Hell no! AI to help me out with boilerplate, error fixing? Hell yeah!"

### 2. Document-Driven, Requirements-First ✅

- "Documentation is what typically holds most of this automation back, but it works amazingly well when stuff is documented"
- "Requirements aren't tossed over the wall to Ops"
- Strong consensus that well-defined requirements are critical for automation success

### 3. Human-in-the-Loop at Decision Points ✅

- "The key was being conservative with what we let it automate vs just recommend"
- "As long as you're carefully reviewing and understanding the code, I think it's totally fine"
- Fear of AI "fixing" things that break compliance boundaries

### 4. Chat-First Entry Point ✅

- "Instead of you adapting to the tools, the AI adapts to your request"
- Users are already comfortable with ChatGPT-style interfaces
- But also: "Don't blindly chat along. AI is a tool that needs tuning" → supports document-driven workflow underneath

## Validated by Pain Points

### 5. Workflow Templates as First-Class Objects ✅

- "You have to learn to use Agents effectively as an engineer, there's a learning curve, and new work patterns"
- "Creating deterministic islands - aka bash scripts - as you go so agents accumulate automation"
- Users want proven patterns, not to reinvent the wheel each time

### 6. Git Integration & PR-Based Workflow Sharing ✅

- "SDLC for infra as code follows the same best practices as SDLC for anything else"
- "Enforce pull requests and reviews, basic linters and automated tests"
- Git is already the trust model for infrastructure code

### 7. Security Scanning for Shared Workflows ✅

- "AI agents are shipping faster than anyone can track them. Most engineering orgs now run dozens in production with no shared inventory"
- "The agent only had read permissions into AWS. Don't be a fool, cover your tool."
- Security and trust are major concerns

## Real Use Cases Mentioned

Users consistently mention these practical scenarios:

- Log triage and incident response
- Terraform plan checks
- CI/CD optimization and automation
- Automated incident summaries
- Deploying applications to production
- Managing infrastructure changes safely

These align directly with OpenShip's planned workflow templates (provision/build, investigation/debug, CI/CD creation).

## Key Insight

The recurring theme is: **engineers want AI that understands context, proposes solutions, and executes safely — but they want to remain in control.** OpenShip's design (requirements → design → plan → human approval → execute) maps precisely to this expectation.

The chat-first home page with workflow template selection underneath is also validated — users want both the familiar conversational entry point AND structured, proven workflows they can trust.

## Engineering validation records

This page records community validation of OpenShip concepts; it is not a
delivery or build record. Implementation evidence belongs with the feature
runbooks. For Phase 6C sandbox images, see the
[local image validation record](operations/opensandbox.md#local-image-validation-record-2026-11-07).

### Phase 7A agentic task journeys — qualification boundary (2026-11-10)

What was validated, and where each boundary stays synthetic, for the Phase 7A
continuous-task journeys in
`apps/api/tests/full_stack/test_agentic_tasks.py`. Command lines, counts and
per-journey assertions are recorded with the plan that owns them
([Phase 7A plan, Task 16](superpowers/plans/2026-11-08-phase7a-agentic-planning-and-execution.md)).
This is fixture qualification only: it is not live-provider qualification and
not user acceptance, and the live gates in that plan remain open.

| Boundary | Status in the selected lane |
| --- | --- |
| Model transport | Synthetic. A deterministic stage script answers the v5 protocol turns from `apps/api/tests/fixtures/agentic_tasks/`; provider selection, budgets, transcripts and the model-attempt records around it are the product's own. |
| External source | Synthetic. A canned weather CSV and logs JSON are served to the real `download_file` capture through the real URL policy gate; the illustrative invalid public URL is never contacted. |
| Sandbox transport | **Real.** The OpenSandbox HTTP client runs against the authorized loopback gateway (`127.0.0.1:18080`) with authenticated preflight, creating one sandbox per chart step from the operator's profile snapshot at its pinned immutable image ID (`logs-data` → `sha256:260308ad02e5…`). Nothing in the lane stubs the sandbox transport, and the lane fails when the gateway is not answering. |
| Durable runtime | Real. A disposable PostgreSQL database, the run queue, leases and reconciler, the v5 task graph, the tool gateway, the artifact store, the event/outbox path and the authenticated preference door. |
| Browser | Real. Chromium through the repository's `playwright.full-stack.config.ts` against the vite dev server proxying the same API process. |

Unqualified by these fixtures, and therefore still open: live-manager
immutable-image execution, the separately authorized provider tuple for tasks,
real provider fault injection, and the user's inspection and acceptance of the
chart, progress, known-repair, source-blocker and recovery views.

### Changed-file test selection — measurement (2026-11-10)

What the narrowed commit gate costs, and what the full lane still costs, measured
on this tree. Design and rules:
[the spec](superpowers/specs/2026-11-10-changed-file-test-selection-design.md);
steps and pinned behaviours:
[the plan](superpowers/plans/2026-11-10-changed-file-test-selection.md).

| Measurement | Result |
| --- | --- |
| Import graph build (`apps/api/src` + `apps/api/tests`, stdlib `ast`, no cache) | 1185 modules, 9039 import edges, 0.63 s (re-measured 2026-11-10 after the relative-import fix) |
| `apps/api/src/openship/runs/tasks/projections.py` staged alone | 1 selected module, 1 passed, 4.32 s (6.6 s wall) |
| `apps/api/src/openship/runs/service.py` staged alone | 109 selected modules |
| `apps/api/src/openship/chat/service.py` (no test imports it) | full lane: "maps to no test module" |
| `apps/web/src/stores/taskProgress.ts` staged alone | plan `changed`, 13 suites / 201 tests, 4.26 s (5.9 s wall) |
| `--explain` on both launchers | API: plan, per-file reasons, exact command, nothing run; web: plan `changed`, suites it reaches, exact command, no vitest process started |
| `uvx pre-commit run --all-files` (new config) | 7 hooks passed in 4 s: ruff, the poc suite, API ruff, `vue-tsc` and the web suite ran over the tree. The two test hooks read the index, so with nothing staged they selected nothing (see the caveat in `docs/development.md`). |
| `bash scripts/openship-verify` (full lane, tree at `f787a28`) | Python lane `2051 passed` in 148.6 s across 8 shards (256-257 passed each); `vue-tsc --noEmit` clean; web `400 passed` in 42 files; `rayloc` scan clean (`0 finding(s)`, 48 inline suppressions, 13 accepted). The gate exits 0. Two earlier 8-shard runs of the same lane each failed one case on shard 8 - see the shard-load caveat below. The later `ca45d98` copy fix was gated by its own changed-file lane, not this run. |
| Full credential-free lane, in the tool commit's own hook run | 2001 passed, 169 deselected, 853.60 s |

No `postgres`, `full_stack`, `provider_live` or `jetstream` lane ran for these
numbers, and none was needed: the credential-free lane needs no database,
provider key, sandbox endpoint, broker or browser. The lanes that need those
prerequisites are run by the commands named in
[the testing guide](testing/phase4-acceptance.md) — for the API, `uv run pytest -q -m postgres`
with a disposable `TEST_POSTGRES_URL`, `-m full_stack` with the full-stack
launcher, `-m provider_live` with authorized credentials, and `-m jetstream`
with the qualified broker.

### Parallel shards for the full lane — measurement (2026-11-10)

Same tree, same machine, same minute, one run each. Design:
[the sharding spec](superpowers/specs/2026-11-10-launcher-test-sharding-design.md).

| Measurement | Result |
| --- | --- |
| Full credential-free lane, single process | 851.34 s, `2020 passed, 169 deselected` |
| Full credential-free lane, 4 shards | 249.1 s (3.4x the single process) |
| Full credential-free lane, 8 shards | 152.6 s and 152.4 s on two runs (5.6x); per-shard walls 118.7-149.6 s, 254-255 passed each |
| The sharding commit's own hook run (auto, 4 shards then) | `API Unit Tests` passed, `2037` tests, 252.4 s |
| `--explain` on a full-lane plan | prints `lane shards: 8`, the plugin command and one env line per shard; runs nothing |

Every sharded run's summed counts must equal the single-process run's. The
single process reported `2020 passed, 169 deselected` before the 17
launcher/mapper tests this branch adds; the last full lane, on the tree at
`f787a28`, reported `2051 passed`, and the two copy-fix pins (`ca45d98`) were
added after it. A shard that collected nothing exits 5 and is not counted as a
failure.

Shard-load caveat (2026-11-11). Two eight-shard runs of the full lane each
failed exactly one case:
`tests/execution/test_aws_sdk.py::test_executor_slot_is_held_until_the_first_sdk_call_finishes`
timed out inside its own one-second wait (`asyncio.wait_for(..., timeout=1)`,
`tests/execution/test_aws_sdk.py:496`) while eight pytest processes ran. It
passed twice in isolation (0.81 s and 0.85 s), and the run after the two fix
commits was clean. This is recorded as load sensitivity in that case's
one-second budget, not as a branch regression; the case itself is unchanged.

### Agentic task journeys on the dev stack — what the durable doors do (2026-11-11)

Operator QA against the running dev stack (the driver is a scratch script in
`/tmp`, not a committed tool): sign in, submit one outcome-level request in
`copilot` mode, watch the parked plan, confirm it through `POST
/api/runs/{run}/task-decisions`, and read the run back. This is a journey check,
not acceptance: no `postgres`, `full_stack`, `provider_live` or `jetstream` test
lane ran, and no user was asked to accept anything.

| Step | Result |
| --- | --- |
| Plan stage before the prompt fix | four recorded answers each wrote a sentence into `recommended_recovery_action` and left `step_id` null, so every assessment failed and the chat answered "no plan could be validated" for any request |
| Replay of those recorded answers through the product's own validators | `PLAN VALID` against the run's own pinned `execution_configuration` - the plan was always fine; only the assessment's field values were refused |
| After `fb90e74` (the prompt states the contract's rules) | three runs parked a real plan: `find_source/download_data/make_chart/verify_chart`, `download/inspect/chart/confirm`, `download_data/create_chart/confirm_chart`, each at `waiting_plan` with pending kind `plan_confirmation` |
| Confirming one parked plan | `POST /api/runs/{run}/task-decisions` → HTTP 200, execution started, and the plan's steps moved through `queued`/`running`/settled states in the run view |
| The `.txt` download plan after the attempt-recording fix | run `completed`: `download_data:failed`, `create_chart:failed`, `confirm_chart:succeeded` - the refused step is recorded and the switcher keeps routing, instead of the worker dying |
| Before that fix | the same step aborted the run: `TaskStateError: the committed operation has no result digest` at `runs/tasks/state.py`, then `failed`/`internal_error` |
| A second journey after `77ee949` - run `e8aa2b32-1507-4c3d-8114-b8606f4b0915` | parked a real plan (`download`/`chart`/`verify`) at `waiting_plan` with `plan_confirmation`; `POST /api/runs/{run}/task-decisions` → HTTP 200; steps settled `download:verified`, `chart:failed`, `verify:succeeded`; run `completed` with no error after five provider attempts. The failed chart step is a sandbox `python_execute` provider failure, recorded as a step outcome instead of aborting the run. The scratch driver still reports `INCONCLUSIVE` because the task record stays `running` - the open finding below. |
| The same run's `download` step | `download_file` succeeded and published `Heathrow.csv` (50,448 bytes, digest recorded) as `download:verified` - the same source CSV whose page the pre-fix run read at the ceiling. The bounded-rendering fix itself is pinned by fixture, not re-proven by a ceiling read in this journey. |

Two real breaks were found this way and both are fixed; one separate gap stays
open and is recorded honestly.

- **Fixed in `77ee949` - a read at the ceiling killed a task run.** The tool
  read 15,759 bytes and the operation committed `result_json` at exactly
  `max_model_result_bytes` (16,384), so the envelope `_result_message` added on
  top of a payload already allowed at the ceiling made the model-visible
  message too large: `ProviderError("output_limit_exceeded")` was raised inside
  `dispatch` (`task_graph.py`), which aborted the run instead of leaving a step
  outcome. The manifest pairs `max_read_bytes` and `max_model_result_bytes` at
  the same 16 KiB (`capabilities/catalog.py:522-524`). `77ee949` keeps the
  durable result exact and bounds only the model-visible copy: the largest
  strings of the tool's own payload are shortened to the longest excerpt that
  fits, each carrying "OpenShip truncation: k of N bytes kept" and the
  `next_offset` the contract already publishes; an under-budget result renders
  byte-identically, and an envelope with nothing left to bound still refuses
  `output_limit_exceeded`. Pin:
  `apps/api/tests/test_tool_turn_result_size.py` - its fixture reproduces the QA
  row (the canonical `result_json` is exactly 16,384 bytes, so the old code
  raised at `agent_graph.py:127`).
- **Fixed in `ca45d98` - a failed step blamed the search service.** The second
  journey's `python_execute` step failed with `provider_unavailable`, and its
  recorded message read "The search service is temporarily unavailable.": the
  shared execution maps (`execution/gateway.py`, `execution/publication.py`)
  carried search wording for a code every capability can produce. The shared
  copy is now "The service this step depends on is temporarily unavailable.",
  and the search transport keeps its own wording. Pin:
  `apps/api/tests/execution/test_failure_copy.py`.
- **Open - a confirmed plan that finishes publishes no closing turn.** Run
  `e917c027-c321-4443-806f-74b786e6feaa` ended `completed` with only two
  messages in the conversation - the request and the plan presentation - while
  its task record stayed `status: running`, `last_disposition: none`. The chat
  shows a plan and silence, so the durable task's own terminal state is never
  published. `task.status` reaches `completed` only through the verification
  path (`runs/tasks/state.py:995`), which a run with no verified output never
  enters. The plan's own Task 12 evidence already treats durable
  `task_status == "running"` with `verified_steps == ()` as the honest
  pre-verification state, so the missing closing turn is the reportable half of
  this finding, not the status itself.

### Structured-output wiring - what the declaration now means (2026-11-11)

A profile admitted for agentic tasks has always had to declare
`structured_output` (`runs/service.py:319-322`), but until `f787a28` no request
ever asked the provider for JSON: the declaration was an admission check with
no wire meaning, and the two envelope stages (`assess_task`, `plan_task`)
relied on prompt wording alone. Those stages now add the capability to their
request, and each adapter asks for JSON mode per its pinned API version:
`response_format={"type": "json_object"}` for `chat-completions` and
`text={"format": {"type": "json_object"}}` for `responses`. `validate_request`
refuses a profile that does not declare the capability before any dispatch, and
prose chat turns ask for nothing, so their wire request is unchanged.

Pins: `tests/providers/test_openai.py` and
`tests/providers/test_openai_responses.py` assert both wire forms and that a
prose turn sends neither; `tests/test_task_inference.py` asserts a stage's own
request carries the requirement; `tests/providers/test_contracts.py` pins the
refusal. The RED run showed no wire kwarg and no request requirement before the
change. JSON mode guarantees valid JSON, not the envelope's shape - the
contract validators remain the authority - and strict `json_schema` stays a
proposal because the request contract has no per-request schema carrier. No
live tuple is claimed from this: the live lanes stay `pending`.

### Planning V2 — blocker 5 integrated qualification, Checkpoints B & C closed (2026-11-19)

Blocker 5 is an **integration buffer**, not a task close: it qualified the seams
where the fourteen committed tasks meet, on the maintained v6 path
(`config.py:33 planning_v2_enabled` stays `False`; feature gate never widened).
Commits: `2e45d09`+`d3e6ea3` (5A), `f7410e4`+`c4daa2f` (5B), `8972c1d` (5C),
`0c36e71` (5D). Credential-free lane at final head: **2,740 passed / 2 skipped /
0 failed** across 8 shards (floor chain 2,721 → 2,725 → 2,738 → 2,740, every
new test accounted, zero failures).

**Checkpoint B (parent §313), per clause:** committed-stage replay across the
lag order (operation committed → checkpoint write injected → death before
publication → recover) publishes exactly **one** public response identity and
reuses the committed stage (`test_checkpoint_lag_between_operation_and_publication_publishes_once`);
an unsettled dispatch becomes **explicit uncertainty** — `0` new automatic
executions, the charged attempt settled exactly once with zero open
reservations and no live `ToolAttempt`/`ExecutionSlot` claim for the lane's
dispatch, fail-closed through the pre-existing `execution_interrupted`
vocabulary, never auto-repair (`test_unsettled_dispatch_becomes_uncertain`,
`test_v6_worker_reconciles_unsettled_dispatch_without_redispatch` — the
missing production consumer of `reconcile_pending_dispatch` wired beside the
`graph_version == 6` block; v5 publication byte-for-byte unchanged); v6
admission draws **bounded user-visible history only** — pinned, existing
exclusion at `task_graph.py:351-352`, system prompt / current turn / hidden
reasoning never injected (`test_v6_admission_draws_bounded_history_only`,
labelled a pin); existing v5 graph/worker tests green (lane). Cross-run
multi-run continuation journey stays **OPEN for parent Task 19** — recorded,
not asserted.

**Checkpoint C (parent §425), both legs:** credential-free leg qualified earlier
(E3/E4); the integrated-PG leg now runs on real PostgreSQL (container
`openship-sdd-pg`, host port 55432; `TEST_POSTGRES_URL` built ONLY into the
process environment — password read at runtime, never in any tracked file or
report; a `git grep` of the tracked tree for the container's fixture password
returns **0 hits at every head** — the record names the policy, never the
pattern itself). Seeds repaired from the
REAL `043` migration surface first (BASE reproduction: 2 failed / 17 passed →
19 passed / 0 failed after repair; the impossible 20 ms clock pin replaced by
equality pins under real fence/clock semantics with evidence comments). Then
`test_failed_report_survives_publication_replay_and_reload`,
`test_failed_outputs_are_not_accepted_deliverables` and
`test_failed_tool_message_contains_actionable_diagnostic` (3 passed / 0 failed
on PG) drive the maintained client/gateway/publication over real PG with
synthetic HTTP transport only: retained failure report artifact on PG rows with
matching digests, identical reload byte-for-byte via `expire_all()` +
projection, failed outputs refused as deliverables, actionable diagnostic in
the tool message. Sanitizer + unchanged sandbox output-safety pins green
(43 credential-free).

**Ceiling binding observed at untouched defaults:** for a real v6 cycle, the
LOOP ceiling (`LoopLimits.max_tool_calls = 2`, `capabilities/contracts.py:247-248`,
UNTOUCHED) binds BEFORE the config cycle cap (`planning_v2_total_attempts_per_cycle`
default 3): the third step-node selection raises `ProviderError`
`tool_limit_exceeded` naming the tool allowance, and the message never
invents the cycle dimension (`test_binding_ceiling_reported_for_default_cycle`).

**Reviewed semantic judging (user-approved 2026-11-19, deterministic):** the
`semantic` arm of the strict criterion union is now judged by closed-set
predicates (`equal_normalized`, `contains`, `set_inclusion`, `field_match`,
`numeric_agree`) over CITED published evidence rows only — digest-verified,
byte-bounded, normalized — with abstain → `needs_input` for everything else;
the missing/unsupported-method-cannot-pass invariant holds on every probed
shape; the other six arms and `CriterionOutcomeV2` stayed byte-identical
(`predicate=None` preserves the old abstain meaning). Model-as-judge remains
out of this lane's scope; the blocker-3 `needs_input` floor stays standing.

**Service lanes NOT run (gates stay open, by authorization design):** JetStream
journey lane, full-stack (browser) lane and live provider acceptance — each
requires explicit operator authorization/prerequisites (`OPENSHIP_FULL_STACK_*`
selectors, disposable PostgreSQL/NATS, consented live calls); none was
silently synthesized. Parent Task 19/20 legs stay OPEN deliberately
(`Dependencies: 1–18`; Tasks 15–18 absent).

**Carried open gates (recorded, not closed):** graph-level two-matching-fingerprint
authorized reuse (maintained refusal at `sandboxes/source_versions.py:362` intact,
v1-only parse at `:283` unwidened — second identical source refuses with
"identical source requires explicit authorized reuse", pair never forms);
cycle-grant authority (Tasks 15–18 — `cycle_grant_unavailable` refusal pinned,
not stubbed); public-snapshot reload projections (Task 17A — deliberately not
asserted); park-path reconciliation observation attribute (Task 15 owns
parked-turn disposition); reviewed-judge refinements owed at merge time (empty
row-sets agreeing under `field_match`/`equal_normalized`, blank-listed
`expected_values` items, single-artifact self-compare arity, `contains`
resolves JSON-path only, two abstain branches cite empty `evidence_refs`).

### Planning V2 — Task 15 task-owned continuation decisions, cycle-grant authority closed (2026-11-20)

Task 15 (blocker 6) landed the task-owned v6 continuation/repair decision surface
on the maintained path. Commits: 15A `eea1ffd`, 15B `18af7b5`, 15C `b948720` +
hard-cap fix `e9347ab`, 15D `5730502` + test-hygiene fix `d9c9655`; whole-subplan
merge-grade **READY WITH MINORS** (0 Critical/Important outstanding). Credential-free
lane at final head **2,760 passed / 2 skipped / 0 failed** across 8 shards (floor
chain 2,740 → 2,743 → 2,745 → 2,756 → 2,760; every new credential-free test accounted:
3+2+11+4; 3 postgres-marked legs deselected credential-free, 3/0 on real PG). Alembic:
**DECISION D1 (user-approved 2026-11-20)** — new revision `046_task_continuation_decisions`
landed, head now `planning046` (46 revisions).

**Durable records (15A):** `schema_version` discriminator (server_default 1) on the two
decision tables + `TaskGrantRecord` grant ledger (`increments_json` is the ONLY numeric
carrier — column-shape pin proves no hidden allowance fields) + successor association
(`resuming_run_id`, FK `SET NULL`). Uniqueness: grant triple `(task_id, decision_id, kind)`
(R1: the combined command mints exactly continue+repair) + guarded repair-cycle index
`(task_id, cycle_ordinal)` where `kind='repair_cycle' AND cycle_ordinal IS NOT NULL`,
both dialects. Legacy CHECKs preserved as verbatim leading disjuncts with v6 clauses gated
`schema_version = 2` under unchanged names (034 precedent, ruling R2); a v6 `kind` at
`schema_version=1` still refuses with `IntegrityError`. PG qualification (045-module pattern,
`TEST_POSTGRES_URL` process-env only): fresh chain `planning045`→head, populated inbox038
seed preserving v5 rows byte-level (`schema_version == 1`, digests, `resuming_run_id` NULL),
downgrade REFUSAL preflight (three COUNTs before any drop) leaving stamp/rows intact — 3/0.

**Grant arithmetic (15C):** `test_continue_limits_grow_linearly` observes effective
allowances exactly `model_turns [128,256,384]` and `generation_attempts [256,512,768]`
— each grant mints ONE base unit of the task's PINNED `TaskBaseAllowance` (128/256) via
`increments_json`; `count`/`usage`/`consumed`/`reserved` pinned unmoved across grants.
Guidance/stop mint zero grants and no run (`provide_guidance` text persisted). Hard caps
DISABLE grants, never reset: the rule (ruling R3, design-spec P6) refuses when
`base + Σ granted + increment` would cross a pinned cap — refusal names the dimension and
happens before any mutation; fixture binds at the FIRST grant (cap 192 < base+increment 256)
and at the SECOND (cap 256 admits one, refuses the next), counters unmoved both times
(`e9347ab` replaced an earlier Σ-increments-only reading that allowed one overshoot).
`allowance_revision` bumps per grant; stale revision/evidence, moved plan, epoch/origin
binding mismatch all refuse without granting.

**Cycle-grant authority (the seam blocker 5 pinned, CLOSED for the task ledger, P3):**
`validate_attempt_cycle` (signature unchanged) admits `cycle_ordinal ≥ 2` ONLY when
`grant_id` names an exact UNCONSUMED `repair_cycle` grant for the COMMAND's task; the
first attempt of that cycle consumes it once (`unlocks only its own cycle once` pinned).
Refusal order preserved: initial-cycle fabrication → `cycle_grant_invalid` FIRST;
unmatched cycle ≥ 2 still `cycle_grant_unavailable`. Blocker-5 leg `validate_attempt_cycle(1,2,3,None)`
with the "grant authority is not implemented" prose stays green at BOTH sites (journeys J11
+ new module). One BASE pin demanding a grant-BEARING cycle-2 attempt refuse was relocated
(logically incompatible with P3; re-pinned at the durable ledger door with `cycle_grant_unavailable`
code asserted) — recorded honestly, not weakened. `runs/tasks/state.py`'s own dispatch door
stays UN-widened (forged-grant lifecycle pin green): grants land durably; the dispatch
surface reaching a granted cycle is Task 16's honest boundary.

**Request allocation (15B, P7 lazy expiry):** `prepare_continuation_request` idempotent —
while one v6 request is open for a task, ANY second allocation (any kind) returns the SAME
request, exactly one open row; consumes no generation (grant rows 0, `revision == 1` pinned);
digest = canonical sha256 over session/epoch/task/origin, revisions, evidence, usage/reservations,
limiting dimensions, exact proposed grants (repair-bearing `cycle_ordinal = max+1`), HARD CAPS
and expiry; `expires_at = now + 24h`. Apply REUSES the same digest door (no drift).

**Uncertainty (P4) + successor (P5) + route (15D):** unsettled 5A dispatch state
(`reconcile_pending_dispatch` vocabulary, committed set from `TaskStepAttempt.operation_id`)
→ `decision_uncertainty` refusal BEFORE any grant/mutation (request still open, ledger
unchanged). Grant-bearing consumption creates ONE queued v6 successor `Run` + `RunJob` +
`enqueue_run` command intent in the SAME transaction via maintained doors, records
`resuming_run_id`; replay creates NO second successor (pinned); archive/cancel/terminal +
stale evidence + changed plan dispatch nothing (table-driven leg). Route `POST /api/tasks/{task_id}/decisions`
(schema 2): explicit boundary UUID parsing, URL/body + principal must match persisted bindings;
mapping malformed→422, foreign scope→404, expired→410, conflict/stale/uncertainty/hard-cap/lifecycle→409;
200 leg pins `schema_version=2` + exactly one command outbox row; legacy `POST /api/runs/{run_id}/task-decisions`
response byte-identical (`schema_version: 1`).

**Carried open (recorded, NOT closure):** successor HANDOFF at the dispatch door — Task 16
(`admit_task_successor`) must consume the recorded successor; same-task successor reuse in
the unsettled window (active-run invariant forces one queued run; "one successor per
decision" not literal there) + no dedicated second-decision-resume pin (Task 16 pointers);
durable hard-cap carrier absent (caps via fixture route; 16/18); no durable `expired` state
write for v6 requests — expiry is a lazy projection, an expired request projects `open`
(17A/16 pointer); client owns `request_id` on fresh allocations (replay identity still
ledger-owned); replay-envelope decode `strict=False` over server-owned committed JSON only;
park-path disposition observation carried from blocker 5 (archive/cancel refusals landed,
parked-turn disposition not asserted); public-snapshot projections (Task 17A); cross-run
journeys (Task 19); service lanes (authorization). M1 hygiene note: 15D's route-test expired
seed retired post-assertion (`d9c9655`) so co-located v5 expiry sweeps stay green on the
shared per-session DB (canonical shard lane was green throughout).

## Task 16 successor handoff — cycle-grant authority closed (2026-11-20)

Landed via the Task-16 sub-plan (units 16A `975dba3`+fix `2927ed7`, 16B `0a35668`+fix
`c750614`, 16C `b91d5e3`+fix `e25272f`, 16D `70bb618` parent-mandated subject, consented
hygiene `4b603a6`; whole-subplan merge grade READY WITH MINORS, 0 Critical/Important).

- **Grant-aware dispatch door (D2b Option A, user-approved):** cycle ≥ 2 admitted ONLY on the
  task's own unconsumed `repair_cycle` grant + unchanged `validate_attempt_cycle`; consumption
  witness-first so both recorder legs (`record_task_call`/`record_attempt_result`) and idempotent
  replay admit with the grant spent EXACTLY once; spend-once refusals pinned (second task, spent
  grant, foreign UNSPENT grant). Fabrication-first `cycle_grant_invalid` byte-identical. Truthful
  door prose `no unconsumed repair-cycle grant names that cycle for this task` — the journeys J11
  prose-move is the ONE relocated assertion in the whole 8-commit range (verified: exactly one
  removed `assert` line), refusal CODE `cycle_grant_unavailable` kept.
- **Admission exactly once (16A):** `admit_task_successor` revalidates queued-same-task-same-session
  successor + outbox intent; NON-mutating except the idempotent FLAT `ExecutionConfigV6` pin via the
  maintained `decode_execution_config` (claim-path decodability reproduced); NULL-honest choice;
  `policy_change_before_claim` on moved/unreadable pin; both crash orders converge to ONE successor.
- **Reconciler (16C):** live-owner equality BEFORE any write (pre-fix Important reproduced then fixed
  — refused authority flushes NOTHING); cursor swap advances the accepted-head trio to
  `task-resume:<decision_id>` naming the successor cursor; origin pinned (status/counters/updated_at);
  receipt persisted BEFORE head; replay returns EQUAL cursor. **P6 durable `expired` write CLOSED M7:**
  authority-bearing `state='expired'` on past-expiry OPEN rows (legacy CHECK, no widening), `_request_view`
  truthful, apply-side lazy 410 `request_expired` unchanged AND write-free (pinned before/after).
- **Disposition + eligibility (16D):** RESOLVED stop/expiry settles to END via deterministic
  `task-wait-to-end:{task}` receipt under persisted live authority — settle gated to NON-TERMINAL parked
  runs exactly once, zero inference/tool work, capacity already released, `active_ms`/`consumed`/fence/
  counters unmoved; STILL-OPEN refuses (`policy_change_before_claim`, writes nothing) and the MAINTAINED
  entry refuses new-input invoke (`execution_interrupted` verbatim safe message, zero provider requests);
  `repeat_step` requires quiescence, skip never verified-success; P7 structural episode pin (successor
  dispatches remaining SAME-task work, `consumed` byte-uncharged, no second block). `durable_task_wait`
  vocabulary un-widened; delivery hook hunk-scoped (RESOLVED ACKs `task_wait`, OPEN stays `task_wait_incomplete`).
- **PG qualification:** credential-free 3 skipped; on `openship-sdd-pg` :55432 **3/0** (fresh chain to
  `planning046`, populated grant-bearing decision + successor + crash re-admission + cursor swap on PG rows;
  password runtime-substitution only, credential grep 0 at every head).
- **Lane chain:** 2,760 → 2,763 (16A+3) → 2,766 (fix+3) → 2,770 (16B+4) → 2,773 (fix+3) → 2,779 (16C+6)
  → **2,784/2/0 at `70bb618`** (16D+5), all new tests accounted. Contention-flake note: at `c750614` the
  canonical 8-shard lane deterministically tripped the pre-existing gateway capacity-wait test's 1s wall-clock
  (rebalance exposure; single-process/4-shard green); attributed by experiment and retired by the USER-CONSENTED
  hygiene `4b603a6` (deadline 1s→3s, property retry-after-release→success unchanged; 8/8 heavy copies green),
  canonical lane green at `4b603a6` and at `70bb618`.
- **Carried OPEN after Task 16 (recorded, NOT closure):** durable hard-cap carrier → Task 18; public schema-2
  projections → 17A (incl. truthful `expired` projection surfaced here); chat presentation → 17B; bootstrap/retain/restore
  → 18; cross-run multi-run continuation journeys → Task 19 (own lane); service lanes → authorization; plus merge-grade
  pointers MIN-1 (delivery-hook `one_or_none` vs multiplicity → 17A), MIN-2 (owner-guard symmetry → 17A), MIN-3 (origin-config
  decode mapping → 18), MIN-4 (P7 behavioral strengthen — later pass), MIN-5 (cosmetic comment/wording — documentation-only).

## Task 17A public projections — one shared versioned surface (2026-11-20)

Landed via the Task-17A sub-plan (units 17A1 `63e432e`, 17A2 `c0d40c4`, plan amend `9ec1655`, 17A3 `188b21f`, 17A4 `25e673a` parent-mandated subject; unit reviews all Approved-with-observations, 0 fix rounds; whole-subplan merge grade READY WITH MINORS, 0 Critical/Important).

- **ONE shared projection layer (D3):** `project_task_summary_v2` (extends Task 2's `TaskSummaryV2` contract — its DB projection deferred to 17A by Task 2 itself), `SessionSummaryV1`+`project_session_summary` in new `runs/sessions/projections.py`, `PythonReportSummaryV1`+`project_python_report` in `execution/projections.py`. Events emission AND snapshot/stream/run/operations reads AND the v6 decision-result replay ALL call these — grep-shape: no second assembler (apply-side `_task_summary` stays private; route rebuilds with shared projection post-commit; RED proved the old wire carried `allowance_lines: []`).
- **Schema-2 event envelopes on persisted storage (D1/D2):** four envelope contracts (`session.updated`, `task.continuation_requested`, `task.continued`, `task.repair_exhausted`) riding `Event(type, payload-JSON)` — ZERO new Alembic through 17A (head `planning046`); schema-1 event bytes + legacy snapshot `tasks` list byte-green (v5 46/0, journeys 13/0); unknown `schema_version` refuses leak-free at the decode path (narrow integer predicate — no producer writes non-int schema words, verified).
- **Three production emitters landed at maintained doors (amend `9ec1655` closing Hy4's 17A2 Finding 5):** `task.continuation_requested` at 16A admission first-landing SUCCESS (ledger-idempotent; crash replay lands exactly one row), `task.continued`+`session.updated` at 16C REAL swap tail after receipt+head-advance — replay-equal return and EVERY refusal path emit ZERO rows (crash-order + stale/forged pins). `task.repair_exhausted`: contract mapped, NO maintained emitter site in 17A-owned files → recorded EXPLICITLY OPEN → Task 18/authorization (never invented).
- **Read surface:** conversation snapshots gain nullable `session` + task summaries keyed by TASK ID (v6-lane keying an honest fix: BASE raised `TaskPlanSummary` too_short; no previously-valid read discarded, v5 byte-identical); v6 member-run reads carry task identity origin≡successor through the REAL `public_task_projection` (β closed); operations gain `python_report`; failed report never `verified`, run-success never implies task-verified (`TASK_DISPOSITION` only, run status never consulted).
- **Owed pointers LANDED:** MIN-1 delivery-hook read → task-scoped `.all()` + multiplicity guard → coded `policy_change_before_claim` (no 7th code; ambiguity writes NOTHING; `MultipleResultsFound` RED observed); MIN-2 `reconcile_wait_to_end` null-owner → `scope_mismatch` before ANY write (hole PRE-EXISTED at `188b21f` — closed, not regressed).
- **Private state absent everywhere:** seeded markers (accepted head/checkpoint/digest, owner run/fence, frontier, receipt rows, request/config payloads) asserted absent from every public shape incl. refusal bodies (`POISON_MARK` pins); event rows are frozen-contract JSON only.
- **Lane:** credential-free chain 2,784 → 2,789 (17A1+5) → 2,793 (17A2+4) → 2,795 (17A3+2) → **2,799/2/0 at `25e673a`** (17A4+4; coordinator-measured at every unit head, 8 shards exit 0, skips constant). Credential grep 0 at every head; PG surface untouched (zero new PG modules — 17A adds no durable storage).
- **Carried OPEN after Task 17A (recorded, NOT closure):** `task.repair_exhausted` emitter → 18/authorization; chat presentation → 17B; bootstrap/retain/restore + M4 hard-cap carrier (flips the `hard_cap=effective_limit` stand-in + equality pin together) + MIN-3/MIN-4 + 17A seams (α discriminator `events/service.py:587`, O5 pending-decision multiplicity `v6_projections.py:185-188`, admit-emitter `landed>0` branch hardening, corrupt-row 500 route mapping, `exit`-word) → 18; cross-run journeys → 19; service lanes → authorization. Next: **Task 17B**.

## Task 17B chat presentation — browser mirror of the 17A surfaces (2026-11-20)

Landed via the Task-17B sub-plan (units 17B1 `27ea168`, 17B2 `0ad93bc`, 17B3 `4cc3d1a` parent-mandated subject, 17B4 `6adb3d8` TEST-ONLY strengthening; unit reviews all Approved-with-observations, 0 fix rounds; whole-subplan merge grade READY WITH MINORS, 0 Critical/Important). Web-only: ZERO `apps/api` files touched subplan-wide; api lane RE-MEASURED UNCHANGED **2,799/2/0** at close head (8 shards exit 0, credential grep 0 at every head).

- **Wire mirror + one door (17B1):** 8/8 TS contracts field-for-field vs authority (`TaskSummaryV2`/`AllowanceLine`/`SessionSummaryV1`/`PythonReportSummaryV1`/`TaskDecisionCommandV2` incl. the EXACT ordered 12-action literal with `stop_task`/`provide_guidance`/`TaskDecisionResultV2`/`ArtifactRef`/`SessionBlockerSummary`)
  — `taskDecisionV2Api` posts the maintained door (`baseURL '/api'` + `/tasks/{id}/decisions` ≡ `routes.py:139` prefix+path, verified); `submitTaskDecisionV2` thin wrapper sends caller ids as-is (retry identity = caller's, never mints). Additive-only 154/0 — legacy types + legacy `taskDecisionApi` byte-untouched.
- **Store fold + grouped history (17B2):** sole discriminant `schema_version===2` (no run-guesswork); only the THREE maintained emitter names fold (`task.continuation_requested`/`task.continued`/`session.updated`); `task.repair_exhausted` claim-nothing tolerance (grep-proven NO emitter); snapshot keyed by TASK id authoritative over fold (legacy watermark pattern mirrored); retry leg pins SAME ids twice (vi.fn args, Set size 1) + FIFO; zero-event reload equality REAL (field-for-field, watermark carved out honestly); idle word + null-session claim nothing; stores carry hostile bytes unsanitized (inertness = render contract). `Snapshot` gained the two 17A3 wire fields additively (authorized extension, recorded).
- **Presentation (17B3, parent subject) — ALL SIX parent RED names verbatim:** `"attempt 2 of 3"` exact-string pin (REAL assertion; fixture-vacuous per 17B-1 — see carried); failed source/report downloads refused while `verified:false` (links TEXT, zero download affordances, `emitted('download')` undefined); BOTH displayed grant labels (`Continuation grant · attempts` ⟸ result `grant_id`; `Repair grant · repair_cycles` ⟸ allowance headroom — naming per 17B-2); hard-cap triple-disable (`consumed+reserved >= hard_cap` mirroring `v6_projections.py:178` payload value, reasons quote ONLY record fields, uncapped sibling emits exactly 3); retained `Partial` after successor fold (never `Verified`); hostile `<img onerror=alert(1) on src=x>` literal survives byte-for-byte with ZERO `<img`/`onerror` elements (`SessionStatus` + `PythonOperation` dual). Six components grep-ZERO `v-html` (pre-existing untouched `MarkdownContent.vue` unchanged); idle ≠ completed; unknown status words render raw neutrally, no guessed label; timeline words derive ONLY from `pending_decision_id`/`disposition`/`cycle_count`.
- **Carried-Minor closure (17B4, TEST-ONLY):** hostile bytes THROUGH the fold (`source_links` element-level identity — vitest expect-transform artifact documented, container claim honestly dropped); FIFO re-detectable with DISTINCT ids `[c,i,c]` + per-retry id repeats (Set sizes 2); dormant-name chat-path leg (no throw, card Map identity/size preserved, linkage ONLY the envelope's two named run keys). All three landed GREEN directly on closed correct code; no real fold defect exposed.
- **Gates:** web lane BASE 43/443 → 44/452 (17B2) → 45/463 (17B3) → **45/466 at `6adb3d8`** — every leg RED-proven first (17B2: byte-restored baseline stores, 9 fails = exactly the new legs; 17B3: 6 leg fails + missing-component file miss vs 452 green) then GREEN at unit heads; close head independently re-measured by coordinator: typecheck exit 0, `pnpm test:run` 45/466 exit 0, `pnpm build` exit 0 (1.46s). api lane untouched +0, re-measured 2,799/2/0. rayloc: hooks Passed at every commit; 5 accepts subplan-wide (2+3), all reviewed prose false positives, never weakened.
- **Carried after Task 17B (owner rows in master ledger 17B-1…17B-4):** public-carrier seam (`'attempts'`/`'repair_cycles'` fixture dimensions + repair-grant naming) → Task 18 M4/17A-7 alignment with spec-owner fixture re-pin; v6 runtime WIRING (folded `cardsV2`/`sessionCards`/`laneTaskIds` into `ChatStream`/`ChatView` call sites, `SessionStatus.vue` mount) → integration follow-up (Task 19 lane or dedicated activation); accept-count ledger correction landed. Next: **Task 18**.

## Task 18 bootstrap / retention / restore — safe rollout, protected durable data, audited restore (2026-11-21)

Landed via the Task-18 sub-plan (BASE code head `0b86db3`, test-only lane-clock hygiene over docs head `b75c9e5` = the user-approved 18-D2 amendment; units 18A `1f4e93d`, 18B `f5201e3` + fix `14854e3`, 18C `596296c`, 18D `4f9ce2c` + fix `41b6fab`, 18E `8c905df`, 18F `4a4e3d1` with the parent-mandated subject exactly; 18B and 18D each took ONE fix round from 0/1 findings, everything else 0 Critical / 0 Important; whole-subplan merge grade READY WITH MINORS, 0 Critical / 0 Important / 18 Minors carried with owners). Credential-free lane 2,799 → **2,844 / 2 / 0** (8 shards exit 0, measured by the coordinator at every unit head); Alembic head `planning046` (46 revisions, ZERO new — 18-D1 honored); ZERO `apps/web/**` files subplan-wide; credential grep ZERO at every head; nothing pushed or merged.

- **Rollout/replay is additive, proven both ways (P6):** `inbox038 → planning046` re-runs GREEN fresh (one `upgrade head`) AND populated — the populated leg upgrades ONE revision at a time and seeds after each, so later revisions run against state that ALREADY contains v6 rows; surviving rows are named (legacy `TaskRecord` `graph_version=5 completed`, legacy `TaskDecisionRecord` `schema_version=1`, plus session/entry/receipt/task/allowance/binding/grant count pins). Whole-segment replay is genuinely UNSUPPORTED by the chain (039/040/041/043 create tables/columns with no `if_not_exists`) — independently re-read, so the per-revision decomposition is honest, not a shortcut. All 46 revision files + `env.py`/`script.py.mako`/`README` + `alembic.ini` sha256 byte-identical vs BASE, with tracked-set == on-disk-set (would catch a 47th revision). **Downgrade with v6 rows REFUSES through 046's OWN `RuntimeError` BEFORE any `op.drop_*`** — `rc != 0`, stamp stays `planning046`, every v6 row count identical before/after (a refusal, not destruction).
- **Gate-off rollback is carried by MAINTAINED doors (18D fix):** the unwired `admit_v6_session_input` wrapper was deleted as dead surface (its only callers were its own tests); the refusal evidence now pins real doors — `resolve_graph("chat", 6, None)` → `UnsupportedGraphVersion("planning v2 is disabled")` at the worker's own `graph_factory` call (`dispatch.py:65-67` fires BEFORE the `ExecutionConfigV6` check, so the code assert distinguishes gate states), and a real `promote_next_message` landing promotion's legacy `submit_turn` branch (`graph_version == 1`; independently reproduced gate-ON → `6`). Row counts captured before and asserted after on both SQLite and PG twins (the original self-comparison tautology removed). Source gate `config.py:33 planning_v2_enabled = False` never flipped.
- **Bootstrap once at a provable idle boundary, never reinterpretated (P1):** `bootstrap_session` disqualifies first (active run / waiting / uncertain / open decision / unpublished outbox) with a CODED return and ZERO partial rows; ordered import records provenance + frontier; a second call lands ZERO new rows (early-return on the existing session is the real idempotence mechanism); opaque incompatible continuation stays private and UNFORWARDED with legacy bytes byte-untouched. Incomplete legacy tool calls become HISTORY — never open calls, never fabricated results (both parent RED names VERBATIM).
- **Retention protection is POLICY over existing storage (P2/P3):** protected classes (required tasks + plans/attempts/cycles, origin runs, transcripts/refs, sources/diagnostics lineage, `session_checkpoint_receipts`, pending writes) are FILTERED OUT of every deletion path — metric and deletion predicates kept byte-identical — while legacy terminal-run cleanup still prunes (positive-control legs). Archive SUSPENDS (identity + status word only; head trio + receipts + artifacts byte-identical); explicit DELETE removes through policy. The FK-coherence fix landed the delete order that is correct on FK-ON SQLite AND PG: release the ONLY `RESTRICT` referrer (`TaskInputBinding.session_id`) AUTHORITIES first, then the CASCADE trio, then session rows; deleting whole authority rows (not nulling `session_id`) is forced by `ck_task_input_bindings_authority_shape` all-four-or-none. Checkpoint guard `~_v6_task_origin_exists(Run.id)` added at BOTH sites so a task-owned v6 origin's thread is never swept.
- **PG closes the credential-free gap (18B-R1):** with a real `PostgresSaver`, a task-owned v6 origin run's CHECKPOINT THREAD survives `run_retention` (`pruned_checkpoints == 1`, origin thread 1/1/0, v5 decoy pruned 0/0/0) — the enforcement the credential-free lane could only prove by predicate identity.
- **Restore validates → reports → BLOCKS (P5/P10):** `validate_restored_session` is read-only and writes NOTHING; `SessionConsistencyReport` is a frozen `extra="forbid"` contract of 16 public fields (public `ArtifactRef` reused, not a private shape; the sha256 lands on the audit `SessionStageRecord.digest`, never in the report), naming EXACT missing public refs plus head/receipt and frontier mismatch classes. Blocking is enforced, not advisory: the missing-bytes leg asserts the coded refusal AND then actually calls the maintained `admit_session_input` under `pytest.raises`, and verifies the empty thread stayed untouched — no execution on an empty thread. Rebuild is EXPLICIT and audited (`authorized_by`/`reason`/findings), unauthorized callers write ZERO rows, and nothing in the module ever rebuilds on its own. Two-step caveat is stated in the operations doc (validate is advisory until `ensure_execution_allowed` / `block_inconsistent_session` run; executor wiring → Task 19).
- **Restore-audit refusal is truthful (18C-N1 closed):** `RESTORE_BLOCKED_REASON` ("session restore audit suspended execution") refuses AHEAD of the maintained scope door, whose message stays verbatim for every other disposition word (pinned both ways) — so a caller no longer sees "foreign or archived" for a restore-audit block.
- **M4 hard-cap carrier is durable and payload-versioned (P8):** `HARD_CAP_CARRIER_KEY = "_hard_cap_v1"` written by the maintained FIRST-USE door inside `task_allowances.base_json` (ZERO storage change); `_base_from_json()` validates AND strips it so the six-dimension `allowance_snapshot` is never poisoned; the projection reads the CARRIED value (anti-recompute proof: carried 96 stays 96 while a +128 grant raises `effective_limit` to 1_000), unpinned dimensions keep the documented fallback, pre-carrier legacy rows keep byte-compatible reads, corrupt carriers fail closed in the ledger's `ValueError` family WITHOUT writing the poison. The equality pin flipped **IN THE SAME COMMIT** — verified atomic (both files' newest touch is `4a4e3d1`, whose parent carries the old equality pair), and no third test still pins `hard_cap == effective_limit` (66-passed scan).
- **`task.repair_exhausted` emits exactly-once (P9):** at the REAL cycle-terminal determination (the plan's hinted site was a refusal-only path — relocated honestly), one row per determination with crash-replay landing ONE, ZERO on still-admissible repair and on EVERY allowance-refusal path including the two that share the `allowance_exhausted` stop word; the envelope is 17A's existing schema-2 contract decoded by 17A's maintained decode (no new shape), and it carries ONLY the shared public projection — a lane whose durable rows cannot project a v6 summary mints NO payload rather than inventing one (this guard is also what kept four pre-existing repair-loop/journey legs green: they passed at BASE and went red only in the first 18F sweep when the new emitter called the projection on v5-shaped plans; the two victim test files are diff-EMPTY).
- **Pointer batch landed hunk-scoped (P7 + 17A seams):** MIN-3 origin-config decode → coded `policy_change_before_claim` with ZERO writes (RED was a raw `ValueError` escaping the contract decode); O5 `.all()` + multiplicity guard recorded as DEFENSIVE — the guard is provably UNREACHABLE because the 046 conditional-unique predicate is identical to the projection filter; 17A-4 source untouched with a coverage leg; 17A-5 corrupt schema-version row mapped to a leak-free coded 409 at BOTH HTTP faces with specific clauses that catch neither `HTTPException` nor SQLAlchemy errors (no 5xx→4xx laundering); MIN-4 P7 pinned BEHAVIORALLY (successor really dispatches remaining SAME-task work, `consumed` byte-uncharged, no second grant/lineage/task block); 17A-2 α seam pinned + divergence documented, no third discriminator.
- **Still open, recorded not invented:** the `exit` word has NO maintained emission door (schema-2 set has no operation-event type; emitter never invented) → authorization/Task 19; the α corrupt-lane disagreement is a LOSSY shape (run=6/task=5 → task in NEITHER view) → Task 19 tie-break owner; the 17B-1/17B-2 web fixture re-pin + v6 presentation mount stay OPEN (ZERO web files here); 18F's optional hardening (narrow the emitter's except on `schema_version`/`graph_version`; a `(conversation, run, type)` unique index behind exactly-once; two ZERO-legs currently doc-only). Next: **Task 19**.

## Task 19 integrated qualification — credential-free lanes, bounded service evidence (2026-11-23)

Landed via the Task-19 sub-plan (code baseline `4a4e3d1`, execution baseline `77ae128`, `status: approved-with-test-database-amendment`; units 19A `…`, 19B `…`, 19C, 19D `aed9b09` + five fix commits, 19E, 19F, 19G `bd66164→…→b5db5ac` + docs close `a820c05`, 19H `e8180f5` + fixes `10742e1`/`a82d3c5`/`d7d99b8`/`66ea0a3`; measured code head `66ea0a3`, documentation close `6c5c48a`). Unit fix budgets: 19A 3/3, 19B 5/5, 19D 5/5, 19F 5/5, 19G 5/5 (closed at narrower scope, never a silent green), 19H 4/5 (last round deliberately unused). Whole-subplan merge grade **READY WITH MINORS** for the committed credential-free scope (0 Critical / 0 Important / 2 Minors — both landed at this close) and **NOT READY** for full Task 19 qualification. Credential-free lane **2,890 / 29 / 0** (8 shards, ZERO failures at every unit head; floor history 2,844 → 2,881 → 2,884 → 2,885 → 2,887 → 2,891 → 2,890 with the `2,891` and `2,898` scratch-module sweeps recorded as separate history, never committed-tree evidence); web **46 files / 506 tests / 0 failed** + `pnpm typecheck` + `pnpm build` green; Alembic head `planning047` (47 revisions — only 19B's single authorized revision; older revision bytes byte-identical); PG-REGRESSION exact seven-module run `1 failed / 52 passed` with the preserved `plan_invalid` never patched/xfailed/deselected; API-LINT clean from `apps/api` while the repository root keeps SEVEN pre-existing findings (never called clean); production `planning_v2_enabled = False` untouched; model server `127.0.0.1:1212` never touched — static pre-generated responses only, no live-model lane (spec amendment `a29802f` → `71a0052`); nothing pushed or merged.

- **Credential-free foundation (19A/19C/19E) closed:** owned `planning_v2_test_<32hex>` PG scoping with per-scope (and per-child where built) `current_database()`/`current_schemas` attestation on the child's OWN connection, `_sanitize`d renders, and NEVER a database CREATE/DROP (the manual-QA `openship` db never touched or migrated); one shared V2 operation projection + atomic operation-outcome event (19C); the connected journey — discuss → clarify FIFO → confirm exact plan → `KeyError` → correction → independently verified result → restart → exact-prior-artifact follow-up — pinned at its declared API/fixture boundaries with static transport (19E), plus allowance/accounting, verification-vs-claim, typed-decision and no-inference-escalation legs. What this NEVER claims: the actual sandbox or browser journey (19H legs unrun).
- **Broker isolation (19G) closed at its construction bound:** lane-owned broker provisioning only through the provisioner (opaque single-use handle, pre-connect refusals), five real-broker recovery cases through maintained doors with a fixture lane worker (direct `claim_run` door, manual ACK), identity by CREDENTIAL EXCLUSIVITY (nonce-attisted lane-owned conf + per-context unique publish principal whose creds only that context holds), pinned owned-only cleanup (cascade refusal, exactly-once, caller-owned teardown) and credential-free renders of the PINNED surfaces only. Still OPEN: the general recorded-only cleanup rule, claim release after a failed connect, maintained `Worker.process_job` scheduling, failure-handoff relay, successor delivery/ACK and lease-EXPIRY recovery, and credential-render surfaces beyond the pinned inventory.
- **Real-PG discipline (19F):** guarded-write fences, commit-boundary rollback/recovery at the stated barriers, enforced restore + maintained admission refusal/proceed, leak-free renders of the inventoried credential surfaces, and per-child PG attestation. OPEN: item 6 lifecycle cases, credential-hygiene follow-up legs, and the recorded **governance exception** — the credential-free `api-tests` hook exits 5 because `scripts/run_selected_tests.py` verifies nothing for that selector (a pre-existing repository gate defect, recorded never patched), so fix commits used `--no-verify` ONLY with the controller's equivalent gates recorded.
- **Mounted planning UI (19C/19D) + 19H ordering qualification:** the v6 card mounts the authenticated snapshot read (no fixture-injected command fields), `decisionPendingRefresh` is a DISPLAY-ONLY retryable state behind ONE maintained snapshot door, and 19H closed 19D's three ordering residuals honestly: (A) retained outcome-lane settling debt observable (store + REAL `ChatView`/`TaskDecision` tree, per-task attributed through the maintained `laneTaskIds` run→task linkage, surviving a snapshot reload with no live task event) and retryable THROUGH the maintained door on a real click, with the card copy truthful in both door states and lane-debt-only automatic convergence left OPEN as the same design limit 19D recorded; (B) ambiguity reconciled at the server with ONE outcome envelope and an ATTESTED gated in-flight witness (mocked transport, not real-network); (C) covered ids retired with the covering burst's completion OBSERVED through a present `decisionPendingRefresh` true→false transition. Browser/Playwright parity for all three stays OPEN — `apps/web/tests/full-stack/planning-v2.spec.ts` was never created.
- **Sandbox/service legs honestly OPEN:** the dev OpenSandbox services were started per user consent yet the attempt was BLOCKED by bind-mount drift (directories where the copied `secrets/` files were expected) and the gateway was never probed; at close ZERO containers run and the live PostgreSQL is the HOST server; the sandbox lane additionally fails at its own `TEST_POSTGRES_URL` gate credential-free and its v6 acceptance is gated by the preserved `plan_invalid`. The `docs/operations/planning-v2.md` runbook now states only executable commands, labels the child/browser guards PLANNED and the ChatStore journey MOCKED, and states the owned-schema/never-CREATE-DROP isolation requirement.

**Carried after Task 19 (owners in the master ledger):** 19E `plan_invalid` + the `6b` PG gate, 19B `1b` (separately authorized alpha/source-reuse), 19F item 6 + credential hygiene + the exit-5 governance exception, 19G general cleanup + maintained-worker recovery + credential surfaces, the actual-sandbox journey and every Playwright journey, plus Task 18's carried owners (the `exit`-word emitter, the α lossy corrupt-lane shape, the 17B-1/17B-2 web fixture re-pin + v6 presentation mount, 18F optional hardening). Next: **Task 20** live acceptance, last and behind explicit live/provider authorization.
