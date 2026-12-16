import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import { generateRequestId } from '@/lib/requestId'
import { taskDecisionApi } from '@/services/api'
// The v6 sibling door is reached through the api MODULE, never a module-level
// destructure of its name: vitest 2.1.9 refuses any access to an export the
// test mocks of '@/services/api' do not declare (ChatStore, ChatView, TaskPlan
// …), and a top-level binding of `submitTaskDecisionV2` would crash every one
// of those lanes at link time. Resolving the door from the module object at
// CALL time keeps the legacy lanes loading untouched — the door only
// resolves when a v6 submission actually runs, and services/api.ts:200 owns
// the door itself (same POST, retry identity stays the caller's).
import * as apiServices from '@/services/api'
import type {
  RecoveryAction,
  TaskCardState,
  TaskCardStateV2,
  TaskDecisionCommand,
  TaskDecisionCommandV2,
  TaskDecisionBindingV2,
  TaskPendingDecision,
  TaskSummary,
  TaskSummaryV2,
  TaskPlanView,
  TaskDisposition,
  TaskStatus,
  DurableEvent,
} from '@/types'

// The browser's copy of one durable task. It is a fold, never an authority:
// the same events replay into the same card, and a reload folds the
// snapshot's own task summary over that fold. Nothing here starts work,
// re-runs a step, or chooses a recovery action - the only door a person's
// answer takes is the decision endpoint, bound to the exact request,
// revision and digest the card showed.
const TASK_EVENT_TYPES = new Set([
  'task.plan_proposed',
  'task.progress',
  'task.disposition',
  'task.decision_requested',
  'task.decision_updated',
  'task.decision_resolved',
])

const AFFIRMATIVE = new Set(['yes', 'y', 'confirm', 'confirmed', 'approve', 'approved', 'ok', 'okay', 'proceed'])
const NEGATIVE = new Set(['no', 'n', 'reject', 'rejected', 'deny', 'denied', 'cancel', 'cancelled', 'abort'])
const RECOVERY_WORDS: Record<string, RecoveryAction> = {
  abort: 'abort',
  'abort task': 'abort',
  'abort the task': 'abort',
  cancel: 'abort',
  repeat: 'repeat_step',
  'repeat step': 'repeat_step',
  'repeat the step': 'repeat_step',
  retry: 'repeat_step',
  'retry step': 'repeat_step',
  'run step again': 'repeat_step',
  continue: 'continue_next',
  'continue next': 'continue_next',
  'continue to the next step': 'continue_next',
  next: 'continue_next',
  'skip step': 'continue_next',
  'skip this step': 'continue_next',
}

// One stable command id per decision and action, so a response the browser
// never managed to record re-asks the same command instead of starting a
// second one.
export const useTaskProgressStore = defineStore('taskProgress', () => {
  const cards = ref<Map<string, TaskCardState>>(new Map())
  const seenEvents = ref<Set<string>>(new Set())
  const commandIds = ref<Map<string, string>>(new Map())
  // The v6 sibling lane, keyed by TASK id — v6's durable identity (the
  // schema-1 lane above keys by run and stays byte-untouched). Schema-2
  // envelopes and the reload snapshot fold into TaskCardStateV2 here;
  // nothing in this map feeds the legacy cards.
  const cardsV2 = ref<Map<string, TaskCardStateV2>>(new Map())
  const v6SeenEvents = ref<Set<string>>(new Set())

  function writeCard(runId: string, next: TaskCardState): void {
    const map = new Map(cards.value)
    map.set(runId, next)
    cards.value = map
  }

  function planRevisionsFor(card: TaskCardState, revision: number, plan: TaskPlanView | null): TaskPlanView[] {
    const revisions = [...card.planRevisions]
    if (plan) {
      const existingIndex = revisions.findIndex((entry) => entry.revision === plan.revision)
      if (existingIndex < 0) {
        revisions.push(plan)
        revisions.sort((left, right) => left.revision - right.revision)
      } else if (plan.created_at && !revisions[existingIndex].created_at) {
        revisions[existingIndex] = { ...revisions[existingIndex], created_at: plan.created_at }
      }
    }
    void revision
    return revisions
  }

  // The digest a confirmation must echo is the one the review made; a
  // recovery echoes the digest its own diagnosis made. Both arrive on the
  // public events, so the browser repeats what it saw instead of inventing a
  // copy that the server would refuse.
  function expectedDigestFor(pending: TaskPendingDecision, revisions: TaskPlanView[]): string | null {
    if (pending.diagnosis) return pending.diagnosis.digest
    const review = revisions.find((entry) => entry.revision === pending.plan_revision)
    return review?.review_digest ?? null
  }

  function handleEvent(event: DurableEvent): void {
    // The schema_version discriminant on the incoming payload alone picks the
    // branch: schema-2 envelopes (maintained names in events/schemas.py V6_EVENT_SCHEMAS)
    // fold into the v6 sibling lane, and the schema-1 handling below stays
    // exactly as it was, byte-for-byte.
    if (event.payload.schema_version === 2) {
      handleSchema2TaskEvent(event)
      return
    }
    if (!TASK_EVENT_TYPES.has(event.type) || !event.run_id) return
    const runId = event.run_id
    if (seenEvents.value.has(`${runId}|${event.id}`)) return
    seenEvents.value = new Set([...seenEvents.value, `${runId}|${event.id}`])

    const current = cards.value.get(runId)
    const card: TaskCardState = current ?? {
      runId,
      sequence: -1,
      currentRevision: 0,
      planRevisions: [],
      progress: { schema_version: 1, run_id: runId },
      dispositions: [],
      pendingDecision: null,
      resolvedDecisions: [],
      decisionError: null,
      readOnly: false,
    }
    // Older or equal sequences never rewind the card: reconnects replay a
    // stream that already landed.
    if (event.sequence <= card.sequence) return

    const payload = event.payload
    const next: TaskCardState = { ...card, sequence: event.sequence, decisionError: null }

    switch (event.type) {
      case 'task.plan_proposed': {
        const plan: TaskPlanView = {
          revision: Number(payload.revision ?? 0),
          review_digest: String(payload.review_digest ?? ''),
          steps: (payload.steps as unknown as TaskPlanView['steps']) ?? [],
          ...(event.created_at ? { created_at: event.created_at } : {}),
        }
        next.progress = { ...card.progress, revision: plan.revision, mode: (payload.mode ?? card.progress.mode) as TaskSummary['mode'], status: (payload.status ?? card.progress.status ?? 'planned') as TaskStatus }
        next.currentRevision = Math.max(card.currentRevision, plan.revision)
        next.planRevisions = planRevisionsFor(card, plan.revision, plan)
        break
      }
      case 'task.progress': {
        next.progress = {
          schema_version: 1,
          run_id: runId,
          mode: (payload.mode ?? card.progress.mode) as TaskSummary['mode'],
          revision: Number(payload.revision ?? card.progress.revision ?? 0),
          status: (payload.status ?? card.progress.status ?? 'unknown') as TaskStatus,
          steps: (payload.steps as unknown as TaskSummary['steps']) ?? card.progress.steps ?? [],
          skipped_steps: (payload.skipped_steps as unknown as string[]) ?? card.progress.skipped_steps ?? [],
          verified_outputs: (payload.verified_outputs as unknown as TaskSummary['verified_outputs']) ?? card.progress.verified_outputs ?? [],
          last_disposition: (payload.last_disposition ?? card.progress.last_disposition ?? 'none') as TaskSummary['last_disposition'],
          // The open decision has its own events; a progress view never
          // invents one.
          pending_decision: card.progress.pending_decision ?? null,
        }
        next.currentRevision = Math.max(card.currentRevision, next.progress.revision ?? 0)
        break
      }
      case 'task.disposition': {
        const stepId = payload.step_id === undefined || payload.step_id === null ? null : String(payload.step_id)
        next.dispositions = [
          ...card.dispositions,
          { stepId, disposition: (payload.disposition ?? 'none') as TaskDisposition },
        ]
        break
      }
      case 'task.decision_requested': {
        const review = next.planRevisions.find((entry) => entry.revision === Number(payload.revision ?? card.currentRevision))
        const pending: TaskPendingDecision = {
          request_id: String(payload.request_id ?? ''),
          kind: (payload.kind ?? 'plan_confirmation') as 'plan_confirmation' | 'clarification' | 'configuration' | 'recovery',
          plan_revision: Number(payload.revision ?? card.currentRevision),
          prompt: payload.prompt === undefined || payload.prompt === null ? null : String(payload.prompt),
          diagnosis: (payload.diagnosis as unknown as TaskPendingDecision['diagnosis']) ?? null,
          expires_at: payload.expires_at === undefined || payload.expires_at === null ? null : String(payload.expires_at),
          // New events carry the durable binding; older ones may have only
          // the recovery diagnosis or reviewed plan to bind a decision.
          expected_digest:
            (payload.expected_digest as string | null | undefined) ??
            (payload.diagnosis as { digest?: string } | undefined)?.digest ?? review?.review_digest ?? null,
        }
        // A parked request also says the run is waiting for this person.
        next.progress = { ...card.progress, status: 'waiting', pending_decision: pending }
        next.pendingDecision = pending
        next.submitting = false
        break
      }
      case 'task.decision_updated': {
        // The same open request asks a new, narrower question. Only the
        // request the card is showing may change: an update for a settled or
        // superseded request never resurrects it.
        const requestId = String(payload.request_id ?? '')
        if (!card.pendingDecision || card.pendingDecision.request_id !== requestId) {
          break
        }
        const prompt =
          payload.prompt === undefined || payload.prompt === null
            ? card.pendingDecision.prompt
            : String(payload.prompt)
        const updated: TaskPendingDecision = {
          ...card.pendingDecision,
          prompt,
          // The durable digest and revision do not change: only the wording
          // of the same request was updated.
          expires_at:
            payload.expires_at === undefined || payload.expires_at === null
              ? card.pendingDecision.expires_at
              : String(payload.expires_at),
        }
        next.progress = { ...card.progress, status: 'waiting', pending_decision: updated }
        next.pendingDecision = updated
        next.submitting = false
        break
      }
      case 'task.decision_resolved': {
        next.pendingDecision = null
        next.submitting = false
        next.progress = { ...card.progress, pending_decision: null }
        const previous = card.pendingDecision ?? card.resolvedDecisions.at(-1)
        next.resolvedDecisions = [
          ...card.resolvedDecisions,
          {
            request_id: String(payload.request_id ?? ''),
            kind: previous?.kind ?? null,
            plan_revision: Number(payload.revision ?? card.currentRevision),
            state: (payload.state ?? 'confirmed') as 'confirmed' | 'rejected' | 'answered' | 'expired' | 'cancelled',
          },
        ]
        break
      }
    }

    // A resolved request never leaves an answer pending, and a stale request
    // (a newer plan revision) stays visible but unactionable.
    writeCard(runId, next)
  }

  // The schema-2 task names the maintained emitters mint (runs/tasks/
  // continuation.py:240 and :450-466): these are the ONLY names with
  // maintained fold semantics. session.updated belongs to the session card
  // (chat.ts folds it); task.repair_exhausted is a NAME in the maintained
  // mapping with NO emitter — tolerated as a claim-nothing no-op below,
  // never folded with invented semantics.
  const V6_FOLDED_TASK_EVENTS = new Set(['task.continuation_requested', 'task.continued'])

  // The v6 sibling fold, keyed by TASK id. The schema-2 task envelopes
  // (events/schemas.py:240-245 V6_EVENT_SCHEMAS; the maintained emitters
  // live in runs/tasks/continuation.py:240 and :450-466) carry the SAME
  // shared projection the reload reads produce, so an event payload and a
  // snapshot summary land the SAME card field-for-field (spec P1/P7): the
  // fold copies the projection as-is and NEVER rewrites the durable WORD —
  // disposition is read, a SUCCESSFUL successor-delivery moment never
  // touches a `partial` display (17A's "run success ≠ verified task", P5
  // store side), counts come from the ledger rows, and unknown status-
  // shaped input stays absent — the store never infers. Strings are carried
  // byte-for-byte: hostile blocker/diagnostic literals (`<img onerror=…>`
  // words) stay as-is — inertness is 17B3's render contract, and the store
  // never sanitizes or interprets. Identity is the TASK the projection
  // names (chat.ts:838-842 keys the schema-1 lane by run; this lane must
  // not inherit that identity rule), and the retry door below never mints
  // request ids — the caller's command carries them (D2).
  function handleSchema2TaskEvent(event: DurableEvent): void {
    // The payload's schema_version discriminant alone picks the branch (the
    // schema-1 handling above stays byte-untouched). Within it, only the
    // task NAMES the maintained emitters mint carry fold semantics; every
    // other schema-2 name — task.repair_exhausted, a NAME in the mapping
    // (schemas.py:244) with NO emitter (events/service.py:352-357 refuses
    // its emission at the durable door), or an unmapped shape — is TOLER-
    // ATED: never a throw, the fold claims nothing.
    if (event.payload.schema_version !== 2 || !V6_FOLDED_TASK_EVENTS.has(event.type)) return
    // The lane is keyed by the TASK the projection names — never run-
    // guesswork (chat.ts:838-842 keys the schema-1 lane by run; this lane
    // must not inherit that identity rule).
    const envelope = event.payload
    const summary = envelope.task as TaskSummaryV2 | undefined
    if (!summary || !summary.task_id) return
    const taskId = summary.task_id

    const seen = `${taskId}|${event.id}`
    if (v6SeenEvents.value.has(seen)) return
    v6SeenEvents.value = new Set([...v6SeenEvents.value, seen])

    const current = cardsV2.value.get(taskId)
    // Older or equal sequences never rewind the card: reconnects replay a
    // stream that already landed (same fold rule as the legacy lane).
    if (current && event.sequence <= current.sequence) return

    const next: TaskCardStateV2 = {
      ...(current ?? {
        task_id: taskId,
        sequence: -1,
        currentRevision: 0,
        progress: summary,
        pendingDecision: null,
        decisionError: null,
        submitting: false,
        readOnly: false,
        // An event that names a pending id claims NO binding: the session
        // identity fields only cross through the authenticated snapshot read
        // (19D), so the fold starts a card bound to nothing.
        decisionBinding: null,
        lastResult: null,
      }),
      sequence: event.sequence,
      // The projection's plan revision is the durable current revision.
      currentRevision: summary.plan_revision,
      // Run lineage exactly as the summary names it.
      origin_run_id: summary.origin_run_id,
      current_run_id: summary.current_run_id,
      progress: summary,
    }
    writeV6Card(taskId, next)
  }

  function writeV6Card(taskId: string, next: TaskCardStateV2): void {
    const map = new Map(cardsV2.value)
    map.set(taskId, next)
    cardsV2.value = map
  }

  // 19D fix 5 (Important 4): the retry CONTROL's gate — the control exists on
  // the card only while the card itself carries the pending-refresh display
  // state (a UI state, never an authority the fold consults).
  function v6RetryRequestedFor(taskId: string): boolean {
    return cardsV2.value.get(taskId)?.decisionPendingRefresh === true
  }

  // 19D fix 4 (Important 3): retryable UI state for the v6 card — chat.ts's
  // bounded rehydration flags it when a burst ends with the requested moment
  // beyond the attested cursor, and clears it once a later burst covers the
  // request. FIELD-ONLY rewrite: no sequence, binding, or authority touched;
  // a no-op NEVER rewrites the card (viewers must not re-fire).
  function markV6PendingRefresh(taskId: string, pending: boolean): void {
    const card = cardsV2.value.get(taskId)
    if (!card) return
    if ((card.decisionPendingRefresh ?? false) === pending) return
    writeV6Card(taskId, { ...card, decisionPendingRefresh: pending })
  }

  // The snapshot stays authoritative over the v6 fold: a reload lands what
  // the records say NOW, mirroring the legacy handleSnapshot cursor rule —
  // the committed sequence cursor raises the card's bound, so an older
  // replayed delivery event cannot overwrite the durable word afterwards
  // (P5: `partial` survives even after a SUCCESSFUL successor-delivery
  // event was folded earlier; the store never rewrites the word it read).
  function handleSnapshotTaskV2(summary: TaskSummaryV2, cursor?: number): boolean {
    const taskId = summary.task_id
    const known = cardsV2.value.get(taskId)
    // 19D fix 1 (finding 3): a STALE read is rejected BEFORE it mutates. Two
    // async snapshot responses can arrive out of order, and `Math.max`-ing the
    // sequence while installing the older state would rewind the card's fields
    // (progress, disposition, the open request, the binding) while leaving the
    // newer sequence number in place — which then swallows every later replay
    // that would repair it. A cursor older than the card's own bound changes
    // NOTHING on either surface.
    if (known && cursor !== undefined && cursor < known.sequence) return false
    // A read that names no sequence claims no bound: locking one here would
    // swallow the moments the stream has not replayed yet.
    const card = known ?? {
      task_id: taskId,
      sequence: cursor ?? -1,
      currentRevision: 0,
      progress: summary,
      pendingDecision: null,
      decisionError: null,
      submitting: false,
      readOnly: false,
      decisionBinding: null,
      lastResult: null,
    }
    // Absent/unknown keys leave the rest of the fold alone: only the task
    // THIS read names is replaced, field-for-field by the shared projection.
    writeV6Card(
      taskId,
      {
        ...card,
        sequence: cursor === undefined ? card.sequence : Math.max(card.sequence, cursor),
        currentRevision: summary.plan_revision,
        origin_run_id: summary.origin_run_id,
        current_run_id: summary.current_run_id,
        progress: summary,
        // The waiting linkage lives on the durable read: pending_decision_id
        // present ⇒ the card shows waiting. The display slot stays as it was
        // (never a fabricated pending-decision record).
        pendingDecision: known?.pendingDecision ?? null,
        decisionError: null,
        // 19D: the summary read claims NO decision binding — the binding is
        // the DECISION read's to hand (handleSnapshotTaskDecisionV2 below),
        // so a rehydration re-binds this card rather than keeping an older
        // binding around past the request the read says is open.
        decisionBinding: null,
      },
    )
    // 19D fix 2 (Important 4): the cursor boundary that ACCEPTED this read
    // (above, the stale-cursor rejection) is the SAME gate the snapshot fold
    // must use before writing run→task linkage — a REJECTED older response
    // says false here and changes neither grouping nor RunCard association.
    return true
  }

  // The decision BINDING, hydrated from the authenticated snapshot read only
  // (19D): events name a pending request id, they never carry the session
  // identity, and the store never guesses one. The binding is keyed by the
  // TASK its own request names — a binding for a task no read authorized
  // lands on no card and claims nothing (the map lookup says so). Staleness
  // is enforced where the command is BUILT (v6CommandFor below), never here:
  // hydration states what the records say, the read of what is open decides
  // what may be claimed.
  function handleSnapshotTaskDecisionV2(binding: TaskDecisionBindingV2, cursor?: number): void {
    const taskId = binding.request.task_id
    if (!taskId) return
    const card = cardsV2.value.get(taskId)
    if (!card) return
    // 19D fix 1 (finding 3): the same stale-read boundary as the summary read
    // above — an older async snapshot response replaces neither the card's
    // state nor its binding, so an older request never claims a newer card.
    if (cursor !== undefined && cursor < card.sequence) return
    writeV6Card(
      taskId,
      {
        ...card,
        sequence: cursor === undefined ? card.sequence : Math.max(card.sequence, cursor),
        decisionBinding: binding,
      },
    )
  }

  // The maintained v6 vocabulary (services/api.ts + TaskDecisionCommandV2): a
  // stray action name builds nothing.
  const V6_DECISION_ACTIONS = [
    'confirm',
    'reject',
    'answer',
    'resume_configuration',
    'abort',
    'repeat_step',
    'continue_next',
    'continue_execution',
    'authorize_repair_cycle',
    'continue_and_repair',
    'stop_task',
    'provide_guidance',
  ]

  // The card's own v6 command, built ONLY from the hydrated binding: every
  // field quotes the records (the request row plus the allowlisted session
  // identity), the store mints NOTHING but the client id, and that id is
  // cached per logical request+action so a retry of a lost response re-posts
  // a field-for-field identical command (D2). No door is reached here — the
  // caller still submits through submitTaskDecisionV2.
  function v6CommandFor(
    taskId: string,
    action: string,
    answer?: string | null,
  ): TaskDecisionCommandV2 | null {
    const card = cardsV2.value.get(taskId)
    if (!card || card.readOnly || card.submitting) return null
    const binding = card.decisionBinding
    if (!binding) return null
    // A binding older than what the durable read says is open claims nothing:
    // the command would name a request the card no longer shows.
    if (card.progress.pending_decision_id !== binding.request.request_id) return null
    if (!V6_DECISION_ACTIONS.includes(action)) return null
    // Bounded text crosses on the two actions the maintained contract admits
    // text on, and only with the text itself.
    const needsText = action === 'answer' || action === 'provide_guidance'
    if (needsText && !(answer ?? '').trim()) return null
    const key = `${taskId}|${binding.request.request_id}|${action}`
    const clientRequestId = commandIds.value.get(key) ?? generateRequestId()
    const ids = new Map(commandIds.value)
    ids.set(key, clientRequestId)
    commandIds.value = ids
    return {
      schema_version: 2,
      client_request_id: clientRequestId,
      request_id: binding.request.request_id,
      session_id: binding.session_id,
      epoch: binding.epoch,
      task_id: taskId,
      originating_run_id: binding.request.origin_run_id,
      plan_revision: binding.request.plan_revision,
      expected_digest: binding.request.expected_digest,
      allowance_revision: binding.allowance_revision,
      action: action as TaskDecisionCommandV2['action'],
      ...(needsText ? { answer } : {}),
    }
  }

  // The snapshot is authoritative over the fold: a reload lands what the
  // records say now, while the plan revisions a reader may still want to see
  // stay on the card.
  function handleSnapshot(task: TaskSummary, cursor?: number): void {
    const runId = task.run_id
    const card = cards.value.get(runId) ?? {
      runId,
      // A read that names no sequence says nothing about where the stream
      // stands, so it claims no bound: locking one here would swallow the
      // decision event that parks the plan a reader still has to approve.
      sequence: cursor ?? -1,
      currentRevision: 0,
      planRevisions: [],
      progress: { schema_version: 1, run_id: runId },
      dispositions: [],
      pendingDecision: null,
      resolvedDecisions: [],
      decisionError: null,
      readOnly: false,
    }
    const pending = task.pending_decision ?? null
    const known = cards.value.get(runId)
    const carried = known?.pendingDecision ?? null
    // The durable snapshot carries the question; older snapshots may omit it,
    // so a matching request keeps the wording from its event when needed.
    const withPrompt =
      pending && carried && carried.request_id === pending.request_id
        ? { ...pending, prompt: pending.prompt ?? carried.prompt }
        : pending
    writeCard(
      runId,
      {
        ...card,
        sequence: cursor === undefined ? card.sequence : Math.max(card.sequence, cursor),
        currentRevision: task.revision ?? card.currentRevision,
        planRevisions: planRevisionsFor(card, task.revision ?? 0, task.plan ?? null),
        progress: { ...task, pending_decision: withPrompt },
        pendingDecision: withPrompt,
        decisionError: null,
        submitting: pending && carried?.request_id === pending.request_id ? card.submitting : false,
      },
    )
  }

  function markReadOnly(runId: string, readOnly: boolean): void {
    const card = cards.value.get(runId)
    if (!card) return
    // Marking a card that already says the same thing is not a change. A view
    // watches this state and marks it back; rewriting the card on a no-op made
    // that watcher re-fire without end, and the conversation never rendered.
    if (card.readOnly === readOnly) return
    writeCard(runId, { ...card, readOnly })
  }

  function pendingFor(runId: string): TaskPendingDecision | null {
    return cards.value.get(runId)?.pendingDecision ?? null
  }

  function decisionActionsDisabled(runId: string): boolean {
    const card = cards.value.get(runId)
    const pending = card?.pendingDecision
    if (!card || !pending) return true
    // A decision that belongs to a plan revision no longer under review
    // cannot be approved: the buttons stay, and the newer plan is what the
    // card shows.
    if (pending.plan_revision !== card.currentRevision) return true
    if (card.readOnly || card.submitting) return true
    const allowed = ACTIONS_FOR_KIND[pending.kind]
    return allowed.length === 0
  }

  const ACTIONS_FOR_KIND: Record<string, string[]> = {
    plan_confirmation: ['confirm', 'reject'],
    clarification: ['answer'],
    configuration: ['resume_configuration'],
    recovery: ['abort', 'repeat_step', 'continue_next'],
  }

  // A reply typed in the composer only counts in this decision's context, and
  // only deterministic wording maps. A bare "yes" facing recovery choices
  // chooses none of them.
  function replyToDecision(runId: string, text: string | null): TaskDecisionCommand | null {
    const pending = pendingFor(runId)
    if (!pending || decisionActionsDisabled(runId)) return null
    const words = (text ?? '').trim().toLowerCase().replace(/\s+/g, ' ')
    if (!words) return null

    if (pending.kind === 'clarification') {
      return buildCommand(runId, 'answer', (text ?? '').trim())
    }
    if (pending.kind === 'configuration') {
      return AFFIRMATIVE.has(words) ? buildCommand(runId, 'resume_configuration') : null
    }
    if (pending.kind === 'plan_confirmation') {
      if (AFFIRMATIVE.has(words)) return buildCommand(runId, 'confirm')
      if (NEGATIVE.has(words)) return buildCommand(runId, 'reject')
      return null
    }

    const action = RECOVERY_WORDS[words]
    if (!action) return null
    const eligible = pending.diagnosis?.eligible_actions ?? []
    if (!eligible.includes(action)) return null
    return buildCommand(runId, action)
  }

  function buildCommand(
    runId: string,
    action: string,
    answer?: string | null,
  ): TaskDecisionCommand | null {
    const pending = pendingFor(runId)
    if (!pending || decisionActionsDisabled(runId)) return null
    // Only an action the decision lane accepts for this kind may bind; a
    // stray click or a hand-built call for anything else gets nothing.
    if (!ACTIONS_FOR_KIND[pending.kind].includes(action)) return null
    const choice = action as TaskDecisionCommand['action']
    const key = `${runId}|${pending.request_id}|${choice}`
    const clientRequestId = commandIds.value.get(key) ?? generateRequestId()
    const ids = new Map(commandIds.value)
    ids.set(key, clientRequestId)
    commandIds.value = ids
    const expectedDigest =
      pending.expected_digest ?? expectedDigestFor(pending, cards.value.get(runId)!.planRevisions)
    if (!expectedDigest) return null
    return {
      client_request_id: clientRequestId,
      request_id: pending.request_id,
      plan_revision: pending.plan_revision,
      expected_digest: expectedDigest,
      action: choice,
      ...(choice === 'answer' ? { answer } : {}),
    }
  }

  async function submitTaskDecision(runId: string, command: TaskDecisionCommand): Promise<void> {
    const pending = pendingFor(runId)
    if (cards.value.get(runId)?.submitting) return
    // The card must still show that exact request. A command for a superseded
    // revision, a settled request, or a read-only scope never reaches the
    // server: the recorded state is what the card shows.
    if (
      !pending ||
      decisionActionsDisabled(runId) ||
      command.request_id !== pending.request_id ||
      command.plan_revision !== pending.plan_revision ||
      command.expected_digest !== (pending.expected_digest ?? expectedDigestFor(pending, cards.value.get(runId)!.planRevisions))
    ) {
      const card = cards.value.get(runId)
      if (card) {
        writeCard(
          runId,
          {
            ...card,
            decisionError: `This run is no longer waiting on request ${command.request_id}; the card shows the recorded state.`,
          },
        )
      }
      return
    }

    writeCard(runId, { ...cards.value.get(runId)!, submitting: true, decisionError: null })
    try {
      const response = await taskDecisionApi.submit(runId, command)
      const projection = response.data as Record<string, unknown>
      const card = cards.value.get(runId)
      if (!card) return
      // The projection is the server's own view: adopt what it states, and
      // leave the rest of the fold alone. Absent fields mean absent, not
      // "reset to nothing".
      const progress: TaskSummary = {
        ...card.progress,
        ...(projection.current_revision === undefined
          ? {}
          : { revision: Number(projection.current_revision) }),
        ...(projection.status === undefined
          ? {}
          : { status: projection.status as TaskStatus }),
        // The projection names an open request only when one is open.
        ...('pending_decision' in projection
          ? { pending_decision: (projection.pending_decision as TaskPendingDecision | null) }
          : {}),
      }
      writeCard(runId, { ...card, progress, pendingDecision: card.pendingDecision, decisionError: null, submitting: true })
    } catch (failure: unknown) {
      const card = cards.value.get(runId)
      if (!card) return
      // The choice is the same request again: completed steps stay exactly
      // where they were.
      writeCard(
        runId,
        {
          ...card,
          submitting: false,
          decisionError: 'The choice could not be sent. The same request will be asked again.',
        },
      )
    }
  }

  async function submitTaskDecisionV2(taskId: string, command: TaskDecisionCommandV2): Promise<void> {
    // The v6 sibling of the door above — same discipline, new lane: the card
    // must still name THIS open request on its durable read (pending_decision_id
    // is the projection's own words of what waits), and the store NEVER mints
    // request_id/client_request_id — the caller's command carries them, so a
    // network RETRY of the same logical decision re-posts the SAME ids and the
    // composer's FIFO order stays exactly what the caller issued (D2). The
    // door itself (submitTaskDecisionV2, services/api.ts:200) is resolved
    // from the api MODULE at call time: test mocks of '@/services/api'
    // declare the names their lanes observe, and vitest 2.1.9 refuses access
    // to anything a factory omits — resolving it here keeps the legacy lanes
    // loading byte-untouched while the v6 submission goes through the
    // maintained POST /api/tasks/{task_id}/decisions door unchanged.
    const card = cardsV2.value.get(taskId)
    if (!card || card.submitting) return
    if (command.task_id !== taskId || card.readOnly) return
    if (card.progress.pending_decision_id !== command.request_id) {
      writeV6Card(
        taskId,
        {
          ...card,
          decisionError: `This task is no longer waiting on request ${command.request_id}; the card shows the recorded state.`,
        },
      )
      return
    }

    writeV6Card(taskId, { ...card, submitting: true, decisionError: null })
    try {
      const result = await apiServices.submitTaskDecisionV2(taskId, command)
      const current = cardsV2.value.get(taskId)
      if (!current) return
      // The result is the server's OWN read-back of the shared projection
      // (v6_contracts.py:296): adopt what it states, leave the rest alone.
      writeV6Card(
        taskId,
        {
          ...current,
          currentRevision: result.task.plan_revision,
          origin_run_id: result.task.origin_run_id,
          current_run_id: result.task.current_run_id,
          progress: result.task,
          pendingDecision: current.pendingDecision,
          decisionError: null,
          // 19D fix 2 (Important 2): in-flight state must NOT survive a
          // RESOLVED submission — the response was consumed successfully, so
          // the card's controls return to usable for the NEXT decision the
          // read hydrates. The flag stays true only while actually awaiting
          // a response (the failure path clears it the same way, below).
          submitting: false,
          // 19D: the applied RESULT lands on the card exactly as the door
          // read it back — the ONLY place a grant_id is ever NAMED, so
          // 17B3's grant labels quote this record and nothing else mints one.
          lastResult: result,
        },
      )
    } catch (failure: unknown) {
      const current = cardsV2.value.get(taskId)
      if (!current) return
      const axiosErr = failure as {
        response?: { data?: { detail?: { error?: { message?: string } } | string } }
      }
      const detail = axiosErr?.response?.data?.detail
      const serverMsg =
        typeof detail === 'string'
          ? detail
          : typeof detail?.error?.message === 'string'
            ? detail.error.message
            : null
      // The choice is the same request again: completed work stays exactly
      // where it was, and the caller retries the SAME ids (see above).
      writeV6Card(
        taskId,
        {
          ...current,
          submitting: false,
          decisionError: serverMsg || 'The choice could not be sent. The same request will be asked again.',
        },
      )
    }
  }

  function reset(): void {
    cards.value = new Map()
    seenEvents.value = new Set()
    commandIds.value = new Map()
    cardsV2.value = new Map()
    v6SeenEvents.value = new Set()
  }

  const hasTask = computed(() => cards.value.size > 0)

  return {
    cards,
    hasTask,
    // The v6 sibling lane (schema-2 fold, keyed by task_id): 17B3's
    // presentation consumes these; the legacy exports above stay as they
    // are, byte-untouched.
    cardsV2,
    handleSnapshotTaskV2,
    // 19D: the binding hydration (authenticated snapshot read only) and the
    // card's own command builder — every field quotes the records, the store
    // mints nothing but the cached client id (retry identity, D2).
    handleSnapshotTaskDecisionV2,
    v6CommandFor,
    handleEvent,
    handleSnapshot,
    markReadOnly,
    pendingFor,
    decisionActionsDisabled,
    replyToDecision,
    buildCommand,
    commandFor: buildCommand,
    submitTaskDecision,
    // The v6 submission sibling of the door above (retry identity stays the
    // caller's, D2 — this method's name shadows nothing legacy).
    submitTaskDecisionV2,
    // 19D fix 4: the retryable UI-state marker for the bounded v6 refresh
    // (display state only — never payload, never authority).
    markV6PendingRefresh,
    // 19D fix 5: the retry-control's gate (only while pending-refresh — a UI
    // state, the card itself is the authority it reads).
    v6RetryRequestedFor,
    reset,
  }
})
