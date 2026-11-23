---
type: spec
summary: Replace the split agent orchestration with one v6-native durable graph, coherent context and evidence, and connected continuity qualification for new conversations only.
date: 2026-11-23
status: draft-awaiting-user-review
---

# V6-native graph and complete conversation continuity

## 1. Intent and authority

Deliver one current agent implementation: graph v6. A new conversation must
support ordinary discussion, planned work, exact prior-file follow-ups, bounded
repair and continuation without losing context at END, a wait, or a restart.
The implementation must work through the application and worker, not merely
through independently tested components.

User decisions recorded on 2026-11-23:

- Rewrite orchestration for v6; graph v5 may be dropped. No compatibility
  between v5 and v6 execution, graph state, plan contracts or checkpoints is
  required.
- Initially qualify **new conversations only**. Existing conversations remain
  untouched for the user's later cleanup. Do not import or convert them.
- OpenShip currently has one dev operator. Supporting an old executable
  database format is not a product requirement. This does not authorize
  deleting a database, purging rows, or changing the running dev installation.
- Prepare a spec and implementation subplan; implementation follows their
  separate review and execution approval.

This spec refines the [original continuity design](2026-11-13-planning-v2-conversation-continuity-and-python-repair-design.md)
and its [no-compatibility addendum](2026-11-14-agent-v6-reuse-v5-scope-addendum.md).
On approval, it supersedes requirements to preserve old agent execution paths,
bootstrap existing conversations, or retain incompatible graph/plan adapters
for this rewrite. The user decisions above already establish the no-compatibility
and new-conversation boundary; the detailed design below awaits written review.
Preserve the original safety, continuity and verification requirements. Reuse
sound infrastructure and algorithms, not v5 interfaces or graph structure for
their own sake.

The [parent implementation plan](../plans/2026-11-13-planning-v2-conversation-continuity-and-python-repair.md)
and [Task 19 qualification plan](../plans/2026-11-21-task-19-integrated-qualification.md)
remain historical evidence. Their narrower unit closes are not acceptance of
the complete behavior specified here.

## 2. Verified gaps this work must close

The investigated dev conversation used graph 5 with no session record.
Both follow-up snapshots already contained the earlier CSV and chart. The
model cited those files, but the assessment validator accepted only refs
from the current task's attempts and observations.

The two follow-ups differed:

- The top-five query returned two-step plans that pass independent plan-shape
  validation. Its assessment citations were rejected.
- The axis question returned informational assessments. After citation
  rejection, the fallback classified it as a task. Its planning responses
  again failed citation validation; classification disagreement and empty
  steps were additional problems, not the first observed rejection.

Relevant current integration gaps:

| Boundary | Current source | Required change in behavior |
| --- | --- | --- |
| Context versus accepted evidence | `runs/task_graph.py::_conversation_context`; `runs/tasks/inference.py::_allowed_refs`, `_assessment_of` | A stage's prompt and its accepted citation catalog come from the same scoped context view. |
| Session versus task execution | `runs/conversation_graph.py::answer`; `runs/worker.py::_v6_runtime_factory` | Remove the bridge that strips entries to user/assistant text and invokes a new in-memory task graph. |
| Assessment failure versus routing | `runs/task_graph.py::assess`; `runs/tasks/inference.py::evidence_only_assessment` | A malformed assessment cannot silently manufacture task intent or execution authority. |
| Plan writer versus verifier | `runs/tasks/inference.py::_plan_of`; `runs/tasks/state.py::_save_plan`; `runs/tasks/v6_verification.py::verify_step_v6` | One executable plan contract is written, read, approved, executed and verified. |
| Component proofs versus real continuity | `tests/fixtures/planning_v2/journey.py`; `tests/test_planning_v2_journeys.py` | Qualification starts with a fresh conversation and obtains tasks/plans/verdicts from the product itself. |

The old `plan_invalid` failure is a required product defect to eliminate here,
not a failure to hide with a new fixture, skip or expected-failure marker.

## 3. Scope and non-goals

### In scope

- One v6-native chat/agent graph and direct worker integration.
- Coherent session history, evidence references and stage identity.
- Ordinary answers, task creation/revision, approvals, execution, validation,
  satisfaction assessment, diagnosis, bounded repair and explicit continuation.
- Exact earlier-artifact discovery, reading and per-task execution bindings.
- Consistent API/event/browser presentation of the resulting state.
- Removal of superseded agent graph entry points and compatibility-only code
  and tests once their current safety behavior has replacement coverage.
- Connected deterministic, PostgreSQL, broker, sandbox and browser evidence.
- Schema evolution needed by the canonical v6 model, without old-row rewrites.

### Out of scope

- Importing, resuming, converting, deleting or qualifying old conversations.
- A second gateway, scheduler, artifact store, authority ledger or model runner.
- Compaction, summarization, silent history windowing or unlimited context.
- Reopening terminal runs or treating an old run's permissions as session grants.
- A redesign of task allowances or default repair ceilings.
- Automatic dev/production activation, live model calls, push or merge.
- Unrelated repository-wide lint/secret-scan cleanup. Existing push blockers
  remain blockers.

Manual tool APIs and infrastructure shared with other product features are
not removed merely because an old chat graph used them.

## 4. Architecture decisions

| ID | Decision |
| --- | --- |
| V6-D1 | One fixed v6 graph contains the ordinary-answer and task lifecycle nodes. No runtime v5 fallback and no fresh per-run task graph. |
| V6-D2 | Session identity owns a stable thread and epoch; runs are bounded invocations; logical tasks can span authorized runs. |
| V6-D3 | One context builder produces the stage request, scoped evidence catalog and input/evidence digests together. |
| V6-D4 | One strict executable plan contract feeds the planner, durable plan row, decisions, dispatch, verifier and public projections. |
| V6-D5 | Interpretation failure is an explicit no-dispatch outcome, not an implicit task classification. |
| V6-D6 | Earlier evidence is reusable context, never inherited execution authority. Exact input bindings and current policy still gate dispatch. |
| V6-D7 | Committed stages, operations and responses reconcile before inference or execution can repeat. Uncertain execution never automatically replays. |
| V6-D8 | Qualify new conversations only; existing data is neither imported nor mutated. |
| V6-D9 | Complete continuity requires connected application/worker and service/browser proofs; narrower component acceptance cannot close the whole spec. |
| V6-D10 | The rollout gate may block new agent admission, but cannot select v5. Activation remains an operator decision after qualification. |

### 4.1 Fixed topology

```text
admit / reconcile
  -> interpret
     -> ordinary answer -> publish final response -> END
     -> request clarification -> durable wait -> interrupt
     -> draft / revise plan -> validate and persist
        -> exact approval when required -> durable wait -> interrupt
        -> select eligible step -> bind inputs -> prepare attempt -> dispatch
           -> inspect committed results -> verify / assess satisfaction
              -> passed -> next step or verified final response -> END
              -> known repairable failure -> diagnose -> revise source -> retry
              -> missing input / exhausted allowance or repair -> wait -> interrupt
              -> uncertain dispatch -> retained-evidence diagnosis -> recovery wait
              -> denied / hard limit -> truthful partial or blocked response -> END
```

Nodes are small services over existing ledgers. Plans are data, not dynamically
generated graph nodes. Extract or rewrite useful algorithms from the current
task graph; do not call that graph as a hidden second execution engine.

### 4.2 State and authority

The serializable session state retains ordered entry identities, task and
artifact references, applied frontiers, committed stage references and a bounded
active cursor. An entry preserves its normalized message, stable identity,
sequence and run/operation provenance. Tool calls and results remain paired
using origin-qualified identity.

The application ledgers remain authoritative for plans, user commands,
operations, artifacts and accounting. Checkpoint references do not fabricate
authority or duplicate those ledgers as independently writable records.
Clients, credentials, claims and database handles remain invocation-local.

Completing a run clears transient drafts/errors/cursors for the next episode,
not the conversation history. The next input resumes the same thread at its
entry point; a bound decision resumes its interrupt; unfinished recovery uses
the saved work without injecting another user message.

Production uses the guarded durable saver and synchronous boundary durability.
No null or in-memory saver may back the actual worker graph. In-memory savers
are permitted only in explicitly labeled framework/unit tests.

## 5. Context, evidence and ordinary conversation

### 5.1 One stage context view

For each model-assisted stage, build a typed context view containing:

- The admitted input frontier and current request.
- Full retained public conversation history and complete normalized model/tool
  exchanges appropriate to that stage, with identities and provenance.
- Relevant task goals, immutable plan revisions, decisions and recorded
  outcomes, including earlier tasks rather than only the current run.
- Available conversation artifact identities, names, media types, digests,
  producer references and availability.
- A typed evidence catalog and the exact rendered citation tokens the stage
  may use.
- Current execution choices and permissions, separated from historical facts.
- Input/evidence digests and the model binding for stage replay identity.

Stage roles may receive different instructions and evidence detail. They must
not receive inconsistent reference identities or silently lose admitted history.
UI-only internal envelopes and private provider continuation do not become
public chat. Compatible private continuation stays private; incompatible
bindings receive normalized exchanges, not another provider's opaque state.

Retain full history without a last-N window or silent clipping. File bytes
remain outside graph state and are read through existing bounded access paths.
Oversized history causes a pre-dispatch `context_limit_exceeded` outcome that
preserves the message and session; it does not trigger trimming, provider
fallback or a new empty thread. Keep existing explicit per-tool content limits.

### 5.2 Citation contract

The context builder assigns stable typed citation tokens to scoped records,
for example artifact, operation, message and report references. The same catalog
renders the prompt and validates the response. Tokens are server-assigned
references, not permission grants.

Metadata-only visibility is labeled as such: citing a chart's existence is
not proof its axis label or pixels were inspected. Claims about bytes require
an authorized read/inspection and its committed evidence. A model may propose
which accessible file to read; the server resolves and authorizes that request.

Unknown, malformed, stale or foreign tokens fail explicitly. Capability names
are not evidence IDs. Do not accept arbitrary UUID strings or all earlier
artifacts merely to make validation succeed. Recheck current access and bytes
at each read or execution boundary; unavailable bytes remain an explicit gap.

### 5.3 Interpretation and failure handling

Interpretation distinguishes an answer from retained evidence, needed
clarification, executable work and a genuine blocker.

- An informational answer creates no dummy task or empty executable plan.
- A data query requiring computation or a read may become a bounded task; it
  must not invent the result from a filename or prior success statement.
- Use bounded correction for invalid model envelopes. The correction identifies
  the failed rule and available tokens without exposing credentials.
- If interpretation remains invalid, publish a truthful interpretation/evidence
  failure with no tool dispatch. Do not substitute `classification="task"`.
- A planning-stage failure explains its actual category; it does not always
  advise enabling capabilities when the failure was a citation/shape problem.
- A partially executed task retains its results and task status even if the
  delivery run successfully publishes that explanation.

## 6. One executable plan, input authority and verification

### 6.1 Canonical plan

Replace the incompatible executable `TaskPlan` and criteria-only `TaskPlanV2`
split with one current strict contract. It contains:

- Task identity, immutable revision and canonical digest.
- Goal, concise summary and constraints.
- Ordered stable step IDs and dependency references.
- Step intent, admitted capability identity and sandbox profile when needed.
- Exact input-binding references and declared output aliases.
- Typed completion criteria supported by the existing verifier.

The model drafts intents, allowed capability/profile selections, output aliases
and criteria. The backend rebuilds references against the current admitted
snapshot. The model cannot mint a final task identity, digest, operation,
artifact, permission or verification result.

Future output criteria can name declared aliases; verification resolves them
to the step's committed outputs. Never require the model to invent UUIDs for
outputs that do not yet exist. Unsupported criteria stay unsupported/unverified.

The durable writer and every reader consume this same contract. Public
summaries are projections of it, not a second plan accepted by a different
validator. Approval binds the same revision/digest that dispatch and verification
use. Revisions preserve step identities already referenced by execution history.

### 6.2 Earlier-artifact use

A new deliverable creates a new task linked to earlier context as needed.
An explicit authorized continuation can retain the unresolved task; ordinary
guidance cannot consume a grant or reopen a terminal run.

A consumer task discovers and reads earlier files through maintained workspace
doors. Before execution it records exact artifact identity, digest, producer,
consumer task/step/plan and the reason for use. At dispatch, current scope,
readiness, bytes and policy are checked again.

Filename visibility is neither an input binding nor executable-source authority.
Cross-task data reuse does not copy decisions, credentials, approvals or usage.
Wrong digest, unavailable bytes and cross-user/project/session references
refuse before dispatch.

### 6.3 Verification and bounded repair

Keep maintained client/gateway publication and backend byte/provenance checks.
Retain Python source versions, structured exit/error diagnostics and report
identities on both success and failure. Diagnostics remain bounded and redacted;
missing redaction cannot expose raw output.

Task progression requires actual output inspection and supported goal criteria.
A successful process, image existence or model claim is not sufficient.
Persist satisfaction verdicts with concise rationale and evidence references.
Wrong or unreadable outputs cannot become verified inputs for dependent work.

Known repairable failures obtain a fresh evidence-bound diagnosis and corrected
source for the same logical step. Preserve the configured default total of
three attempts per cycle, the independent episode/task ceilings and no-progress
early stop. Two distinct source versions producing the same normalized failure
must exercise early stop without requiring byte-identical source reuse.

No automatic fourth attempt, source mint or paid escalation after exhaustion.
Uncertain dispatch uses the maintained quiescence-backed recovery decision,
not automatic repair. This spec does not authorize a new byte-identical source
reuse mechanism or broader limits.

## 7. Waits, successors, accounting and replay

User approval and continuation use existing typed authenticated command doors,
with task/session/request/revision/digest binding. A conversational "yes" is
not a continuation grant. Prepare the request durably before interruption.
The wait node performs no model/tool work before its interrupt.

Preserve existing allowance defaults, lifetime usage and reservation settlement.
Active execution time excludes durable waits. Stale, duplicate, expired or
wrong-actor commands grant no extra work. Successor admission allocates at most
one bounded run, preserves task/step/source history and leaves the origin
terminal.

All generation and execution stages reconcile committed effects using
session/epoch/run/purpose/step/attempt plus input, evidence and model binding.
An assessment that merely parses is not evidence that it belongs to the
current stage.

Before repeating work after a crash:

1. Validate current ownership, session epoch and accepted checkpoint lineage.
2. Reconcile committed model stages, operations and publication deltas.
3. Reuse committed results under their exact identities.
4. Mark genuinely unsettled dispatch uncertain; do not replay it automatically.
5. Materialize a final response and event/outbox intent once.

Real broker qualification must run maintained worker scheduling and delivery/
acknowledgement paths, including successor handling and lease-expiry recovery.
A fixture worker with manual ACK is not a substitute. Lane cleanup must follow
recorded ownership on success and failure, including failed connection setup.

## 8. API/browser behavior and lifecycle

The API exposes coherent session, task, run, plan, operation and report
projections. Streaming and snapshot reload agree on partial/verified/blocked
status, decisions, source versions, errors and retained artifacts.

The browser can continue the same newly created conversation after reload.
Retrying a lost decision acknowledgement reuses the command identity and cannot
allocate another successor or grant. Stale or overlapping reads cannot erase
newer evidence or falsely clear unresolved refresh work. Retained refresh debt
has truthful copy and an available bounded recovery path; it must not promise
automatic convergence without a scheduler that actually performs it.

Render untrusted text inertly. Exclude provider-private payloads, credentials
and internal planning envelopes from public messages and diagnostic renders.

For **new v6 sessions**, retention cannot delete required checkpoint lineage,
messages, transcript/tool evidence or artifact bytes after a terminal run.
Archive suspends execution without losing context. Restore validation must
block inconsistent sessions through the actual admission door. Explicit
conversation deletion remains an operator action, not part of qualification.

## 9. New-conversation cutover and removal boundary

Record explicit v6 eligibility when a new conversation is created under the
new admission path; do not infer eligibility because an old conversation lacks
a session. Admission creates exactly one session and its initial frontier.
Eligibility also identifies this runtime/state generation: an older experimental
graph-6 session is not automatically compatible just because its graph number
is also 6. Never load an old checkpoint into the rewritten state schema.

Old conversations are outside the rewrite's execution boundary:

- No automatic bootstrap, session creation, checkpoint conversion, task upgrade,
  data deletion or background mutation for them.
- Attempts to execute an old conversation receive a clear unavailable-for-this-
  runtime response without scheduling work or modifying the conversation.
- Existing history/artifact reads may remain through generic read paths; they
  do not require a v5 execution engine or become acceptance of legacy support.
- Recovery/queue/retention background scans must not claim, finalize, rewrite
  or purge old records. Test the exclusion, including old nonterminal jobs.

After verification, remove the superseded agent factories, runtime bridge,
v5-only plan validation paths, fallback routing and compatibility-only tests.
Do not delete shared gateway/tool services, durable rows, or historical evidence
documents as part of this removal.

Schema changes may establish the canonical v6 contract and new-conversation
eligibility. They must leave old records unchanged, use new migrations rather
than edit applied revisions, and run first only in owned test schemas. This is
data preservation, not a promise to execute old formats.

The operator rollout gate remains closed until explicitly authorized. When it
is closed, new agent admission blocks; it must not silently fall back to v5.
No implementation unit may enable the running dev stack as a side effect.

## 10. Acceptance properties

Every row is mandatory for the claimed v6 continuity qualification. The
subplan must assign an implementer unit, evidence command and independent
review gate to each row.

| ID | Required proof |
| --- | --- |
| C01 | Fresh conversation creation and HTTP submission select v6, one session and one persistent thread; no v5 graph or hidden in-memory task bridge is invoked. |
| C02 | Full admitted history and normalized tool exchanges, pairing and provenance survive END, subsequent messages and a worker restart; later queued input remains excluded until admitted. |
| C03 | Earlier CSV/chart refs shown to interpretation/planning validate through the same catalog; unknown/foreign refs and capability-name citations refuse. |
| C04 | An axis explanation supported by inspected retained evidence answers without a dummy plan; invalid interpretation ends truthfully with zero tool dispatch. Missing axis evidence is inspected or reported missing, not invented. |
| C05 | A top-five data query obtains the earlier CSV through maintained access, computes the ranking and publishes independently checked results without re-upload or unneeded re-download. |
| C06 | The real planner writes the canonical plan, approval binds it, dispatch executes it and v6 verification reads it without `plan_invalid`; no task/plan/verdict seed bypasses the path. |
| C07 | A chart task executes, inspects actual outputs, records satisfied criteria and reaches its own verified END; restart then a style/data follow-up consumes the exact earlier file in a new task. |
| C08 | Real maintained Python client/gateway flow retains a KeyError, fresh diagnosis, corrected source and verified output on the same logical step; wrong-result/zero-exit variants stay unverified. |
| C09 | Three-attempt default, no-progress early stop, exhausted allowance and no-inference escalation are reached with exact dispatch/generation/source counts and no widened hidden fixture limits. |
| C10 | Bound approval/clarification/repair waits survive process death and browser absence; typed prose, duplicate/stale/expired/wrong-actor commands grant nothing. |
| C11 | A bound continuation after episode termination creates one successor, retains task usage/source history and never reopens the origin; accounting is settled once. |
| C12 | Barrier-controlled crash/replay at paid stage, operation, checkpoint and final publication boundaries produces no duplicate committed effects; uncertainty dispatch count stays unchanged. |
| C13 | Real PostgreSQL process competition and stale lease/epoch/cancel/archive cases preserve one accepted checkpoint lineage, including pending writes. |
| C14 | Real JetStream maintained worker/delivery/ACK, failure handoff and lease-expiry recovery preserve once-only effects; cleanup affects only recorded lane-owned resources. |
| C15 | Mounted browser journeys compare stream state with reload snapshots and cover decision retry identity, overlapping reads, refresh recovery and hostile diagnostic text. |
| C16 | New-session retention/archive/restore preserves required history, checkpoint and artifact bytes; inconsistent restore blocks actual execution. |
| C17 | Full-context overflow blocks before dispatch while preserving input; secrets/private continuation do not cross incompatible bindings, logs, child environments or public render paths. |
| C18 | Old conversations, jobs, checkpoints and artifacts remain unchanged across admission refusal, worker scans, new-schema initialization and retention tests. |
| C19 | Superseded agent execution paths and compatibility-only adapters are absent from maintained dispatch; replacement safety tests cover every intentionally retired test family. |
| C20 | Isolated actual OpenSandbox plus browser journey passes with static model transport, owned PostgreSQL schemas and lane broker; missing selected prerequisites fail before work, never silently skip or fall back live. |

### 10.1 Connected qualification scenario

Use a small deterministic wages CSV whose expected ranking and chart checks
are independently calculable. Start a **new** conversation through the real
HTTP/UI path:

1. Discuss the request, clarify a missing choice and confirm an exact plan
   where the mode requires it.
2. Produce a real chart; in a repair variant first produce a real Python error,
   then correct the source and verify actual data and image outputs.
3. Let the graph reach END through its own verified completion path.
4. Restart the worker, reload the browser and compare retained state.
5. Ask for the top five cities from the same data. Read/compute from the exact
   stored CSV; do not depend on a live public URL.
6. Ask what the X axis represents. Use retained inspection evidence or inspect
   the referenced chart; do not force a fake executable plan.
7. Ask for a chart style change using the same data. Stage the exact earlier
   artifact with fresh task authority and verify the new output.
8. Exercise a separate exhausted/uncertain variant and its authenticated
   continuation without automatic replay.

Assertions inspect the model requests, citations, committed plans/attempts,
artifact bytes/digests, verdicts, response identities and browser snapshots.
Different task IDs share context, not execution permissions.

Fixtures may replace model SDK transport and external data transport. They
must not replace admission, worker, graph routing, plan writer, gateway,
publication or verification with seeded success. Component tests may seed
setup, but cannot count as this connected acceptance.

## 11. Qualification safety, test transitions and completion

### 11.1 Resource and model boundaries

- No model call, service start, production migration or activation is authorized
  by writing or approving this spec. Selected service execution needs its own
  permission and prerequisite checks.
- All automated PostgreSQL connections use the existing `openship_test` DB and
  owned `planning_v2_test_<32 hex>` schemas through the maintained scope helper.
  Never point tests at manual-QA `openship` or create/drop databases.
- Sandbox/process/browser qualification uses isolated lane-owned artifacts,
  credentials, ports, users and processes, never the user's dev conversation.
- Static model transport must fail closed if its script cannot answer; poison
  live SDK construction and assert zero live-model factory calls.
- Do not print credentials or retain unredacted model/provider payloads. Reuse
  existing secrecy/render checks and qualify their failure paths.

### 11.2 Test-suite transition

The current reference measurements are API `2,890 passed / 29 skipped / 0
failed` and web `46 files / 506 tests`, with the separately recorded
seven-module PG result `1 failed / 52 passed`. These are baseline evidence,
not proof that this spec is implemented.

Until execution is approved, none of those tests or measurements changes.
During the authorized rewrite:

- Keep unaffected suites green. Preserve baseline results and test names in
  the ledger rather than silently relabeling a new selection as the old lane.
- Replace compatibility-only tests deliberately, with a retirement-to-current-
  behavior mapping reviewed before removal. Raw pass counts alone cannot judge
  correctness when obsolete paths are intentionally removed.
- Add regressions for the real citation mismatch and the canonical-plan failure
  before changing the corresponding code. The maintained PG worker regression
  must pass through the corrected product path, never by xfail/deselection.
- The required test launcher/hook must actually select and run its v6 tests.
  Resolve the recorded exit-5 selection defect before treating that gate as
  passed; equivalent manual checks cannot silently erase its governance record.
- Use `pnpm test:run`, not a piped watch-mode `pnpm test`, for web measurements.
- Service cases assert reached barriers and actual ownership; sleeps, final
  row counts and broad accepted-error sets are not substitutes.

### 11.3 Completion rule

The implementation subplan must preserve the separation between:

1. **Implemented:** product behavior and replacement tests exist.
2. **Continuity qualified:** C01-C20 have observed evidence at their required
   levels, including real PG/broker/sandbox and mounted browser.
3. **Live accepted/activated:** separately authorized real-provider qualification,
   user acceptance and explicit operator enablement.

Missing required connected/service evidence blocks continuity qualification.
It cannot be closed by a narrower unit verdict or deferred to a cosmetic
follow-up. A unit may land verified partial progress, but its outstanding
criteria and owner remain open in the active subplan.

Do not rewrite previous results as if they had passed. The subplan must account
for prior Task 19 blockers: canonical-plan verification, complete context,
no-progress evidence, lifecycle/hygiene, maintained-worker broker recovery and
actual sandbox/browser journeys. Unrelated historical residuals remain visible
but are not silently absorbed or marked fixed.

## 12. Design self-review and next gate

- One v6 runtime replaces the split orchestration; no compatibility bridge or
  old-conversation import is an acceptance dependency.
- Data preservation is explicit despite the absence of execution compatibility.
- Context visibility, usable evidence and execution authority are separate.
- Ordinary answers do not require plans; unsupported claims do require evidence
  or an honest gap.
- Canonical plan identity reaches the writer, executor, verifier and UI.
- Connected success, failures, waits, recovery and service/browser evidence are
  mandatory, with no seeded-result substitute.
- No live calls, data cleanup, deployment or implementation is authorized yet.

**Next gate:** user review of this written spec. Once approved, prepare the
dependency-ordered implementation subplan, including file-level ownership,
RED/GREEN cases, test retirement mapping, schema/removal boundaries, service
permissions and acceptance evidence. Implementation starts only after that
subplan is reviewed and its execution method selected.
