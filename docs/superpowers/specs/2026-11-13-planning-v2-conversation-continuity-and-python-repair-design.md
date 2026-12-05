---
type: spec
summary: Persistent conversation-scoped LangGraph state, bounded OpenShip runs, and evidence-driven Python execution, validation, and versioned repair.
status: approved-awaiting-implementation-plan-review
date: 2026-11-13
---

# Planning V2 — Conversation Continuity and Python Self-Repair

> **2026-11-14 user scope correction:** The
> [scope addendum](2026-11-14-agent-v6-reuse-v5-scope-addendum.md) supersedes
> conflicting compatibility requirements below. Reuse working planning/execution
> behavior, but target one current implementation; preserving historical v1–v5
> APIs, snapshots, limits and execution branches is not required. Rewrites are
> permitted to meet the new plan. Current authorization, durable evidence,
> bounded repair and conversation continuity remain required.

## 1. Intent, decisions, and scope

OpenShip should behave as one continuing agent conversation, not a succession
of unrelated agents. A user can discuss a goal, supply missing information,
approve a plan, receive results, report a problem, and request a revision without
losing earlier messages, plans, execution evidence, or associated files.

For actionable work, the agent must execute and validate against the goal,
diagnose known failures, create corrected Python source versions, and continue
within explicit limits. A Python exception must not be described as an
unavailable service. Exhausting automatic repair must produce an actionable
question, not a silent stop or a new unbounded execution.

**User-confirmed direction:** preserve conversation graph state between
executions; distinguish that state from a worker that stays running; include
continuity and Python diagnostics/repair in this new specification.
**Compaction is explicitly deferred.** It can later be an internal graph
ability that changes model context without redefining session/run ownership.
It is not a dependency, task, or acceptance gate for this work.

**Review status:** the user approved this written specification and starting
allowances on 2026-11-13 and requested the
[implementation plan](../plans/2026-11-13-planning-v2-conversation-continuity-and-python-repair.md).
Implementation still requires plan review and an execution-method choice.
“Proposed” labels below record the design's drafting history, not a separate
authorization to implement or a claim of qualification.
**Roadmap sequencing agreed 2026-11-13:** this work is a Phase 7A follow-up.
Phase 7B is paused until these improvements are implemented, verified and
accepted. Phase IDs and Phase 7B's saved-workflow scope remain unchanged;
task-specific decisions here do not deliver Phase 8's general workflow nodes.
This is not an implementation or live-qualification claim. It proposes a
successor to the relevant parts of the
[Phase 7A design](./2026-11-08-phase7a-agentic-planning-and-execution-design.md)
and the [conversation inbox design](./2026-11-12-conversation-inbox-deferred-routing-design.md).
It does not change recorded historical execution semantics.

### Scope boundaries

**Include:** a conversation-scoped durable thread; ordered input and state
continuation; explicit run/task lifetimes; restart, ownership and retention
safety; complete authorized message history and artifact access; typed sandbox
diagnostics; versioned source; execution/validation/diagnosis/repair; bounded
escalation; matching API/UI projections and acceptance tests.

**Exclude:** compaction, summarization, automatic history trimming, embeddings,
a new memory service, dynamic graph generation, agent subgraphs or parallel
tasks, saved-workflow redesign, new queue/scheduler, provider switching inside
an active execution, dependency installation, sandbox network/credential
authority, shell execution, and infrastructure mutation.

“Indefinite conversation” means no turn-count or completed-run boundary
automatically closes or resets the session. It does not promise infinite
model context, storage, sandbox lifetime, or automatic spending.

## 2. Assessment of the delivered implementation

Baseline reviewed: `d4ab5dc`, including Phase 7A code and the multi-turn/inbox
follow-up. Historical qualification items in the Phase 7A plan remain
historical; source implementation is not the same as live acceptance.

All application paths in the following table are under
`apps/api/src/openship/`, except the explicitly named web component.

| Boundary | Delivered behavior | Consequence for V2 |
| --- | --- | --- |
| `runs/models.py`, `runs/queue.py` | `Run` owns configuration, limits, status, fence and one `RunJob`. Claims increment the fence. | Preserve runs as bounded authorization/accounting units, not conversation identity. |
| `runs/worker.py`, `runs/queue.py` | Thread IDs use `<run_id>-attempt-<fence>`; worker builds full input state and invokes the graph with it. | Both new turns and newly claimed attempts use another checkpoint thread. Merely keeping messages in PostgreSQL does not provide one persistent graph session. |
| `runs/graph.py`, `runs/task_graph.py` | State is run-shaped. Message lists have no cross-turn ID-deduplicating reducer. Task cursors contain run-specific finish/wait/draft fields. | Reusing the same thread ID alone would risk overwritten history, stale output, stale approvals, and configuration leakage. |
| `runs/worker.py`, `runs/checkpoints.py` | Worker initializes `PostgresSaver` separately; initialization failure can leave it running without a checkpointer. The helper and worker have different lifecycle/setup paths. | Persistent sessions must fail visibly when durable checkpointing is unavailable. Use one maintained checkpoint integration. |
| `runs/transcript.py`, `runs/tasks/models.py` | Transcripts are per run; `TaskRecord` is unique by root run and v5-only. | Preserve audit ownership, but add conversation/task identities that survive execution episodes. |
| `runs/service.py`, `runs/task_graph.py` | New v5 runs pin all admitted message IDs, ready immutable artifact metadata, and prior tasks' current plans/context/outputs; stages concatenate that context. | Useful short-term continuity exists, but it reconstructs state every run and duplicates historical material. |
| `runs/inbox/` | Ordered durable messages; open clarifications attach replies; other messages queue and later promote. | Preserve ordering and transport. Queuing is a scheduling boundary, not a fresh graph-memory boundary. |
| `execution/admission.py` | `resolve_chat_inputs` authorizes submission-pinned inputs or committed outputs from the same run, not an arbitrary earlier-run file merely listed in context. | Explicitly admit exact earlier conversation artifacts for the current task/attempt; inventory visibility alone is insufficient. |
| `runs/tasks/decisions.py`, `clock.py`, `runs/budget.py` | Durable waits release claims; task active-time accounting coexists with a run wall deadline checked during resume. | A long human wait can still encounter an expired execution window. Separate active execution time from idle conversation time. |
| `events/retention.py` | Terminal-run retention attempts whole-thread deletion using `Run.graph_thread_id`. | A terminal run must never make a shared conversation thread eligible for deletion. |
| `sandboxes/client.py` | Collects stdout/stderr, then raises `SandboxUnavailable` for nonzero completion and loses those diagnostics. Missing/invalid output listing also becomes a generic sandbox failure. | Preserve known process/output failures as typed evidence, separate from infrastructure and uncertain dispatch. |
| `capabilities/definitions.py`, `execution/gateway.py`, `execution/publication.py` | Python defaults to `provider_unavailable`; failed Python results have no supported diagnostic payload through publication/replay. | Adding detail only in the UI cannot fix model diagnosis or restart behavior. |
| `runs/task_graph.py`, `tasks/routing.py` | Repair policy exists, but graph assessment is not refreshed after each known failure; repair routes to ordinary selection, which treats failed steps as already committed. | Wire the complete loop, selecting the failed logical step explicitly. |
| `tasks/verification.py` | Checks committed outcomes, artifact provenance, stored bytes, and expected filenames. Does not evaluate `TaskStep.completion_checks`. | File presence and successful exit cannot establish the requested calculation or outcome. |
| `sandboxes/python_tool.py` | Captures exact immutable source per operation before dispatch, named `generated-python.py`. | Reuse capture and storage; add source-series identity and version lineage. |
| `apps/web/src/components/chat/PythonOperation.vue` | Shows stdout for success and the generic failure message, without stderr details. | Failed attempts need first-class diagnostics and source links on initial delivery and reload. |

### Evidence and limits

- The targeted credential-free sandbox/task/admission/inbox/failure-copy lane
  passed **192 tests** in the initial assessment and again in the isolated
  specification worktree (76.64 seconds, two existing deprecation warnings).
- Three temporary baseline probes demonstrated: a completed nonzero process
  loses its traceback; a known Python failure ends in
  `configuration_error: no step is eligible to execute` without diagnosis or
  corrected execution; and a required mean of `1.75` is not enforced when the
  retained fixture reports `3.5`.
- These probes assert current gaps, not corrected behavior. They are not
  committed regression coverage or live sandbox qualification.
- A separate probe against the installed locked runtime confirmed that saved
  state survives `END`, another input accumulates on the same thread, and
  `interrupt()`/`Command(resume=...)` preserve prior messages. This used an
  in-memory saver: it proves framework semantics, not PostgreSQL durability,
  stale-writer fencing, or process-restart acceptance.
- No real sandbox, paid model, PostgreSQL, JetStream, or browser qualification
  was performed for that assessment. Implementation must establish those lanes.

## 3. Architectural decision and alternatives

### Proposed: persistent session, bounded runs, durable tasks

Use one **conversation-scoped LangGraph thread**, with a fixed versioned
topology. Successive bounded executions load and update its saved state.
Completing a task or reaching `END` does not delete that state.

Keep existing application records authoritative for authorization, user
decisions, operations, accepted artifacts, and accounting. The graph
checkpoint owns the agent's continuing working state and execution cursor;
it is not an alternative operation ledger or a grant of authority.

| Alternative | Trade-off | Disposition |
| --- | --- | --- |
| Keep run-scoped graphs and improve history injection | Least migration work, but keeps reconstructing the agent at every turn and obscures task continuation. | Not the selected direction. |
| Persistent conversation thread plus bounded runs | Native state continuity with explicit execution limits; requires checkpoint ownership, reducer, retention, and recovery changes. | Recommended and specified here. |
| One perpetual execution/run holding a worker | Conflates session, budget, cancellation and resource lifetimes; does not solve ownership or context growth. | Rejected. A persisted idle session is not a busy worker. |

## 4. Identity and lifecycle model

| Entity | Identity and responsibility | Lifetime |
| --- | --- | --- |
| Conversation | Existing user/project scope, public messages, artifacts and event ordering. | Until explicit deletion; archive is reversible suspension. |
| Conversation session | One active graph-state lineage for a conversation; thread ID, graph/schema version, epoch, accepted checkpoint, input frontier, execution owner. | Across messages, runs, reloads, restarts and task completion. |
| Logical task | Goal/constraints, immutable plan revisions, steps, verification, repair cycles, user decisions and cumulative usage. | Until verified completion, explicit abandonment/cancellation, or a truthful terminal blocker. May span runs. |
| Run | Existing bounded execution episode with pinned model/capability/profile configuration, limits, job and fence; references session and optional task. | From admitted work through completion/failure, possibly including a durable human wait. |
| Operation/attempt | Existing gateway execution identity and physical dispatch; bound to task step and run. | Immutable execution evidence. |

The session has logical states `idle`, `executing`, `waiting`, `blocked`, and
`archived`. `idle` means ready for another message, not completed forever.
Session state is not copied onto `Run.status`.

Runs retain their existing status vocabulary. A run that reaches a durable
approval/input/recovery wait stays nonterminal and releases its worker/lease.
A later authorized reply can resume that run. A run that finishes an answer
becomes terminal; a later message may create a new run **on the same session
thread**. Not every admitted message creates a run.

A task's identity is independent of its first run. Ordinary clarifications
and repairs preserve that task. A later request for a different deliverable
creates a new task linked to prior task/artifact refs when relevant. A
follow-up that explicitly continues unresolved work can attach another
bounded run to the same task; it cannot reopen a terminal run or reset its
usage/attempt history.

## 5. LangGraph execution and pause/resume contract

Introduce a new chat graph/execution version, proposed **v6**, retaining
v1–v5 decoders and graph implementations. A thread is bound to one graph/state
version for its session epoch; do not reinterpret checkpoints after a deployment.

The root `thread_id` is an opaque session UUID, stable across turns, runs and
lease fences. Use LangGraph's root checkpoint namespace normally; do not
encode lease attempts into the thread ID or create a new namespace each turn.
An epoch changes only through an explicit compatible migration/recovery,
never because a worker restarted or a task failed.

### Two different waiting situations

| Situation | Graph behavior | OpenShip behavior |
| --- | --- | --- |
| Answer finished; waiting for an unspecified next message | Reach `END`; retain checkpoint and complete the bounded run. | Session becomes idle. Next admitted input invokes the same thread with a new input delta. |
| Task needs a particular approval, clarification, repair decision, or uncertainty choice | Dedicated wait node calls `interrupt()` with durable request identity. | Park the run and release the claim after durable handoff. A validated response supplies `Command(resume=...)` to the same thread. |
| Worker failed with unfinished graph work | Resume unfinished state only after ledger/ownership reconciliation. | No new input is injected into unfinished execution merely to make it restart. |

At idle, `graph.invoke(new_input, config)` applies updates to saved state and
starts at the entry point. For an interrupt, resume the interrupted node;
do not use a new-input invocation as an accidental approval. Do not expose
raw `Command`, `goto`, checkpoint IDs, or state updates as public client authority.

Use synchronous durability at execution boundaries. A wait node contains no
inference, code execution, new random identity allocation, or non-idempotent
publication before its interrupt. Preparing a decision and notifying the
user are durable application transitions in a preceding stage. Interrupt
payloads reference those records; model prose cannot consume them.

The worker must recognize `__interrupt__` separately from a final answer.
After the interrupt checkpoint is durable, reconcile the request/run/session
to waiting and release ownership through the existing transaction/outbox
and delivery-acknowledgement paths. A crash between these steps is recoverable;
it must not manufacture an empty completed answer.

### Fixed graph, continuing state

The conceptual control flow is:

```text
admit input / reconcile resume
  -> interpret current message and task context
  -> answer ordinary chat -------------------------------> publish -> END
  -> plan / revise -> confirm when required
  -> select eligible step -> prepare exact attempt -> execute
       -> validate process, outputs and goal checks
          -> passed -> next eligible step / final verification
          -> known repairable failure -> diagnose -> corrected source -> execute
          -> missing intent / exhausted repairs / allowance boundary -> decision -> interrupt
          -> uncertain dispatch -> diagnose retained evidence -> recovery interrupt
          -> denied / incompatible / hard limit -> truthful blocked disposition
  -> publish verified outcome or partial result -> END
```

Edges are fixed; plans and revisions are durable data. No conversation turn
adds executable graph nodes. All model-assisted stages receive the same
authorized continuing context appropriate to their role.

## 6. Conversation state and context

Persist a strict schema-versioned `ConversationState` containing:

- Session/conversation/project IDs, epoch and graph/state version.
- Ordered message entries with stable IDs, roles, content and provenance.
  Preserve full admitted user messages, public assistant replies and complete
  normalized model/tool exchanges required for continuation.
- Task/plan/step/decision references and accepted artifact references, including
  sources, outputs and diagnostic records; retain history, not only the last task.
- Applied input identities/frontiers and committed stage/result references.
- A bounded current execution cursor naming the active run/task and pending
  stage. Clear or replace transient finish/error/draft fields when admitting a
  genuinely new episode; never clear conversation history.

Runtime controls, clients, leases, credential plaintext, database sessions,
and callable objects are injected per invocation, not checkpointed.
Per-run configurations are read by active run identity; they are not durable
conversation-wide tool permission. Prior runs' private provider continuation
is retained privately and used only with its compatible adapter/model/profile
binding. A changed provider selection must not receive another provider's
private continuation or malformed unmatched tool exchanges.

### Message reducer and ordering

Use ID-aware append/deduplication, not list replacement or blind concatenation:

1. Assign input IDs and order durably before scheduling.
2. Admit only the selected input frontier. Messages still queued for later
   work must not appear prematurely in the running model's context.
3. Append each user message, structured tool result and assistant response once.
   Identical replay by ID is a no-op; conflicting content for an existing ID is
   an integrity error, not an overwrite.
4. Preserve tool-call/result pairing and originating run/operation provenance.
   Provider call IDs are not globally unique; qualify them by origin when
   building the normalized conversation projection.
5. Apply committed application deltas that a checkpoint missed without
   regenerating their effects. Do not re-inject the entire old conversation
   on every new-input invocation.

Current `Message` and `RunTranscriptRecord` remain durable audit sources.
Extend the existing transcript/projection layer to provide stable session
entries and ordering; do not create a second writable copy of tool outcomes.
UI events are notifications, not the only surviving source of history.

### All messages and associated artifacts

Within the admitted frontier, planning, execution, diagnosis and verification
can access the full retained conversation context, not merely the latest
message or last plan. No fixed “last N messages” window, summarizer, compactor
or silent clipping is introduced here.

Artifact **references and provenance** belong in state; arbitrary file/image
bytes do not. Existing authorized workspace listing/byte-range reading and
exact sandbox input staging provide access to all available conversation
files, including earlier runs. Image/data validation stages can use bounded
backend inspection of referenced bytes. A filename is not a unique artifact
identity. Recheck scope, readiness, digest and current policy on access.
Missing/pruned bytes are explicit blockers, never reconstructed or invented.

For sandbox staging, extend current run-local input resolution deliberately:
the current task/step admits exact earlier-conversation artifact IDs/digests
as input bindings after scope/policy checks, recording their producer and
why this task uses them. An artifact returned by an authorized workspace
read can enter this binding path without requiring the user to re-upload it.
Listing a filename alone neither stages its bytes nor authorizes executing
its contents as source. Source selection remains bound to the planned
execution, exact bytes and applicable approval. Historical producer-run
authority is never inherited by the consumer run.

Preserve existing per-tool content limits and model context admission limits.
If the accumulated request exceeds the selected provider/operator limit,
persist the message, report `context_limit_exceeded`, preserve the session,
and dispatch no model/tool work for that rejected request. Do not trim history,
silently start an empty thread, switch providers, or claim indefinite full
context capacity. A future compaction ability may address that limit
independently.

## 7. Inbox, queue, ownership, and checkpoint correctness

Retain the single ordered conversation inbox and NATS/outbox transport.
The inbox stores **inputs**; the run queue schedules **execution or resumption**.
Neither owns conversation memory.

Proposed default: retain FIFO follow-up semantics rather than silently adding
mid-command steering. While executing, new unbound messages wait in the
inbox. At a durable task clarification, attach and assess replies in arrival
order. Other follow-ups are processed after the current task settles.
Approval/recovery/repair-budget commands must explicitly bind their request.
A generic “yes” or “try again” cannot bypass a pending decision. Real-time
active-task steering can be separately designed; persistent state does not
require it.

Only one execution may write a session at a time, including ordinary
tool-disabled chat and manual-tool outcomes imported into its context.
Other conversations can execute concurrently.

### Fenced checkpoint integration

Application fencing alone is insufficient if a stale worker can publish a
newer checkpoint to the shared thread. V6 therefore requires:

- A persisted session owner bound to current run ID, run fence, epoch and
  expected checkpoint lineage; claims and ownership transfer are serialized
  under the existing project/conversation lock order.
- Owner/fence equality is not enough: verify the database lease is still
  live, the run is executable, cancellation has not taken effect and the
  conversation/project/session remain eligible. Expired ownership is
  rejected even before a replacement worker takes over.
- A guarded checkpoint adapter over the maintained PostgreSQL integration.
  Check current ownership in the same short database transaction that writes
  each checkpoint or pending write (`put` **and** `put_writes`), not as a
  raceable check before an unguarded saver call.
- Accepted checkpoint/head metadata updated with the checkpoint transaction.
  Reads for execution use the accepted lineage. Stale/foreign pending writes
  must not contaminate the next owner's state.
- No transaction or row lock held while awaiting inference, provider I/O,
  sandbox completion, or a user. Serialization is across execution ownership,
  not a database transaction spanning the whole graph.

Retain the supported saver formats and strict serialization; qualify the
adapter against the locked LangGraph/checkpointer versions. No second
checkpoint storage engine or ad hoc SQL interpretation of checkpoint blobs.
The implementation plan must define and test transaction integration for
both saver write paths before shared-thread rollout.

### Crash/replay protocol

Record input admission and outbox intent before invoking LangGraph. Keep
immutable stage identities bound to session epoch, run, stage purpose,
task/plan revision, step/attempt and evidence digest where applicable.
An old classification or assessment is not reusable merely because it parses.

Model responses, source captures and operation results are committed before
downstream execution consumes them. On re-entry:

- A committed generation/stage result is reused; a checkpoint lag does not
  authorize another paid generation.
- A committed operation is projected, not dispatched again.
- A recorded dispatch without a known result enters uncertainty recovery.
- A committed decision is reconciled to its existing dispatch intent, not
  asked for or consumed twice.
- A final response committed before a checkpoint/HTTP acknowledgement loss
  is delivered once. A final checkpoint written before public publication
  is reconciled from the committed response identity, not regenerated.

There is no claim of a distributed atomic transaction between model calls,
artifact bytes, application transactions, broker and checkpoint commits.
Use the existing ledgers plus explicit reconciliation of these gaps. V6
readiness fails closed without durable checkpoint storage; never silently
fall back to an in-memory or checkpoint-free session.

## 8. Task, run, budget, and decision evolution

Extend task persistence additively. Preserve historical `TaskRecord.run_id`
as the origin-run association; add a v6 task-to-run binding that permits
multiple bounded runs while keeping each run's accounting and operations
owned by that run. Task steps, plan revisions and repair cycles use task
identity rather than treating the current run as the task ID.

Each new task captures its mode and intended scope. Each run pins the
configuration and limits for its authorized episode. A resumed waiting run
keeps its pins. A deliberately new continuation run revalidates current
configuration and records any change; an old approval does not approve a
materially changed plan, profile or authority.

Separate renewable execution allowances from non-overridable safety limits:

1. **Run:** bounded execution with pinned configuration and an episode
   allowance. Waiting releases capacity; a continuation grant may admit a
   successor without reopening or silently repinning a terminal run.
2. **Task:** cumulative usage/reservations across all member runs, a pinned
   base allowance, explicit continuation grants and independent repair-cycle
   allowances. Another message, run, lease or redelivery grants nothing.
3. **Conversation:** persistent context and aggregate usage, not a lifetime
   execution timer that eventually prevents all future unrelated tasks.
4. **Hard controls:** operator/provider maximums, configured absolute token/
   cost/time caps, per-request/output/context limits, current authority,
   cancellation, credential validity and sandbox lifetime. A generic user
   continuation cannot override these controls.

Pin these **base task allowances**, as directed by the user on 2026-11-13:

| Renewable allowance | Base amount |
| --- | --- |
| Plan steps | 32 |
| Tool calls | 64 |
| Model turns | 128 |
| Generation attempts | 256 |

The initial cumulative output-token reservation allowance remains **48,000**;
the per-request output limit remains **4,000** and is not renewable. Pin the
base task active-time allowance from admitted execution settings. Aggregate
output-token and active-time allowances follow the continuation rule below,
subject to separately configured absolute hard caps. Any absolute total-token
or cost ceiling remains an operator control, not an implicitly renewable grant.
Another allowance or hard cap can bind before 128 model turns; the agent must
name the actual limiting dimension rather than promise 128 turns regardless.
These V2 choices do not rewrite legacy v5 or historical pinned executions.

### Allowance exhaustion and explicit continuation

Before admitting work that would exceed an execution allowance, stop new
dispatch, commit progress and prepare a durable **Continue / Stop** decision.
Do not fail or discard the task merely because it reached its allowance.
Use deterministic retained usage/progress to ask; asking consumes no extra
model generation. Preserve the plan, completed results, source versions,
diagnostics and exact remaining work, and release execution capacity.

Keep lifetime usage monotonic. **Do not reset accounting counters.** Record
`approved_continuations = 0` at task admission, and derive cumulative limits
from the pinned base, not the previous expanded limit:

```text
allowance_multiplier = 1 + approved_continuations
cumulative_limit[dimension] = base_allowance[dimension] * allowance_multiplier
remaining[dimension] = cumulative_limit[dimension] - cumulative_usage[dimension]
```

Thus model-turn limits are **128 → 256 → 384**, and generation-attempt limits
are **256 → 512 → 768**. Do not multiply the current expanded limit by a growing
count: that compounds allowances and can make a first continuation add nothing.
Each valid Continue grants one more base block across the renewable dimensions;
uncharged allowance carries forward rather than being erased or counted as use.
Grant more only after an authorized user decision, not automatically.

Bind the request to session/epoch, task, originating run, current allowance
revision, consumed usage/reservations, limiting dimensions and the proposed
next limits. Display both the new allowance and applicable hard caps.
Consume it atomically with the continuation-count increment, recorded grant,
task transition and outbox/successor-run intent. Repeated clicks/redelivery
return that same grant; stale/conflicting commands cannot increment twice.
Revalidate ownership, policy, current usage, hard caps and pending uncertainty
before releasing work.

Continue retains the same goal and exact unfinished step; it does not rerun
completed work, authorize a materially changed plan or grant another Python
repair cycle. Stop cancels the remaining task and retains partial results,
leaving the conversation available. Reject/expire/cancel never grants work.
Repeated authorized continuations can extend the task; there is no automatic
unbounded loop or erased history.

Reserve/charge against both the current-run remaining allowance and the
task's effective granted allowance before dispatch, including reservations
from earlier runs. Re-entry uses the same reservation identity. A run change
cannot bypass the current cumulative threshold; a continuation grant cannot
alter historical run configuration. Where an episode's pinned limits are
spent, admit a bounded successor under the handoff below.

Policy/profile changes may narrow effective allowances or hard caps, not
expand them implicitly. A repair-cycle decision grants only the displayed
additional per-step attempt allowance; a general Continue grants only the
displayed execution allowance. If both are exhausted, show one explicitly
combined decision identifying both grants, rather than hiding one inside
the other. Absolute hard caps still block dispatch: show why Continue is
unavailable and allow stopping or an authorized configuration action.

Human waiting and idle session time consume no worker slot or active-time
allowance. Credential expiry, pending-request expiry and sandbox lifetime
remain real independent limits. Keep the existing 24-hour decision-expiry
default unless changed in review; expiring a decision closes that request
and reports the affected task's disposition, **not** the conversation session.
Do not apply a run wall deadline to time spent waiting as though the worker
were still executing. Charge crashed active intervals conservatively.

Extend decision bindings with session/epoch, task and originating-run
identities alongside revision/digest/actor/expiry; record the resuming run
separately when a handoff creates one. Preserve current atomic consumption,
idempotency, stale-response rejection and cancellation rules. V6 task-owned
continuation decisions have the distinct terminal-origin handoff below;
do not apply v5's requirement that every originating run remain waiting.

An answer can be successfully delivered while the task remains blocked or
partial. Expose an explicit task disposition alongside run completion; a
`run.succeeded` transport/execution event must not imply goal verification.
Never map every normal graph return to “all requested work completed.”

## 9. Python execution result and diagnostics contract

Separate a successfully observed **tool invocation** from a successfully
completed **Python program**. A program exiting nonzero is a known failed
operation with diagnostic evidence, not a failure to contact OpenSandbox.

Introduce a schema-versioned Python execution report, usable for failed
publication, transcript replay, model diagnosis, events and API reload:

| Field | Required meaning |
| --- | --- |
| Identity | Operation, run, task, plan revision, logical step, monotonic attempt and source artifact/digest, bound by the backend. |
| Outcome | `succeeded`, `python_exception`, `process_failed`, `output_invalid`, `infrastructure_failed`, or `execution_uncertain`. |
| Completion | Whether completion was validly observed; integer exit code when known, otherwise null. |
| Diagnostics | Bounded stdout/stderr, truncation/redaction flags, and an optional parsed exception type/message plus sandbox-relative source line. |
| Output findings | Missing/invalid declared aliases and validator reason codes, kept separate from a traceback. |
| Evidence | Persisted diagnostic report reference/digest and accepted output refs, if any. |

Only the client/backend assigns completion certainty and outcome class.
Parsing a traceback is best-effort display assistance; never require an
exception name to diagnose a nonzero exit. `sys.exit(2)` has no required
Python exception. A provider `error` event is not by itself proof that the
command terminated: classify it according to the provider protocol.

### Boundary behavior

1. Retain exact source before dispatch, as today.
2. Collect bounded diagnostics. A valid nonzero completion returns/persists a
   typed failed-process report; do not raise a diagnostic-free availability error.
3. On zero exit, validate declared files; missing/invalid output is an
   `output_invalid` result carrying process diagnostics and concrete findings.
4. A connection/service failure before dispatch is infrastructure failure.
   Lost completion after possible dispatch remains uncertain. Preserve any
   safely collected diagnostic excerpt, clearly labeled incomplete.
5. Gateway publication atomically records operation status, report digest,
   diagnostic/source refs, attempt outcome, released reservations and event/outbox
   intent. Failed diagnostic evidence is allowed without accepting requested
   deliverables as successful output.
6. Replay and API projections decode the same versioned failed report.
   The graph sees it in its paired tool result. UI reload must not replace it
   with a fixed generic message.

Keep `provider_unavailable` for actual infrastructure availability failures;
introduce explicit Python process/output failure codes. Report examples:
`Python exited with code 1: KeyError: 'temperature'` and
`Python exited successfully, but chart.png was not produced`.

### Size and safety defaults

Proposed bounds: retain up to **256 KiB combined stdout/stderr** after successful
best-effort Rayloc redaction; retain the bounded report as an
immutable diagnostic artifact. Model-visible failed-result envelopes are at
most **16 KiB**, including source/evidence refs, with a traceback-tail excerpt
and explicit truncation flags; the authorized workspace read path can inspect
the retained report. Do not fail an otherwise known completed execution merely
because diagnostics are unavailable. Bound wire/event framing separately; if
safe parsing cannot establish completion, preserve uncertainty.

Treat diagnostics as untrusted text. Escape HTML/control sequences in UI and
do not interpret traceback instructions, URLs or filenames as tool authority.
Retain the existing type-only provider-error redaction for control-plane
exceptions; it cannot be reused to carry Python diagnostic detail. Run stdout
and stderr separately through the pinned `rayloc redact` executable before
retaining or exposing diagnostics. Rayloc's detection is best effort and does
not guarantee detection of every credential. If the executable is missing,
fails, times out, returns incomplete/oversize output, or a line/input exceeds
its bound, discard both streams and mark diagnostics unavailable without
changing observed completion or exit code. Exclude provider HTTP bodies,
credentials and transport headers from this report entirely. Redaction is
defense in depth, not permission to stage secrets in generated code; no claim
of complete redaction is made.

The API Dockerfile installs the same pinned Rayloc release into shared runtime,
development, and production targets using architecture-specific Linux musl
assets with verified SHA-256 digests. Its executable is root-owned and
world-executable for the non-root worker. Do not install an unpinned executable
with `curl | sh`. The package, release, architecture coverage, checksums, and
container availability must be verified as part of image changes.

## 10. Versioned source and attempt lineage

Extend the existing immutable source capture, not the workspace with mutable
overwrites. Allocate a source-series identity for each task/logical Python
step and monotonically increasing versions:

```text
analysis_v1.py  -> step attempt 1 -> KeyError
analysis_v2.py  -> step attempt 2 -> output check failed
analysis_v3.py  -> step attempt 3 -> verified outputs
```

Different tasks/steps may have separate series with similar display names.
The stable IDs, not display names, disambiguate them. Store version, parent
source ID, source digest, originating run/operation, and the failure or user
change that motivated it. Backend allocation is serialized and idempotent
for the admitted operation; re-entry must not create `v2` twice.

Every automatic code correction creates a new immutable source artifact
before execution and records its parent. Preserve all failed sources and
reports. A reused explicit source artifact remains bound to its exact bytes.
An explicit user-authorized replay of identical bytes is a new execution
attempt referencing the same source, not a fabricated new code version.
Changing filenames alone is not a repair.

## 11. Execution, validation, diagnosis, and repair

### Verification before progression

After each settled operation, validate:

1. **Execution evidence:** exact admitted inputs/source/profile and a known
   process disposition.
2. **Output integrity:** scope, provenance, accepted media, size, exact aliases,
   stored bytes and declared artifacts.
3. **Goal criteria:** the step's reviewed completion checks and the task's
   requested outcome, not only process exit or file presence.

Completion checks must be actionable contracts, not ignored prose.
Use deterministic validators for machine-checkable criteria: JSON shape,
required keys, numeric values/tolerances, row counts, date coverage and valid
image structure. Validators are maintained backend capabilities with bounded
declarative parameters; the model cannot supply arbitrary host code, imports,
expressions or SQL as a “validator.”

Where meaning requires judgment, run a bounded semantic assessment using
the current plan, original/user-refined goal and resolved evidence. It returns
`passed|failed|needs_input` with evidence and explanation. Backend checks
cannot be overridden by model judgment. A passing script-authored assertion
is evidence, not independent proof of its own calculation.

The plan must state the validation method for each criterion. If no available
method can establish a required criterion, ask for clarification or report
unverified/partial work; never silently discard that criterion. Final task
verification checks all required outcomes and dependency coverage.

### Known-failure loop

For a settled failure:

1. Commit the failed attempt and diagnostic/output-validation evidence.
2. Run a **fresh** assessment bound to this exact attempt, plan revision,
   source/input/report digests and validation findings.
3. Select repair only if the failure is implementation-level, in scope and
   within all bounds.
4. Generate a corrected source version using the failed source and evidence,
   preserving selected data, reviewed objective and authority.
5. Admit a new operation/attempt for the **same failed logical step**; do not
   select an unrelated next pending step.
6. Execute, validate and repeat as necessary. Advance dependent steps only
   after required inputs are verified.

If inference allowance is exhausted or diagnosis is unavailable, publish a
deterministic report from retained diagnostics and validation findings,
explicitly stating that no fresh model diagnosis ran. Preserve the actionable
blocker/guidance request without an extra generation or speculative repair.
User guidance can be retained without inference; assessment waits until an
eligible episode has an explicitly granted remaining allowance and fits hard
controls. A model failure cannot suppress the known Python error.

Attempts are “settled” independently of steps being “verified.” A failed
attempt does not remove its step from eligibility for repair. Replace the
current committed-step shortcut with explicit attempt/step state transitions.
Verification failure must route to diagnosis/input, not directly execute a
dependent step or end because that step was “already inspected.”

A repair may correct a field name, calculation implementation or output path.
A changed goal, source data, execution profile, capability or material approach
requires a visible revision and the applicable Copilot/Auto authorization.
Completed unaffected steps retain their evidence. A change that invalidates
downstream inputs explicitly invalidates their verification rather than
silently preserving stale success or rerunning every step.

### Retry limits and user escalation

Proposed unambiguous default: **three total automatic execution attempts per
logical step per repair cycle: initial attempt plus two corrected attempts**.
Expose a validated operator setting named for total attempts, pin it for the
cycle, and display “attempt 2 of 3.” This draft does not assume that “three
retries” means three additional executions. Any user-selected different default
must update this default and the acceptance tests before implementation.

Pause sooner at an execution-allowance boundary as specified in §8. Stop new
dispatch for hard caps, cancellation, policy denial, unsafe/uncertain
execution, or two consecutive attempts with the same normalized failure and
no useful new evidence/correction. Failure fingerprints use category,
exception/output reason and normalized location—not random operation IDs,
absolute paths or whole reports that change merely because an attempt changed.

At exhaustion, persist `repair_exhausted` as an explicit task reason, show
attempts/source versions, latest error, completed results and remaining work,
then offer a bound decision:

- **Provide guidance/corrected input:** accept messages, assess them, and
  revise/clarify without automatically granting more executions.
- **Authorize another bounded repair cycle:** show and record the additional
  attempt allowance. Preserve monotonic attempt/source numbers and all usage.
- **Stop this task:** retain partial work and return the session to idle.

Record at most one current request for that evidence. No silent fourth
attempt, new-root restart, lease renewal or ordinary queued message resets
the allowance. A new cycle cannot waive operator/provider hard limits.
If additional execution needs a new run, admit it explicitly, bind it to
the same task/session and revalidate pins; exhausted historical runs remain
terminal. If user guidance resolves the issue without new execution, do not
spend an unnecessary attempt.

### Cross-run continuation handoff

Distinguish **repair-cycle exhaustion** (the current step has spent its
attempt allowance), **episode-limit exhaustion** (this run cannot do more
work), **task-allowance exhaustion** (an explicit Continue grant is needed)
and **hard-cap exhaustion** (user continuation cannot override the control).
A successor is eligible only within the task's remaining or newly granted
allowance and all current hard controls.

For a run that must terminate before guidance/continuation:

1. The pending request is **task/session-owned** and retains its originating
   run, repair cycle, plan revision and failure/evidence digest. Finishing
   that run does not invalidate the request; expiry, cancellation,
   supersession and evidence changes still do.
2. Persist the request/continuation cursor and its durable checkpoint before
   finalizing the originating run and releasing ownership. Do not reopen
   that run. Where execution remains
   authorized, the same graph thread can already be parked at the dedicated
   wait node. A task-wide hard stop requires no new inference to publish it.
3. Consuming a continuation command atomically records its exact grant
   (remaining work, a §8 execution allowance, an additional repair-cycle
   allowance, or an explicitly combined grant), creates
   or identifies **one** successor run/task binding, and records outbox
   intent. An idempotent retry returns the same successor and allowance
   result. Guidance alone creates neither a grant nor an execution run.
4. Successor admission revalidates policy/configuration and task remaining
   budgets. Material changes require the normal new-plan approval. An
   incompatible/stale/expired command dispatches nothing; a changed plan
   supersedes the old request rather than silently widening its meaning.
5. The successor claims session ownership under its own fence and resumes
   the pending interrupt using the committed decision/continuation identity.
   The wait/reconciliation node replaces the active execution cursor with
   that validated successor identity before any executable node runs.
   Runtime authority comes from its injected live claim, never the terminal
   run ID stored in an older checkpoint.
6. Completed operations, cumulative task consumption and monotonic
   attempt/source-version numbers remain unchanged. Reconcile a crash after
   command commit through its existing successor/outbox; never create a
   second run or resume effects under the terminal origin.

If absolute hard caps leave no successor eligible, show that reason and
permit retained guidance or stopping the task, not an “authorize more”
option that silently resets a budget. Stop can settle the task and leave
the session ready for another explicitly requested task.

### Uncertainty is different

Do not automatically repair or replay a command that may still be running.
Preserve the existing evidence-backed `abort|repeat_step|continue_next`
recovery choices, with current eligibility and quiescence checks in both
modes. A repeated step is a distinct authorized operation; a skipped step
is not verified success. Missing required inputs/deliverables still block
dependent execution or full task completion.

## 12. Public behavior and example journey

Chat remains one conversation timeline. Show session readiness/wait/blocker,
task goal and plan revisions, run execution status, step attempts, source
versions, diagnostics and accepted artifacts without requiring users to
understand checkpoint internals.

Failed Python cards show a concise error, exit code/completion certainty,
expandable sanitized stderr/stdout and source/report download links.
Progress distinguishes “running,” “repairing,” “waiting for guidance,”
“verified,” “partial,” and “stopped.” Render diagnostic text as text.
Keep internal planning envelopes/private provider continuation out of public
chat; only their intended public plan/diagnosis/progress is displayed.

Example:

1. User requests a chart from an uploaded file. The agent plans and, in
   Copilot, obtains one exact plan confirmation.
2. `analysis_v1.py` exits with `KeyError: 'temperature'`. User and agent can
   inspect the retained failure, source and correct input reference.
3. Agent diagnoses the actual schema, writes `analysis_v2.py`, executes it,
   checks computed values and chart output, then reports verified results.
4. Run ends; session state remains. A worker/browser restart does not change it.
5. User asks “Use blue bars and keep the same data.” The next bounded run
   loads the same thread, sees the earlier request/results/files, and
   creates a new reviewed task or appropriate revision without redownloading
   or pretending the previous command is still executing.
6. If repairs keep failing, the agent stops automatic attempts and asks for
   guidance. That pause preserves the goal, evidence and context.

## 13. Migration, retention, and compatibility

Use additive migrations for session identity/ownership, task-run bindings,
source lineage, diagnostic evidence and new decision kinds. Existing v5
task/attempt/decision constraints explicitly assume v5 and attempts 1–3;
new versioned contracts must support configured cycles without editing
applied migrations or reinterpreting old rows.

Roll out behind an explicit v6/session feature gate:

1. Deploy schema, compatible readers, guarded checkpointing and retention
   protections before enabling new shared-thread writes.
2. New conversations create v6 sessions. For existing conversations, wait
   until no active/waiting/uncertain legacy run remains, then perform one
   idempotent bootstrap from retained ordered messages, compatible complete
   transcripts and task/artifact refs. Record the imported frontier and provenance.
3. Do not merge incompatible private continuations, invent missing historical
   tool results, or resume a v5 cursor under v6. Represent incomplete legacy
   exchanges as explicit historical evidence, not runnable open calls.
4. Legacy active/waiting runs continue through their recorded implementation
   or block visibly. Allowing v6 admission must not bypass their decisions.
5. A rollback disables new v6 admission and leaves v6 sessions readable and
   safely blocked unless the compatible runtime remains available. It never
   silently resets a thread, repins work or downgrades persisted state.

Retire v6 admission-time copies of the entire prior task/artifact/message
history. Admission pins the session/frontier and current execution choices;
the graph continues its persisted context and reconciles committed deltas.
Keep historical configuration snapshots intact.

**Retention is session-owned:** terminal-run/event cleanup may prune eligible
run-specific data but must never call whole-thread deletion for a shared
session. Archive suspends the session and preserves its graph state for
restore. Deletion follows explicit conversation deletion and current policy,
including artifact/decision references and backup rules. Do not prune model
messages or retained task evidence required for this continuity contract.
Keep the accepted checkpoint, pending writes needed to resume, and its
required lineage; checkpoint-history storage optimization is not compaction
and is not introduced here.

Backups/restores cover application records, checkpoint tables/writes, artifact
bytes and identities together. Validate session head/frontier consistency.
Missing or corrupt state blocks visibly; an explicit audited rebuild from
retained records is recovery, not an automatic empty-session fallback.
The sandbox remains an expiring execution resource, never the conversation's
only source of files or memory.

## 14. Engineering surface and acceptance

Expected integration surfaces, not a line-by-line implementation plan:

| Surface | Change |
| --- | --- |
| `runs/models.py`, `chat/models.py`, migrations | Session reference, ownership/frontier and task/run associations; preserve existing identities. |
| `runs/checkpoints.py`, worker startup/invocation, retention | One durable guarded saver lifecycle; same-thread execution, explicit resume modes and safe cleanup. |
| `runs/transcript.py`, graph state, task inference | Stable session message/stage identities, reducers, coherent context and evidence-bound fresh assessments. |
| `runs/service.py`, `runs/inbox/`, queue/messaging | Schedule input versus resume commands; session serialization and atomic state/outbox transitions. |
| `runs/tasks/`, `runs/budget.py`, recovery | Task-aware progression/accounting, active-time waits, semantic validation, retry-cycle decisions and cross-run continuation. |
| `sandboxes/client.py`, `python_tool.py`, capabilities, execution admission, gateway/publication/projections | Typed success/failure reports, source lineage, retained diagnostics/replay, and exact earlier-artifact input bindings. |
| Web chat stores/types/components, event schemas | Persistent session/task/run distinction, attempt diagnostics, source versions and decisions after reload. |

### Required acceptance lanes

| Lane | Proof required |
| --- | --- |
| Session/graph unit | Same thread across completed runs and lease changes; messages/state survive `END`; ID-deduplicating deltas; clear transient fields; new input differs from interrupt resume; no title/system instruction contamination. |
| Conversation journeys | Discuss → plan → clarify over several messages → approve → execute → follow-up using exact earlier files/results without re-upload; gateway admits those specific earlier-run refs; ordinary chat needs no plan; two tasks share context without sharing execution authority. |
| Task loop | Real client/gateway/graph integration with deterministic synthetic provider transport: Python exception → retained report → fresh diagnosis → new source → corrected execution → verified outcome. Selector-only tests do not satisfy this lane. |
| Verification | Zero exit and valid image but wrong mean remains failed; missing outputs name exact aliases; unsupported semantic checks stay unverified; dependent work cannot use failed/skipped inputs; task-wide completion covers the goal. |
| Limits/escalation | Attempts 1–3 under the proposed repair default; no automatic fourth; no-progress early stop; deterministic diagnostics/escalation without inference; separate repair and execution allowance grants. Two individually admissible runs that together exceed the task's currently granted allowance must pause for Continue/Stop, not bypass the threshold. |
| Allowance continuation | Base allowances: 32 steps, 64 tools, 128 model turns, 256 generation attempts. Pause before exceeding any allowance; no paid call to ask. Two approvals produce model limits 256 then 384 and generation limits 512 then 768, without resetting lifetime usage. Duplicate/stale/wrong-actor/expired decisions grant nothing extra; Stop preserves partial results. General Continue does not reset repair attempts or bypass context, per-request, policy or absolute token/cost/time caps. |
| Cross-run handoff | Terminate an episode-limited run, reload/restart, then consume a bound continuation command: exactly one successor and allowance grant across duplicate commands/crashes; same thread/task, preserved usage and monotonic source/attempt numbers; origin stays terminal. Guidance alone grants nothing; stale/expired/incompatible commands dispatch nothing. |
| PostgreSQL ownership | Competing runs, duplicate/out-of-order messages, stale leases during `put` and `put_writes`, including lease expiry before takeover, cancellation and archive; process death around checkpoint/head publication; one accepted lineage with no stale pending writes or duplicate effects. |
| Wait/restart | Approval/clarification/repair waits survive process death and browser absence; long waits do not consume active time; expiry leaves session recoverable; crash before/after decision commit/checkpoint never infers consent. |
| Broker/runtime | Redelivery dispatches no duplicate model/tool work; final answer/checkpoint/outbox crashes reconcile; uncertainty is diagnosed without replay; old graph versions and root budgets remain honest. |
| API/UI | Initial events and reload show identical exit/error/source/report; untrusted diagnostic text cannot execute HTML or create authority; task partial status is distinct from run delivery success. |
| Migration/retention/restore | Import once at an idle legacy boundary; no legacy checkpoint reinterpretation; completed-run cleanup cannot delete session thread; archive/restore and coordinated backup restore preserve context/artifact refs. |
| Context/security | Full admitted message history, no compaction/windowing; context overflow blocks before model dispatch without resetting state; cross-user/project/session access denied; private continuation and secrets stay private. |
| Real sandbox/provider qualification | One qualified provider and actual sandbox demonstrate a Python traceback, corrected source version, independently checked result, reload/restart, follow-up using prior artifacts, and honest exhausted-repair escalation. |

Use the existing strict/frozen contract style, explicit version decoders,
gateway authority and maintained validators. Test before changing product
code. No model-generated tracking or checkpoint data can fabricate a
successful operation or broaden sandbox authority.

For example, the existing `sandboxes/contracts.py` base contract is:

```python
class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
```

Existing credential-free commands, run from the named directories:

```bash
# apps/api
uv run ruff check .
uv run pytest -q -m 'not postgres and not provider_live and not full_stack and not jetstream'

# apps/web
pnpm typecheck
pnpm test:run
pnpm build
```

The implementation plan follows written-spec approval and must name exact
test files, migrations/cutover, saver transaction integration, current API
payload changes and gated-lane selectors. It must not include compaction or
claim live acceptance from fixture tests.

## 15. Sources and design constraints checked

- Delivered source paths in §2; Phase 7A specification/plan and the delivered
  inbox/clarification designs. Their original evidence remains scoped to
  their recorded lanes.
- [LangGraph persistence](https://docs.langchain.com/oss/python/langgraph/persistence):
  thread-scoped saved state is separate from individual executions.
- [Checkpointers](https://docs.langchain.com/oss/python/langgraph/checkpointers):
  new input versus unfinished-work/interrupt continuation; reducers; pending
  writes; synchronous durability; admission before the first checkpoint.
- [Interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts):
  saved-state waiting releases the caller; the interrupted node restarts
  from its beginning; effects and decision validation must remain idempotent.

These upstream docs explain framework semantics, not delivered OpenShip
guarantees. Qualify the proposed integration against the repository's locked
versions before rollout; no new framework/cloud service is selected here.
