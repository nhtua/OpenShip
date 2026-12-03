---
type: spec
summary: Complete the v6 agent by wiring the capabilities delivered across the last 321 commits into one continuing graph, one plan contract, one context/evidence catalog and one dispatch/verification path; the connected new-conversation journey is the controlling acceptance gate.
date: 2026-11-23
status: approved-for-planning (revision 3, amended/narrowed for MVP delivery by 2026-12-01-v6-deliverable-continuity-scope-design.md)
---

# V6-native agent completion — one continuing agent over the delivered foundations

## 1. Why this revision exists

> **2026-12-01 MVP Scope Narrowing:** For initial end-to-end delivery, this specification is amended and narrowed by [2026-12-01-v6-deliverable-continuity-scope-design.md](2026-12-01-v6-deliverable-continuity-scope-design.md) (1 conversation = 1 extending `run_id`, anytime reasoning/planning, full run-scoped context, and all 4 sandbox profiles). Deferred hardening and multi-run accounting items remain tracked in [2026-12-01-v6-post-mvp-hardening-backlog.md](../plans/2026-12-01-v6-post-mvp-hardening-backlog.md).

The [2026-11-13 design](2026-11-13-planning-v2-conversation-continuity-and-python-repair-design.md)
and its [2026-11-14 no-compatibility addendum](2026-11-14-agent-v6-reuse-v5-scope-addendum.md)
remain the requirements source. This revision does not restate them. It responds
to the 2026-11-23 integration audit, which found that the repository built most
of the machinery for a continuing agent but never wired the machinery into one
working path.

The last 321 commits delivered real infrastructure: session identity, ownership,
guarded checkpointing, inbox admission, a tool gateway, artifacts, input
bindings, Python reports, source lineage, accounting, verification, repair
decisions, successor grants, public projections, retention and restore. Those
foundations are reusable. The failure was integration sequencing, cross-task
contract ownership and acceptance enforcement:

- A run-local task graph was invoked behind the persistent conversation graph,
  reducing history to role/content text and dropping normalized tool exchanges.
- The planner wrote one plan contract while the v6 verifier read another, so the
  actual composed path failed with `plan_invalid`.
- The prompt advertised earlier artifacts while the validator accepted only the
  current task's attempts and observations; a rejected informational assessment
  fell back to classifying the turn as a task.
- Component and fixture-seeded journeys were accepted in place of the connected
  journey, so a local green could coexist with a broken agent.
- Several maintained abilities were never shown to be selectable, dispatchable
  and verifiable through the v6 plan path at all.

This revision therefore specifies four things, in this order: the reuse
boundary, the integration contracts that make the pieces one agent, the
abilities that one agent must expose, and an acceptance ladder that makes a
narrower close invalid. The implementation plan must wire existing components
first and rebuild only what is proven incompatible.

Authority is unchanged. Only new conversations are in scope. Old conversations,
jobs, checkpoints and artifacts are preserved and never imported. Writing or
approving this spec authorizes planning, not implementation, live model calls,
dev migration, activation, push or merge.

## 2. The delivered foundation: what to keep

The audit classified 321 commits since `d4ab5dc`: 159 touched application
source, schema or web code; 72 touched tests/tooling without those application
paths; 90 were documentation/configuration only. The following table is the
reuse ledger the implementation plan must consume rather than reproduce.

| Domain | Delivered in the existing tree | Disposition | Wiring obligation |
| --- | --- | --- | --- |
| Session identity, ownership, fences | `runs/sessions/{models,ownership,admission}.py`; migrations 039 and later | Keep | Bind every new v6 invocation to one session thread and the live owner/fence. |
| Guarded PostgreSQL checkpoints | `runs/sessions/checkpointer.py`, `runs/checkpoints.py`; accepted head/receipts | Keep and qualify | The single graph must run only on the guarded saver; both `put` and `put_writes` remain fenced. |
| Stage ledger and reconciliation | `runs/sessions/{stages,reconcile}.py` | Keep | Every paid stage commits an input receipt/result before checkpoint publication; no replay of committed effects. |
| Inbox, queue and transport | `runs/inbox/`, `runs/queue.py`, `messaging/relay.py` | Keep | Preserve FIFO input admission, claim/fence, outbox identity and successor delivery. Add new-generation exclusion only. |
| Gateway, publication and artifacts | `execution/{gateway,publication,python_publication}.py`, `artifacts/` | Keep as the only dispatch path | Graph nodes select plan steps; they never call capability handlers directly. |
| Workspace and exact input authority | `workspace/`, `runs/tasks/inputs.py`, `execution/admission.py`, `sandboxes/tool.py` | Keep | Stage context exposes available conversation artifacts; dispatch binds exact identity/digest and rechecks current scope. |
| Sandbox client and evidence | `sandboxes/{client,reports,diagnostics,outputs,source_versions}.py` | Keep | Retain typed process/completion evidence, bounded sanitized diagnostics and immutable source versions. |
| Python failure publication and repair | `execution/python_publication.py`, `runs/tasks/{repair,v6_clock,clock}.py` | Keep | The repair node diagnoses published failed reports and retries the same logical step within existing bounds. |
| Cumulative allowances | `runs/tasks/allowances.py`, `runs/budget.py`, allowance migrations | Keep | Charge steps/tools/turns/generations/output/active time independently; a repair cycle never rewrites the base. |
| Task decisions and successors | `runs/tasks/{v6_decisions,continuation}.py`, decision contracts | Keep | Wait nodes reference durable requests; validated commands consume exactly one grant and at most one successor. |
| Verification | `runs/tasks/{checks,v6_verification}.py` | Keep the evaluators and byte/provenance checks | Read the canonical plan and resolve declared output aliases to committed outputs. |
| Projections and web cards | `runs/tasks/v6_projections.py`, `runs/sessions/projections.py`, `apps/web/src/components/chat/` | Keep | Project one current plan/status; stream and reload must agree; retained refresh debt needs an operable bounded control. |
| Retention, archive, restore | `events/retention.py`, `workspace/maintenance.py`, `runs/sessions/restore.py`, `chat/lifecycle.py` | Keep the policy and consistency report | Native sessions protect referenced history/bytes after terminal runs; old data is excluded from every sweep. |
| Migrations 039–047 | Applied additive revisions | Keep unchanged | One new revision may add the runtime generation marker and widen a v6 CHECK; no old row rewrite. |
| Existing tests and qualification records | API and web suites, guard/race/security tests, Task 19 records | Keep current behavior tests | Retire only compatibility-only tests, with a reviewed node-ID replacement map and retained safety assertions. |

### 2.1 What is not reusable as the runtime

These pieces may contain useful algorithms, but they must not remain a second
execution engine or a parallel contract:

- `runs/task_graph.py` invoked as a nested graph from the conversation worker.
- `Clients.task_turn` and `invoke_task_lifecycle` in `runs/worker.py` and
  `runs/conversation_graph.py`.
- The split executable `TaskPlan` / criteria-only `TaskPlanV2` contracts.
- A prompt-only evidence list that is not the validator's catalog.
- Journey fixtures that seed `TaskRecord`, `TaskPlanRecord`, attempts,
  operations or verification verdicts.
- Per-ability graph nodes or a second planner/dispatcher for v6.

Extract algorithms from the old task graph where useful. Do not keep the old
graph as a hidden execution engine.

## 3. The integration defects this work must eliminate

| ID | Defect and current source | Observed consequence | Required contract |
| --- | --- | --- | --- |
| D1 | The persistent graph delegates to a fresh task graph backed by `InMemorySaver` and strips entries to `role`/`content` (`runs/worker.py` `_v6_runtime_factory`; `runs/conversation_graph.py::answer`). | The second graph has no normalized tool pairs or provenance; task verification is unreachable from the actual conversation path; a restart cannot reproduce the agent. | One graph owns interpretation, planning, execution, verification, repair and waits on the session thread. No nested agent graph. |
| D2 | Planner emits `TaskPlan` (`runs/tasks/inference.py::_plan_of`); `_save_plan` requires `TaskPlan`; `verify_step_v6` parses `TaskPlanV2` (`runs/tasks/v6_verification.py`). | Real writer→verifier path raises `plan_invalid`; isolated verifier tests passed only because they supplied v2 plans. | One canonical executable plan type is written, approved, dispatched, read and verified. |
| D3 | Prompt context advertises earlier artifacts, but `_allowed_refs` accepts only current-run attempts/observations; `evidence_only_assessment` falls back to `classification="task"`. | Earlier CSV/chart citations are rejected; an informational axis question becomes a task; planning then fails on citations or empty steps. | One scoped catalog renders the prompt and validates the response; interpretation failure is a truthful no-dispatch outcome, never a task fallback. |
| D4 | Qualification fixtures seed the task and initial plan and label the follow-up as door composition (`tests/fixtures/planning_v2/journey.py`; `tests/test_planning_v2_journeys.py`). | A green component proof coexisted with a broken product journey; never-landed harness/browser files were treated as optional. | The connected journey creates its own task/plan/attempt/verdict through the product; only setup data may be seeded. |
| D5 | The capability catalog contains search, workspace, AWS, download, sandbox and Python abilities, but only a narrow slice was proven through v6 plan→dispatch→verify. | Abilities are not reliably reachable from one plan path; some may only work through manual tool APIs or the old graph. | Every admitted capability is selectable by a plan step, dispatched through the gateway, published as evidence and citable/verifiable. |
| D6 | Service and browser legs remained unbuilt: fixture worker/manual ACK, missing full-stack process harness and Playwright spec, lifecycle/hygiene residues. | The graph cannot be called complete from credential-free component evidence alone. | Real PG, broker, sandbox and browser gates run the actual maintained doors at the required level. |

The old `plan_invalid` failure is a product defect to fix here, not a fixture to
adjust, a test to xfail, or an expected failure to preserve as closure.

## 4. One agent: topology and invariants

### 4.1 Fixed topology

```text
admit / reconcile
  -> prepare_stage
     -> interpret
        -> ordinary answer -> publish_final -> END
        -> clarification -> prepare_wait -> interrupt
        -> plan / revise -> validate -> persist
           -> approval when required -> prepare_wait -> interrupt
           -> select eligible step -> bind exact inputs -> prepare_attempt -> dispatch
              -> inspect committed result -> verify / assess satisfaction
                 -> passed -> next step or verified final response -> END
                 -> known repairable failure -> diagnose -> corrected source -> retry same step
                 -> missing input / exhausted allowance or repair -> prepare_wait -> interrupt
                 -> uncertain dispatch -> retained-evidence diagnosis -> recovery wait
                 -> denied / hard limit -> truthful partial or blocked response -> END
```

Nodes are small services over the existing ledgers. Plans and revisions are
data, not dynamically generated nodes. The graph has fixed named edges and one
factory: `build_conversation_graph(checkpointer, *, runtime_factory)`.

### 4.2 Seven invariants

1. **One session thread.** The root `thread_id` is the opaque session UUID.
   Epoch, run, fence and attempt are not per-turn namespaces. A new input, a
   committed resume and an unfinished recovery use the same root thread.
2. **One graph.** The worker invokes exactly this graph with the guarded saver.
   No run-local in-memory task graph and no v5 runtime fallback.
3. **One canonical plan.** The planner draft, durable plan row, approval,
   dispatch, verifier and public projection share one executable contract and
   one canonical digest.
4. **One stage context.** A stage's prompt, evidence catalog and citation
   validator are built from the same scoped view and carry the same tokens.
5. **One dispatch/publication/verification path.** Every capability goes
   through the maintained gateway, operation publication and verification
   checks. Graph nodes do not call handlers directly.
6. **One reconciliation protocol.** Committed stages, operations, decisions and
   final responses are reconciled by identity before any paid call or repeat.
   Uncertain execution is never replayed automatically.
7. **One controlling gate.** The connected new-conversation journey is the
   highest-level proof available at every stage; a red connected leg keeps the
   task and the parent open.

### 4.3 State and authority

The serializable session state retains ordered entry identities, task and
artifact references, applied frontiers, committed stage references and a bounded
active cursor. An entry preserves its normalized message, stable identity,
sequence and run/operation provenance. Tool calls and results remain paired by
origin-qualified identity.

Application ledgers remain authoritative for plans, commands, operations,
artifacts, accounting and verification. Checkpoint references do not fabricate
authority or duplicate those ledgers as independently writable records.
Clients, credentials, claims and database handles remain invocation-local.

Completing a run clears transient drafts/errors/cursors for the next episode,
not the conversation history. The next input resumes the same thread at its
entry point; a bound decision resumes its interrupt; unfinished recovery uses
saved work without injecting another user message.

Production uses the guarded durable saver and synchronous boundary durability.
No null or in-memory saver may back the actual worker graph. In-memory savers are
permitted only in explicitly labeled framework/unit tests.

## 5. Abilities the completed agent must expose

The catalog is already broad, but not every entry is model-selectable. The
integration obligation is not to add more tools. It is to make the existing
model-selectable abilities reachable through the one plan/execution/verification
path, and to keep the operator/manual abilities working through their maintained
doors without pretending a task plan can select them.

**Model-selectable plan abilities** (the only capabilities a plan step may name):

| Ability | Existing implementation | Unified-path requirement | Minimum proof |
| --- | --- | --- | --- |
| File discovery/read | `workspace_list_files`, `workspace_read_file` | Earlier artifact discovery and bounded read | Connected CF |
| External download | `download_file` | Plan step → gateway → artifact evidence | Connected CF with maintained transport |
| Python analysis | `python_execute`, sandbox client/reports/source lineage | Execute, publish typed result, verify, repair | Connected CF; actual sandbox later |
| Web search | `brave_web_search`, `tavily_web_search` | Plan step → gateway → observation evidence | Connected CF with static HTTP transport |
| AWS discovery/read | `aws_read_catalog`, `aws_read` | Same path; connector/operator gated | Connected CF with connector double |

**Operator/manual abilities** (maintained, not model-selectable):

| Ability | Existing implementation | Requirement |
| --- | --- | --- |
| Sandbox readiness/analysis | `sandbox_analysis` | Keep its maintained manual/operator door and published evidence; do not invent a plan selection for it. |
| AWS readiness | `aws_check_connection` | Keep the explicit operator readiness check; never model-selected. |
| AWS metadata/storage | `aws_s3_bucket_metadata`, `aws_s3_bucket_storage` | Keep their maintained operator doors and immutable observations; their existing evidence remains citable where published. |

**Agent abilities beyond tool selection**:

| Ability | Existing implementation | Unified-path requirement | Minimum proof |
| --- | --- | --- | --- |
| Ordinary conversation and follow-up | `sessions/context.py`, model runner, transcript | Full admitted history; answer without a plan | Connected CF |
| Clarification | inbox admission, clarification decisions | Durable wait; no model/tool work before interrupt | Connected CF, PG restart |
| Plan and revision | `tasks/inference.py` planner algorithms | Draft → validate → persist → approve → dispatch | Connected CF |
| Verification | `tasks/checks.py`, `tasks/v6_verification.py` | Criteria resolve actual outputs/bytes | Connected CF, PG bytes |
| Repair | `tasks/repair.py`, Python publication | Fresh evidence-bound diagnosis; same logical step | Connected CF |
| Wait/decision/continuation | `tasks/{v6_decisions,continuation}.py` | Typed authenticated commands; one successor | Connected CF, PG |
| Restart/recovery | `sessions/{stages,reconcile,checkpointer}.py` | No duplicate effects; no automatic uncertain replay | PG, broker |
| Presentation | projections, web cards | Stream/reload parity; honest partial/verified status | Mounted web, browser |

Rules:

- A plan step names a model-selectable admitted capability by ID; the backend
  rebuilds the exact `CapabilityRef` from the pinned snapshot. A model cannot
  mint a capability, profile, permission or artifact identity, and cannot
  select an operator/manual ability.
- Every dispatch uses the maintained `ToolGateway`. Nodes do not branch on
  capability ID to call handlers.
- Every result is published with its evidence identity and can be cited by a
  later stage. Verification sees actual bytes/digests, not a model claim.
- Manual tool APIs and non-agent product features remain. They are not the v6
  agent path and must not be broken by the rewrite.
- `sandbox_analysis` and `python_execute` both remain maintained abilities. Do
  not consolidate or delete either without an explicit scoped decision.
- Capability-specific synthetic transports are allowed in credential-free
  tests. A synthetic transport replaces only external I/O; it never replaces
  admission, the graph, plan validation, gateway dispatch, publication or
  verification.
- Credential-gated abilities need not execute against real services in the
  credential-free lane. Their selection, validation, dispatch and publication
  are still proven through the real product path with maintained doubles; real
  service qualification is a separate gate.

## 6. Context, evidence and authority

### 6.1 One stage context view

For each model-assisted stage, build a typed `StageContext` containing:

- The admitted input frontier and current request.
- Full retained public conversation history and complete normalized model/tool
  exchanges appropriate to the stage, with identities and provenance.
- Relevant task goals, immutable plan revisions, decisions and recorded
  outcomes, including earlier tasks rather than only the current run.
- Available conversation artifact identities, names, media types, digests,
  producer references and availability.
- A typed evidence catalog and the exact rendered citation tokens the stage may
  use.
- Current execution choices and permissions, separated from historical facts.
- Input/evidence digests and the model binding for stage replay identity.

Stage roles may receive different instructions and evidence detail. They must
not receive inconsistent reference identities or silently lose admitted
history. UI-only internal envelopes and private provider continuation do not
become public chat. Compatible private continuation stays private; incompatible
bindings receive normalized exchanges, not another provider's opaque state.

Retain full history without a last-N window or silent clipping. File bytes
remain outside graph state and are read through existing bounded access paths.
Oversized history causes a pre-dispatch `context_limit_exceeded` outcome that
preserves the message and session; it does not trim, switch providers or start
an empty thread. Keep existing per-tool content limits.

### 6.2 Citation contract

The context builder assigns stable typed citation tokens to scoped records:
artifact, operation, message and report references. The same catalog renders
the prompt and validates the response. Tokens are server-assigned references,
not permission grants.

- Metadata-only visibility is labeled `metadata`: citing a chart's existence is
  not proof its axis label or pixels were inspected.
- Claims about bytes require an authorized read/inspection and its committed
  evidence (`inspected`).
- Unavailable bytes are labeled `missing` and remain an explicit gap.
- Unknown, malformed, stale or foreign tokens fail explicitly. Capability names
  are not evidence IDs. Do not accept arbitrary UUID strings or all earlier
  artifacts merely to make validation succeed.
- A model may propose which accessible file to read; the server resolves and
  authorizes the request. Recheck current access and bytes at each read or
  execution boundary.

### 6.3 History and normalized exchanges

Persist ordered entries with stable IDs and provenance. Preserve user messages,
public assistant replies, tool calls and tool results as normalized exchanges.
Tool-call/result pairing is origin-qualified; provider call IDs are not global.
Replay by ID is a no-op; conflicting content for an existing ID is an integrity
error. A tool result committed after a later user message was queued is still
included for the active admitted episode; the later message is not.

### 6.4 Interpretation and failure handling

Interpretation distinguishes an answer from retained evidence, needed
clarification, executable work and a genuine blocker.

- An informational answer creates no dummy task or empty executable plan.
- A data query requiring computation or a read may become a bounded task; it
  must not invent the result from a filename or a prior success statement.
- Use bounded correction for invalid model envelopes. The correction identifies
  the failed rule and available tokens without exposing credentials.
- If interpretation remains invalid, publish a truthful interpretation/evidence
  failure with zero tool dispatch. Do not substitute `classification="task"`.
- A planning-stage failure explains its actual category; it does not always
  advise enabling capabilities when the failure was a citation or shape problem.
- A partially executed task retains its results and task status even if the
  delivery run successfully publishes that explanation.

### 6.5 Earlier artifacts

Earlier files are reusable context, never inherited execution authority.

- A new deliverable creates a new task linked to earlier context as needed.
- An explicit authorized continuation can retain the unresolved task; ordinary
  guidance cannot consume a grant or reopen a terminal run.
- A consumer task discovers and reads earlier files through maintained
  workspace doors. Before execution it records exact artifact identity, digest,
  producer, consumer task/step/plan and the reason for use. At dispatch, current
  scope, readiness, bytes and policy are checked again.
- Filename visibility is neither an input binding nor executable-source
  authority. Cross-task data reuse does not copy decisions, credentials,
  approvals or usage. Wrong digest, unavailable bytes and cross-user/project/
  session references refuse before dispatch.

## 7. One executable plan

Replace the incompatible executable `TaskPlan` and criteria-only `TaskPlanV2`
split with one current strict contract containing:

- Task identity, immutable revision and canonical digest.
- Goal, summary and constraints.
- Ordered stable step IDs and dependency references.
- Step intent, optional model-selectable admitted capability identity, optional
  sandbox profile. A result-only step declares no capability and derives its
  verified outputs from its declared inputs.
- Exact input-binding references and declared output aliases.
- Typed completion criteria supported by the existing verifier.

The existing `TaskPlanV2` type is extended in place to carry these executable
fields; no `TaskPlanV3` is introduced. The older `TaskPlan` is no longer written
by the v6 path, remains readable only by explicitly legacy code until removal in
the plan's removal task, and is never accepted by the native verifier.

The model drafts intents, admitted capability/profile selections, output aliases
and criteria. The backend rebuilds references against the admitted snapshot and
derives binding IDs. The model cannot mint a final task identity, digest,
operation, artifact, permission or verification result.

Future output criteria may name declared aliases; verification resolves them to
the step's committed outputs. The model is never required to invent UUIDs for
outputs that do not yet exist. Unsupported criteria stay unsupported and
unverified.

The durable writer and every reader consume this same contract. Public summaries
are projections of it, not a second plan accepted by a different validator.
Approval binds the same revision/digest that dispatch and verification use.
Revisions preserve step identities already referenced by execution history.
Canonical JSON bytes are stored and hashed once for approval, reads and
verification; do not mix raw model dumps with a different ordering.

## 8. Continuity, waits and recovery

### 8.1 Completed runs and restarts

Reaching `END` completes a bounded run, not the conversation. The checkpoint and
session entries remain. A later admitted input starts the entry point on the same
root thread with a new-input delta. A worker restart loads the same session and
continues from its accepted checkpoint/state after reconciliation. The next
model request contains the earlier conversation and normalized tool exchanges.

### 8.2 Durable waits and successors

User approval and continuation use existing typed authenticated command doors,
with task/session/request/revision/digest binding. A conversational "yes" is not
a continuation grant. Prepare the request durably before interruption. The wait
node performs no model/tool work before its interrupt.

Preserve existing allowance defaults, lifetime usage and reservation settlement.
Active execution time excludes durable waits. Stale, duplicate, expired or
wrong-actor commands grant no extra work. Successor admission allocates at most
one bounded run, preserves task/step/source history and leaves the origin
terminal. A resolved command replays its committed result; it does not grant
again.

### 8.3 Reconciliation and uncertainty

All generation and execution stages reconcile committed effects using
session/epoch/run/purpose/step/attempt plus input, evidence and model binding.
An assessment that merely parses is not evidence that it belongs to the current
stage.

Before repeating work after a crash:

1. Validate current ownership, session epoch and accepted checkpoint lineage.
2. Reconcile committed model stages, operations and publication deltas.
3. Reuse committed results under their exact identities.
4. Mark genuinely unsettled dispatch uncertain; do not replay it automatically.
5. Materialize a final response and event/outbox intent once.

Uncertain dispatch uses the maintained quiescence-backed recovery decision, not
automatic repair.

### 8.4 New-conversation cutover and old-data preservation

Record explicit v6 eligibility when a new conversation is created under the new
admission path. Do not infer eligibility because an old conversation lacks a
session. Admission creates exactly one session and its initial frontier.
Eligibility also identifies this runtime/state generation; an older experimental
graph-6 session is not automatically compatible just because its graph number is
also 6. Never load an old checkpoint into the rewritten state schema.

Old conversations are outside the rewrite's execution boundary:

- No automatic bootstrap, session creation, checkpoint conversion, task upgrade,
  data deletion or background mutation.
- Attempts to execute an old conversation receive a clear unavailable-for-this-
  runtime response without scheduling work or modifying the conversation.
- Existing history/artifact reads may remain through generic read paths; they do
  not require a v5 execution engine or become acceptance of legacy support.
- Recovery, queue, relay and retention scans must not claim, finalize, rewrite or
  purge old records, including old nonterminal jobs.

After qualification, remove superseded agent factories, the runtime bridge,
v5-only plan validation paths, fallback routing and compatibility-only tests.
Do not delete shared gateway/tool services, durable rows, or historical evidence
documents as part of this removal. Schema changes use new migrations and leave
old records unchanged.

The operator rollout gate remains closed until explicitly authorized. When it is
closed, new agent admission blocks; it must not silently fall back to v5. No
implementation unit may enable the running dev stack as a side effect.

### 8.5 Lifecycle and presentation

For new v6 sessions, retention cannot delete required checkpoint lineage,
messages, transcript/tool evidence or artifact bytes after a terminal run.
Archive suspends execution without losing context. Restore validation blocks
inconsistent sessions through the actual admission door. Explicit conversation
deletion remains an operator action, not part of qualification.

The API exposes coherent session, task, run, plan, operation and report
projections. Streaming and snapshot reload agree on partial/verified/blocked
status, decisions, source versions, errors and retained artifacts. The browser
can continue the same newly created conversation after reload. Retrying a lost
decision acknowledgement reuses the command identity and cannot allocate another
successor or grant. Retained refresh debt has truthful copy and an available
bounded recovery path; it must not promise automatic convergence without a
scheduler that performs it. Render untrusted text inertly and exclude
provider-private payloads, credentials and internal planning envelopes.

## 9. Acceptance: the connected gate ladder

### 9.1 Gate levels

The ladder is cumulative. `G1a` exists so the first connected planned execution
can be proved without pretending the follow-up journey is already built; it is
not a substitute for `G1`, and `G1` is not a substitute for `G3` or `G4`.

| Gate | Level | What it proves |
| --- | --- | --- |
| G0 | Connected credential-free, in-process application + real worker | A new conversation is marked for this runtime; two turns use one root thread and the real graph; no nested in-memory task graph; old data is untouched. |
| G1a | Connected credential-free, in-process application + real worker + maintained synthetic external transports | The product creates a task and canonical plan, dispatches a real step through the gateway, verifies actual outputs and reaches its own verified `END` without seeded task/plan/attempt/operation/verdict rows. |
| G1 | Connected credential-free, in-process application + real worker + maintained synthetic external transports | G1a plus restart and an earlier-artifact follow-up: the next task consumes exact prior bytes through maintained access, and an informational axis question answers from inspected evidence without a dummy plan. |
| G2 | Connected credential-free ability matrix | Every model-selectable admitted capability is selectable by a plan step, dispatched through the gateway, published as evidence and citable/verifiable; every operator/manual ability still works through its maintained door. |
| G3 | Connected CF plus owned PostgreSQL and barrier tests | Repair, waits, decisions, successor handoff, accounting, crash/replay, ownership, retention/restore and secrecy hold at process/database boundaries. |
| G4 | Owned real services and mounted browser | Actual OpenSandbox, maintained worker/relay/ACK/lease expiry and Playwright journeys pass with static model transport and lane-owned resources. |

A `G4` proof is not replaced by `G3`; a `G3` proof is not replaced by `G1`; a
`G1` proof is not replaced by unit tests; `G1a` is not a substitute for `G1`.
The gate ladder is cumulative: a task adds connected cases and must keep every
case that already exists green. A property is closed only at its own listed
level, never because a lower-level case passed.

### 9.2 Controlling rules

- Every task reruns every connected case that exists at its level or below,
  including all earlier gate cases. If any existing case is red, the task is
  **OPEN**, even if its unit tests pass. A task may add cases; it may not remove,
  skip, deselect or replace one.
- Connected tests may seed only setup data: users, projects, conversations,
  uploaded input artifacts and static model/external transport scripts. They may
  not seed `TaskRecord`, `TaskPlanRecord`, attempts, operations, source versions,
  verification reports, decisions or grants.
- Connected tests must assert product-created identities: the plan row, attempt,
  operation and verdict originate from the real planner/dispatcher/verifier.
- A selected mandatory test may not be skipped, xfailed, deselected or replaced
  by an equivalent manual check. Missing prerequisites fail before work.
- A component, store or mounted-web pass may be recorded as progress, but it
  never closes a property whose required level is connected/service/browser.
- The parent is not "closed at a narrower scope." It is either qualified at the
  required levels or has named open properties and owners.
- Automated PostgreSQL lanes use process-env `TEST_POSTGRES_URL`, the existing
  `openship_test` database and owned `planning_v2_test_<32 hex>` schemas. They
  never CREATE or DROP databases and never target the manual-QA `openship`
  database. The credential-free lane runs from `apps/api` with
  `PYTEST_ADDOPTS` carrying the tool-admission ignore flag; no two full-lane
  sweeps run concurrently.

### 9.3 Required properties

| ID | Gate | Required proof | Final evidence owner |
| --- | --- | --- | --- |
| P01 | G0 | Fresh conversation creation and HTTP submission select v6 for this runtime, create one session and one persistent thread. | Boundary + graph tasks; real HTTP→worker connected test |
| P02 | G0 | Two turns use the same root thread, include the first answer in the second request, and never construct the nested in-memory task graph. | Graph/worker connected test |
| P03 | G0–G4 | Old conversations, jobs, checkpoints and artifacts remain byte/row unchanged across admission refusal, worker/relay scans, new-schema initialization and retention tests. | Boundary, lifecycle and service tasks |
| P04 | G0 | Invalid interpretation ends truthfully with zero task rows and zero tool dispatch; it never becomes `classification="task"`. | Interpretation connected test |
| P05 | G1a (+ PG composed worker) | The real planner writes the canonical plan, approval binds it, dispatch executes it and the verifier reads it without `plan_invalid`; no task/plan/verdict seed bypasses the path. | Canonical-plan task |
| P06 | G1a | A real task executes, inspects actual outputs, records satisfied criteria and reaches its own verified `END`. | Planning/execution task |
| P07 | G1 | Restart then a style/data follow-up consumes the exact earlier artifact in a new task; different task IDs share context, not authority. | Context/follow-up task |
| P08 | G1 | An axis explanation supported by inspected retained evidence answers without a dummy plan; missing evidence is read or reported missing, never invented. | Context/follow-up task |
| P09 | G1/G3 | A top-five query reads the earlier CSV through maintained access, computes the ranking independently and publishes checked results without re-upload or unneeded re-download. | Planning/execution + follow-up tasks |
| P10 | G2 | Every model-selectable capability (`brave_web_search`, `tavily_web_search`, `workspace_list_files`, `workspace_read_file`, `download_file`, `python_execute`, `aws_read_catalog`, `aws_read`) is selectable, dispatched and published through the one path. Every non-model-selectable maintained ability (`sandbox_analysis`, `aws_check_connection`, `aws_s3_bucket_metadata`, `aws_s3_bucket_storage`) still works through its manual/operator door, and published evidence remains citable. | Ability-matrix task |
| P11 | G1a–G4 | Connected/service tests contain no seeded task/plan/attempt/operation/verdict success; only setup data and transport scripts. | Every connected task; final audit |
| P12 | G3 | Real maintained Python client/gateway flow retains a `KeyError`, a fresh diagnosis, corrected source and verified output on the same logical step. | Repair task |
| P13 | G1a–G3 | A zero-exit wrong result stays unverified; an unsupported or empty required check cannot pass. | Verification/repair tasks |
| P14 | G3 | The default three-attempt cycle, no-progress early stop, exhausted allowance and no-inference escalation are reached with exact dispatch/generation/source counts and no hidden fixture widening. | Repair task |
| P15 | G3 | Bound approval/clarification/repair waits survive process death and browser absence; typed prose, duplicate, stale, expired and wrong-actor commands grant nothing. | Waits task |
| P16 | G3–G4 | A bound continuation after episode termination creates one successor, retains task usage/source history and never reopens the origin; accounting settles once. | Waits/continuation task |
| P17 | G3 | Barrier-controlled crashes at paid stage, operation, checkpoint and final publication produce no duplicate committed effects; uncertain dispatch count stays unchanged. | Replay task |
| P18 | G3 | Real PostgreSQL process competition and stale lease/epoch/cancel/archive cases preserve one accepted checkpoint lineage, including pending writes. | Replay PG task |
| P19 | G4 | Real JetStream maintained worker/delivery/ACK, failure handoff and lease-expiry recovery preserve once-only effects; cleanup affects only recorded lane-owned resources. | Service-lane task |
| P20 | G3 | New-session retention/archive/restore preserves required history, checkpoints and artifact bytes; inconsistent restore blocks actual execution. | Lifecycle task |
| P21 | G3–G4 | Secrets/private continuation do not cross incompatible bindings, logs, child environments or public render paths; hostile diagnostic text is inert. | Lifecycle/secrecy and browser tasks |
| P22 | G3–G4 | Mounted browser journeys compare stream state with reload snapshots and cover decision retry identity, overlapping reads, retained refresh recovery and hostile text. | Projection/web and browser tasks |
| P23 | G4 | An isolated actual OpenSandbox plus browser journey passes with static model transport, owned PostgreSQL schemas and lane broker; missing prerequisites fail before work, never silently skip or fall back live. | Full-stack task |
| P24 | G1–G3 (code/import) | Superseded agent execution paths and compatibility-only adapters are absent from maintained dispatch; every retired test has a reviewed replacement and retained safety assertion; manual tool APIs still work. | Removal task |
| P25 | Test gate (pre-G0) | The test launcher/hook actually selects and runs its v6 tests; all-empty shards fail; a service-only selection exits nonzero or runs a credential-free guard. | Test-gate task |
| P26 | G1 | Full-context overflow blocks before dispatch while preserving the input and session; no model call is made. | Context task |
| P27 | G0/G3 | Full admitted history and normalized tool exchanges survive `END`, subsequent messages, provider change and worker restart; later queued input remains excluded until admitted. | Context/graph/replay tasks |
| P28 | Separate | Live-provider acceptance is explicitly authorized, separately evidenced and never inferred from this spec's credential-free/service qualification. | Live acceptance (outside this closure) |

### 9.4 What must never count as closure

- A unit test that supplies a `TaskPlanV2` directly to the verifier.
- A fixture that inserts the task, plan, attempt, operation or verdict.
- A component that can answer through the old bridge or a fake `task_turn`.
- A plan draft that cites earlier artifacts the prompt shows but the validator
  does not accept.
- A service test that substitutes a fixture worker with manual ACK for the
  maintained worker.
- A browser test that mounts a component without the real app/API/worker path.
- A pass count that hides deselection, a new skip, an expected failure or an
  all-empty shard.

## 10. Boundaries and non-goals

In scope: one v6 graph and worker integration; one canonical plan; one stage
context/evidence catalog; each admitted ability through the one dispatch path;
ordinary answers, planning, execution, verification, repair, waits and
continuation; exact earlier-artifact use; restart/recovery; coherent API/browser
projection; connected PG/broker/sandbox/browser evidence; removal of superseded
agent paths after replacement coverage.

Out of scope: importing, converting, resuming or deleting old conversations; a
second gateway/scheduler/artifact store/authority ledger/model runner; compaction,
summarization or silent history windowing; reopening terminal runs or inheriting
old permissions; changing task allowances or default repair ceilings; automatic
dev/production activation, live model calls (including the manual model server at
`127.0.0.1:1212`), push or merge; unrelated repository-wide lint/secret cleanup.

Safety defaults preserved: base task allowances 32 steps, 64 tool calls, 128
model turns, 256 generation attempts, 48,000 output-token reservation; per-request
output 4,000; default three total automatic attempts per repair cycle; independent
operator/provider hard caps. Repair attempts, episode limits and per-turn provider
retries are different dimensions and must not be substituted for one another.

## 11. Self-review and next gate

- The existing foundation is explicitly reused; the plan must not rebuild the
  session, gateway, artifact, accounting, verification or decision machinery.
- The bridge, the split plan contracts, the prompt-only evidence list and the
  seeded journeys are named as integration defects, not treated as acceptable
  components.
- Every admitted ability has a wired path and a named proof level.
- The connected journey is the controlling gate from the first product task, not
  final-task evidence.
- Component/service levels are distinguished; a lower level cannot replace a
  higher one.
- Old data preservation and new-conversation-only qualification are explicit.
- No live calls, data cleanup, deployment or implementation is authorized.

**Next gate:** review the [implementation plan](../plans/2026-11-23-v6-native-continuity-completion.md).
That plan must show a walking skeleton early, a connected gate after every task,
the exact reuse mapping, file-level ownership, RED/GREEN cases, service
permissions and the retirement map. Implementation starts only after the plan is
reviewed and its execution method confirmed.

## 12. Revision 3 Amendment (2026-11-25): Full Continuity and Anytime Autonomous Reasoning

### 12.1 Reaffirming the two ultimate master-plan goals

Following completion of Tasks 0–3 and the mid-flight audit at Task 4 across the
branch's 350+ commits, this amendment locks the remaining integration (Tasks
4–12) strictly to the master plan's two ultimate goals without reopening or
mutating completed Tasks 0–3:

1. **Persistent conversation continuity:** Every admitted user message, public
   assistant reply, normalized model tool call and tool result, failed
   diagnostic report, manual tool outcome, and artifact/evidence reference
   remains persistently available throughout a conversation across `END`,
   successors, worker restarts, and browser reloads, without silent clipping,
   dropped tool pairs, or broken checkpoint lineage.
2. **Anytime automatic reasoning and planning:** The agent's bounded reasoning
   and planning abilities can be invoked automatically at any decision point in
   the single fixed graph—not only once at turn entry—to inspect committed
   evidence, judge what happened, and decide what to do next (`execute`,
   `repair`, `revise` into a new canonical plan revision, `clarify`/`wait`,
   `synthesize_answer`, or honest `stop`), within pinned allowances, live tool
   policy, and human-approval boundaries.

### 12.2 Mid-flight integration defects closed in Tasks 4–12 (D7–D12)

The audit of the post-Task-3 tree identified six concrete defects that would
prevent the remaining tasks from fulfilling the two goals above even if every
original Task 4–12 checklist item passed locally:

| ID | Audited defect in current tree | Consequence if unfixed | Required contract & owner |
| --- | --- | --- | --- |
| D7 | `validate_plan_draft` (`runs/tasks/inference.py`) hard-rejects all 6 non-numeric criterion kinds (`kind != "numeric_value"`), requires a literal `"under key X"` + single-CSV regex in user prose, enforces literal substring `goal in request_text`, and skips `model_selectable` checks. | Non-CSV abilities (`workspace_list_files`, `aws_read_catalog`) permanently abstain; PNG charts (`image_structure`), rankings (`semantic`), and search/AWS observations cannot verify natively without fake sidecar CSVs. | Generalize `validate_plan_draft` to all 7 maintained criterion families over artifacts and committed observation payloads, preserving byte-recomputed CSV checks, abstaining unsupported predicates, and direct `model_selectable` enforcement (**Task 4**). |
| D8 | `runs/nodes/execution.py` never writes tool calls/results to `RunTranscriptRecord`/`SessionEntry`/`entries`; `runs/sessions/history.py` strips assistant `tool_calls` and crashes on private continuation; `context.py` mixes inbox event sequences with 0-based `SessionEntry` sequences; `evidence.py` drops prior-run ops, observation-only ops, failed ops/`report` refs, and crashes on missing artifacts instead of marking `missing`; `sessions/admission.py` caps `conversation_artifacts` at 16; `worker.py`/cancel/expiry never release `SessionOwner` back to `idle`. | Multi-step plans are blind to Step 1's output; tool-call/result pairs vanish across turns/restarts; `SessionSummaryV1` stays `executing` forever after `END`; older files disappear past 16 artifacts; missing prior bytes abort unrelated work. | Persist and pair normalized tool exchanges with origin-qualified call IDs; separate inbox `input_frontier` from `SessionEntry` sequence; expose full conversation/observation/report/`missing` evidence in `EvidenceCatalog`; remove the 16-artifact silent cap; wire `import_manual_outcome` and `release_session_owner(..., disposition="idle")` (**Task 4**). |
| D9 | `conversation_graph.py` is a rigid one-shot pipeline (`interpret -> draft_plan -> task_step -> dispatch -> verify -> finish_task`) with no post-step reasoning (`assess_next`/`switch`), no `revise -> draft_plan` loop (`planning.py` hardcodes `revision=1`), no `synthesize_answer` (`finish_task` returns a canned string), no dynamic `bind_workspace_reads_for_step`, no live policy/profile re-check, broken v6 `profile_id` in `python_tool.py`, no bounded envelope correction, and `SessionRuntime.run_stage` / `RunBudget` unwired. | The agent cannot reason or re-plan automatically after discovery/observation/partial steps, cannot answer from tool outputs, breaks dynamic workspace-read pipelines and sandbox profiles, mislabels plan refusals as `interpretation_invalid`, and bypasses `RunBudget`. | Implement `SessionRuntime.run_stage` with `RunBudget` and post-prompt size checks across all stages, restore dynamic workspace-read binding and v6 `profile_id` (**Task 4**); add fixed `assess_next`/`switch`, `revise -> draft_plan` (`classify_revision` on `TaskPlanV2`), `synthesize_answer`, `completion_stop_v6`, and bounded envelope correction (**Task 5**). |
| D10 | `allowances.py` & `v6_clock.py` hard-refuse `row.count != 1` and ignore `TaskGrantRecord`; `v6_decisions.py` only grows 2 of 6 dimensions, attaches execution increments onto `repair_cycle` grants, and handles only 5 of 12 actions / 3 of 7 request kinds; `continuation.py` (`reconcile_session_resume`, `reconcile_wait_to_end`) writes fake `accepted_checkpoint_id`s (`task-resume:...`, `task-wait-to-end:...`) that crash `GuardedPostgresSaver` and fail `restore.py`; `worker.py` has no `Command(resume=...)` and crashes on successor runs (which lack a new `user_msg`); `inputs.py` rejects successor-run plan revisions; `messaging/delivery.py` fails on successor/multi-wait tasks; `inbox/promotion.py` permanently fails queued entries on transient admission errors. | Approved continuations grant no real execution capacity (and naive grant summing would double-grant or leak repairs into execution); every wait/successor crashes on PostgreSQL checkpoints and worker claim; Copilot approval, clarification, configuration, and recovery waits cannot resume end-to-end; multi-wait journeys fail. | Compute effective execution capacity from `kind == "execution_continuation"` `TaskGrantRecord`s (never `repair_cycle` grants, while preserving the anti-tamper guard rejecting arbitrary `row.count` without matching grants), expand to all 6 renewable dimensions, separate base from hard caps, implement all 7 request kinds / 12 actions, wire `Command(resume=...)` + successor worker/catalog/input/delivery support (passing `active_run_id=runtime.run_id` while keeping `task_context.root_run_id == task.run_id`), keep `accepted_checkpoint_id` strictly on real saver checkpoints, and keep transient promotion deferrals queued (**Task 6**). |
| D11 | `checkpointer.py` assigns `_inflight_put` outside `_guard_lock` with no `try/finally` reset; `stages.py::commit_stage_input` stores a full second transcript and `context.py` rejects receipt replay after response commit; `workspace/maintenance.py`, `artifacts/maintenance.py`, `restore.py::audit_restored_sessions`, `events/retention.py`, and `queue.py::claim_next` leak across old conversations or prune native conversation-level events/artifacts; `chat/lifecycle.py` archive/unarchive silently resets `blocked`/`waiting` sessions to `idle`; `messaging/connection.py` & `worker.py` leak raw exception strings; `POST /api/runs/{id}/turns` remains a wide-open v1–v5 bypass on native conversations; `messaging/command.py`+`delivery.py` mutate/quarantine old-generation deliveries. | Failed checkpoint writes can weaken pending-write fencing; stage receipts break crash replay; sweeps mutate old data or silently unblock inconsistent restored sessions; legacy `/turns` bypasses v6 ownership; old deliveries get quarantined. | Fix `_inflight_put` locking/reset and compact replay-safe stage receipts (**Task 7**); enforce native predicates, complete artifact/event lifetime, archive disposition preservation, idempotent restore blocking, and credential/error redaction (**Task 8**); close `/turns` bypass and old-generation delivery mutation (**Task 10–11**). |
| D12 | `TaskSummaryV2` omits canonical plan steps/verdicts; `TaskDecision.vue` / `TaskTimelineEntry.vue` / `ChatView.vue` / `taskProgress.ts` only render continuation actions (no v6 `plan_confirmation`, `clarification`, `configuration`, `recovery`, or `provide_guidance` text input); `chat.ts::retryV6Refresh` fails after reload and skips pure lane debt; `events/service.py` silently drops corrupt discriminator pairs instead of coded refusal; `runs/task_graph.py` has uninventoried callers across PG7/CGALL/unit suites; `test_planning_v2_jetstream.py` and `test_planning_v2_qualification_postgres.py` have stale pre-048 seeds. | Browser J01 cannot approve plans, reply to clarifications, or recover post-reload lane debt; deleting `task_graph.py` breaks PG7/CGALL/unit suites; corrupt bindings vanish silently. | Project canonical plan steps and all 7 wait kinds to API & Web UI, fix `retryV6Refresh` and coded discriminator refusals (**Task 9**); decouple/inventory every `task_graph` caller and reconcile stale service tests (**Tasks 5, 8, 10, 11**). |

### 12.3 Amended fixed topology (still one graph, fixed edges)

The single fixed graph topology in §4.1 is refined—without adding dynamic nodes,
subgraphs, or parallel agents—so reasoning and planning are reachable after any
step execution or verification outcome:

```text
entry_reconcile (admit new_input | resume_interrupt | recover; import manual outcomes)
  -> interpret (with bounded correction over shared StageContext/EvidenceCatalog)
     -> informational -> answer -> publish -> END
     -> clarification -> prepare_wait -> wait (interrupt) -> resume_decision -> draft_plan / assess_next
     -> blocked / refusal -> refusal -> publish -> END
     -> task -> draft_plan (rev 1 or rev N+1, bounded correction, all 7 criterion families)
        -> publish_plan (classify_revision on rev > 1)
           -> approval required (Copilot, or Auto expanded_scope) -> prepare_wait -> wait (interrupt) -> resume_decision
           -> task_step (shared StageContext + prior tool pairs + live policy + RunBudget + allowance charge)
              -> dispatch (gateway + bind_workspace_reads_for_step + transcript/SessionEntry append)
              -> verify (verify_step_v6 + completion_stop_v6)
              -> assess_next / switch (automatic bounded reasoning + deterministic v6 select_action):
                 -> next eligible step -> task_step
                 -> known implementation failure -> diagnose_failure -> prepare_repair -> task_step
                 -> discovery / material approach change -> draft_plan (rev N+1) -> publish_plan
                 -> missing info / allowance / repair exhausted / uncertain recovery -> prepare_wait -> wait (interrupt)
                 -> all required steps verified -> synthesize_answer -> publish -> END
                 -> denied / hard limit / unverified stop -> repair_stop / honest TaskStopV6 -> publish -> END
```

Every model-assisted node (`interpret`, `answer`, `draft_plan`, `task_step`,
`assess_next`, `diagnose_failure`, `synthesize_answer`) executes through the
single `SessionRuntime.run_stage` boundary: stage-input receipt committed
before the call (compacted in Task 7 to drop serialized transcripts),
post-prompt `require_request_within_limits`, `RunBudget` enforcement (plus
cumulative `TaskAllowance` enforcement on every post-task stage once a
`TaskRecord` exists—pre-task `interpret` and revision-1 `draft_plan` charge
`RunBudget`/episode limits only), `mark_uncommitted_generation_dispositions`,
and `load_committed_stage` / `commit_stage_result` replay safety.

### 12.4 Traceable addition to acceptance rules

Existing properties `P01–P28` and `J01` keep their numbering and required gate
levels. Tasks 4–12 additionally prove:

- **J02 (autonomous mid-execution reasoning & re-planning, Tasks 5 and 12):** In
  one native conversation, an exploratory step (`workspace_list_files` /
  `workspace_read_file` or search/AWS observation) produces committed tool
  evidence that automatically triggers `assess_next` and a visible canonical
  plan revision (`revision=2`), preserves unaffected verified work, binds the
  discovered artifact through maintained workspace-read authority, verifies the
  deliverable against a non-numeric or real PNG/semantic criterion, and delivers
  a model-synthesized evidence-backed answer—at connected CF (Task 5) and on the
  actual sandbox/browser stack (Task 12).
