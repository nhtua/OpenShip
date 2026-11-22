import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { useTaskProgressStore } from '@/stores/taskProgress'
// The chat fold for the dormant-name leg: schema-2 task.* envelopes cross
// the conversation fold here (linkTaskLaneFromPayload + the taskProgress
// v6 sibling); this file's api mock already declares every name chat.ts
// links at module level, so the lane loads like PlanningV2Reload's.
import { useChatStore } from '@/stores/chat'
import { taskDecisionApi, submitTaskDecisionV2 } from '@/services/api'
import type { RecoveryAction, TaskDecisionCommand, SessionBlockerSummary } from '@/types'

// The decision POST is the single door every user response takes. The store
// must never post for itself: a choice is posted only when a person chose it,
// and a reconnect or a reload must land the same durable state, never a second
// local copy of the task.
vi.mock('@/services/api', () => ({
  default: { get: vi.fn(), post: vi.fn(), patch: vi.fn() },
  authApi: { login: vi.fn(), register: vi.fn(), logout: vi.fn() },
  conversationsApi: { list: vi.fn(), get: vi.fn() },
  modelProfilesApi: { list: vi.fn() },
  capabilitiesApi: { list: vi.fn() },
  preferencesApi: { get: vi.fn(), update: vi.fn() },
  runsApi: { submitTurn: vi.fn(), getSnapshot: vi.fn(), getRun: vi.fn(), getOperations: vi.fn(), cancelRun: vi.fn() },
  taskDecisionApi: { submit: vi.fn() },
  // The v6 sibling door. The store reaches it through the api module
  // (submitTaskDecisionV2, apps/web/src/services/api.ts:200) WITHOUT a
  // module-level import of its name: this harness's api mock declares only
  // the exports its tests observe, and vitest 2.1.9 refuses access to any
  // name the factory omits — so the store resolves it from the module at
  // call time. The legacy door above stays the only module-level door.
  submitTaskDecisionV2: vi.fn(),
}))

const mockSubmit = vi.mocked(taskDecisionApi)
// The v6 sibling door (this test's api mock DECLARES it — unlike the ChatStore/
// ChatView mocks, which stay untouched and see the store's namespace access
// resolve at call time only).
const decisionV2Submit = vi.mocked(submitTaskDecisionV2)

type PlanRevision = { revision: number; review_digest: string; steps: Array<{ id: string; intent: string; depends_on?: string[] }> }

const PLAN_ONE: PlanRevision = {
  revision: 1,
  review_digest: 'a'.repeat(64),
  steps: [{ id: 'fetch', intent: 'Fetch the observations' }],
}
const PLAN_TWO: PlanRevision = {
  revision: 2,
  review_digest: 'b'.repeat(64),
  steps: [{ id: 'fetch', intent: 'Fetch the observations' }, { id: 'chart', intent: 'Chart them', depends_on: ['fetch'] }],
}

function event(sequence: number, type: string, payload: Record<string, unknown>, id = `${type}-${sequence}`) {
  return {
    id,
    conversation_id: 'c1',
    run_id: 'run-1',
    sequence,
    type,
    payload,
    created_at: '2026-11-09T10:00:00Z',
  }
}

function planProposed(sequence: number, plan: PlanRevision) {
  return event(sequence, 'task.plan_proposed', {
    schema_version: 1,
    run_id: 'run-1',
    revision: plan.revision,
    mode: 'copilot',
    review_digest: plan.review_digest,
    steps: plan.steps,
  })
}

function progressEvent(sequence: number, revision: number, steps: Array<{ id: string; status: string }>) {
  return event(sequence, 'task.progress', {
    schema_version: 1,
    run_id: 'run-1',
    mode: 'copilot',
    revision,
    status: 'running',
    steps,
    skipped_steps: [],
    verified_outputs: [],
    last_disposition: 'none',
  })
}

describe('task progress store', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    setActivePinia(createPinia())
    mockSubmit.submit.mockResolvedValue({ data: { current_revision: 1, status: 'running' } } as never)
  })

  it('binds a live revision-zero clarification to its durable digest', () => {
    const store = useTaskProgressStore()
    const payload = {
      revision: 0, request_id: 'request-1', kind: 'clarification',
      prompt: 'Which source?', expected_digest: 'd'.repeat(64),
    }
    store.handleEvent(event(1, 'task.decision_requested', payload))
    expect(store.buildCommand('run-1', 'answer', 'use the morning CSV')?.expected_digest).toBe('d'.repeat(64))

    store.handleEvent(event(2, 'task.decision_requested', { ...payload, request_id: 'request-2', expected_digest: null }))
    expect(store.buildCommand('run-1', 'answer', 'use the morning CSV')).toBeNull()
  })

  it('updates only the matching open request and keeps its durable binding', () => {
    const store = useTaskProgressStore()
    const request = {
      revision: 0,
      request_id: 'request-1',
      kind: 'clarification',
      prompt: 'Which source?',
      expected_digest: 'd'.repeat(64),
      expires_at: '2026-11-12T10:00:00Z',
    }
    store.handleEvent(event(1, 'task.decision_requested', request))
    store.handleEvent(
      event(2, 'task.decision_updated', {
        revision: 0,
        request_id: 'request-1',
        kind: 'clarification',
        prompt: 'Which file in that source?',
        message_id: 'message-follow-up',
        expires_at: '2026-11-12T10:00:00Z',
      }),
    )

    const pending = store.pendingFor('run-1')
    expect(pending?.prompt).toBe('Which file in that source?')
    expect(pending?.expected_digest).toBe('d'.repeat(64))
    expect(store.buildCommand('run-1', 'answer', 'the morning CSV')?.expected_digest).toBe('d'.repeat(64))
    expect(store.cards.get('run-1')?.progress.pending_decision?.prompt).toBe('Which file in that source?')

    // An update for a request this card no longer shows never rewrites it and
    // never resurrects a settled one.
    store.handleEvent(
      event(3, 'task.decision_updated', {
        revision: 0,
        request_id: 'request-old',
        kind: 'clarification',
        prompt: 'Something else entirely?',
        message_id: 'message-old',
        expires_at: '2026-11-12T10:00:00Z',
      }),
    )
    expect(store.pendingFor('run-1')?.prompt).toBe('Which file in that source?')
  })

  it('reconnectDoesNotDuplicatePlanOrFinalMessage', async () => {
    const store = useTaskProgressStore()
    const publish = planProposed(5, PLAN_ONE)
    const progress = progressEvent(6, 1, [{ id: 'fetch', status: 'succeeded' }])

    store.handleEvent(publish)
    store.handleEvent(progress)
    // A reconnect replays the stream after a reload: the same events land
    // again, and the card shows one story, not two.
    store.handleEvent({ ...publish, id: 'replay-1' })
    store.handleEvent({ ...progress, id: 'replay-2' })
    // Older sequences never rewind the card.
    store.handleEvent({ ...progress, sequence: 4, id: 'older' })

    const card = store.cards.get('run-1')
    expect(card).toBeDefined()
    expect(card!.planRevisions.map((plan) => plan.revision)).toEqual([1])
    expect(card!.progress.revision).toBe(1)
    expect(card!.progress.steps.map((step) => step.status)).toEqual(['succeeded'])
    expect(store.submitTaskDecision)
    // Nothing a task event carries can masquerade as the run's final
    // message: the store only owns the task card, never chat messages.
    expect(mockSubmit.submit).not.toHaveBeenCalled()
  })

  it('answerAndContextBoundChatUseSameDecisionApi', async () => {
    const store = useTaskProgressStore()
    store.handleEvent(planProposed(1, PLAN_ONE))
    store.handleEvent(event(2, 'task.decision_requested', {
      schema_version: 1,
      run_id: 'run-1',
      revision: 1,
      request_id: 'request-1',
      kind: 'clarification',
      prompt: 'Which source should the chart use?',
      expires_at: '2026-11-10T00:00:00Z',
    }))

    // The button path and the composer path produce the same command: one
    // stable command id per decision and action, bound to the exact request
    // the card shows.
    const typed = store.replyToDecision('run-1', 'The CSV file from the morning shift')
    expect(typed!.action).toBe('answer')
    await store.submitTaskDecision('run-1', typed!)

    expect(mockSubmit.submit).toHaveBeenCalledTimes(1)
    const [runId, command] = mockSubmit.submit.mock.calls[0]
    expect(runId).toBe('run-1')
    expect(command).toEqual({
      client_request_id: command.client_request_id,
      request_id: 'request-1',
      plan_revision: 1,
      expected_digest: 'a'.repeat(64),
      action: 'answer',
      answer: 'The CSV file from the morning shift',
    } as TaskDecisionCommand)
    expect(store.cards.get('run-1')!.pendingDecision!.request_id).toBe('request-1')
  })

  it('unrecordedApprovalIsAskedAgainWithoutResettingProgress', async () => {
    const store = useTaskProgressStore()
    store.handleEvent(planProposed(1, PLAN_ONE))
    store.handleEvent(progressEvent(2, 1, [{ id: 'fetch', status: 'succeeded' }]))
    store.handleEvent(event(3, 'task.decision_requested', {
      schema_version: 1,
      run_id: 'run-1',
      revision: 1,
      request_id: 'request-1',
      kind: 'plan_confirmation',
      prompt: 'Confirm this plan?',
      expires_at: '2026-11-10T00:00:00Z',
    }))
    mockSubmit.submit.mockRejectedValue(({ response: { status: 0 } }) as never)

    // The approval never reached the account: the same request is asked
    // again, and completed work is not restarted.
    await store.submitTaskDecision('run-1', store.commandFor('run-1', 'confirm')!)
    const card = store.cards.get('run-1')
    expect(card!.pendingDecision!.request_id).toBe('request-1')
    expect(card!.progress.steps.map((step) => step.status)).toEqual(['succeeded'])
    expect(card!.decisionError).toBe('The choice could not be sent. The same request will be asked again.')

    const retry = store.commandFor('run-1', 'confirm')
    expect(retry!.client_request_id).toMatch(/^[0-9a-f-]{36}$/)
    await store.submitTaskDecision('run-1', retry!)
    const ids = mockSubmit.submit.mock.calls.map((call) => (call[1] as TaskDecisionCommand).client_request_id)
    expect(new Set(ids).size).toBe(1)
  })

  it('does not send a second choice while the same decision is being submitted', async () => {
    const store = useTaskProgressStore()
    store.handleEvent(planProposed(1, PLAN_ONE))
    store.handleEvent(event(2, 'task.decision_requested', {
      revision: 1, request_id: 'request-1', kind: 'plan_confirmation', prompt: 'Approve this plan?',
    }))
    let finish!: (result: { data: { status: string } }) => void
    mockSubmit.submit.mockImplementation(() => new Promise((resolve) => { finish = resolve }) as never)

    const first = store.buildCommand('run-1', 'confirm')!
    const sending = store.submitTaskDecision('run-1', first)
    expect(store.cards.get('run-1')?.submitting).toBe(true)
    expect(store.buildCommand('run-1', 'reject')).toBeNull()
    await store.submitTaskDecision('run-1', { ...first, action: 'reject' })
    expect(mockSubmit.submit).toHaveBeenCalledTimes(1)

    finish({ data: { status: 'running' } })
    await sending
    expect(store.buildCommand('run-1', 'reject')).toBeNull()
    store.handleEvent(event(3, 'task.decision_resolved', { request_id: 'request-1', revision: 1, state: 'confirmed' }))
    expect(store.cards.get('run-1')?.submitting).toBe(false)
  })

  it('keeps the durable question on a snapshot-only reload or after a partial event', () => {
    const store = useTaskProgressStore()
    store.handleEvent(planProposed(1, PLAN_ONE))
    store.handleEvent(event(2, 'task.decision_requested', {
      revision: 1, request_id: 'request-1', kind: 'clarification',
    }))
    store.handleSnapshot({ schema_version: 1, run_id: 'run-1', revision: 1,
      pending_decision: { request_id: 'request-1', plan_revision: 1, kind: 'clarification', prompt: 'Which file should I chart?' },
    })
    expect(store.cards.get('run-1')?.pendingDecision?.prompt).toBe('Which file should I chart?')
  })

  it('accepts decision resolution after a snapshot-only reload without replaying older events', () => {
    const store = useTaskProgressStore()
    store.handleSnapshot({ schema_version: 1, run_id: 'run-1', revision: 1,
      plan: PLAN_ONE, status: 'waiting',
      pending_decision: { request_id: 'request-1', plan_revision: 1, kind: 'plan_confirmation', expected_digest: 'a'.repeat(64), prompt: 'Approve?' },
    }, 10)
    store.handleEvent(event(9, 'task.decision_resolved', { request_id: 'request-1', revision: 1, state: 'confirmed' }))
    expect(store.cards.get('run-1')?.pendingDecision?.request_id).toBe('request-1')
    store.handleEvent(event(11, 'task.decision_resolved', { request_id: 'request-1', revision: 1, state: 'confirmed' }))
    expect(store.cards.get('run-1')?.pendingDecision).toBeNull()
    expect(store.cards.get('run-1')?.resolvedDecisions).toHaveLength(1)
  })

  it('keeps a replayed decision request after a snapshot-only task load', () => {
    const store = useTaskProgressStore()
    store.handleSnapshot({ schema_version: 1, run_id: 'run-replay', revision: 1,
      plan: PLAN_ONE, status: 'waiting',
      pending_decision: { request_id: 'request-1', plan_revision: 1, kind: 'plan_confirmation', expected_digest: 'a'.repeat(64), prompt: 'Approve?' },
    }, 5)
    store.handleEvent(planProposed(1, PLAN_ONE))
    store.handleEvent(event(5, 'task.decision_requested', { revision: 1, request_id: 'request-1', kind: 'plan_confirmation', prompt: 'Approve?', expires_at: '2026-11-10T00:00:00Z' }))
    expect(store.cards.get('run-replay')?.pendingDecision?.request_id).toBe('request-1')
    expect(store.buildCommand('run-replay', 'confirm')).toBeTypeOf('object')
    expect(store.cards.get('run-replay')?.currentRevision).toBe(1)
  })

  it('keeps a decision request that arrives after a cursor-less task read', () => {
    const store = useTaskProgressStore()
    // The run read is one the browser makes after the stream closed: it says
    // what the plan was, and the park had not committed yet, so it names no
    // open decision. The decision event is the next thing the browser learns.
    store.handleSnapshot({ schema_version: 1, run_id: 'run-1', revision: 1,
      plan: PLAN_ONE, status: 'running', mode: 'copilot',
    })
    store.handleEvent(planProposed(5, PLAN_ONE))
    store.handleEvent(event(6, 'task.decision_requested', {
      revision: 1, request_id: 'request-1', kind: 'plan_confirmation',
      prompt: 'Approve the plan?', expires_at: '2026-11-12T00:00:00Z',
    }))
    expect(store.cards.get('run-1')?.pendingDecision?.request_id).toBe('request-1')
    expect(store.buildCommand('run-1', 'confirm')).toBeTypeOf('object')
    expect(store.cards.get('run-1')?.currentRevision).toBe(1)
  })

  it('does not lose a replayed decision request when the task card is snapshot-only', () => {
    const store = useTaskProgressStore()
    store.handleSnapshot({ schema_version: 1, run_id: 'run-old-snapshot', revision: 1,
      plan: PLAN_ONE, status: 'waiting',
      pending_decision: { request_id: 'request-1', plan_revision: 1, kind: 'plan_confirmation', expected_digest: 'a'.repeat(64) },
    })
    store.handleEvent(planProposed(1, PLAN_ONE))
    store.handleEvent(event(5, 'task.decision_requested', { revision: 1, request_id: 'request-1', kind: 'plan_confirmation', prompt: 'Approve?', expires_at: '2026-11-10T00:00:00Z' }))
    expect(store.cards.get('run-old-snapshot')?.pendingDecision?.request_id).toBe('request-1')
    expect(store.buildCommand('run-old-snapshot', 'confirm')).toBeTypeOf('object')
  })

  it('recoveryCommandEchoesTheRecoveryDigestNotThePlanDigest', async () => {
    const store = useTaskProgressStore()
    store.handleEvent(planProposed(1, PLAN_TWO))
    store.handleEvent(event(2, 'task.decision_requested', {
      schema_version: 1,
      run_id: 'run-1',
      revision: 2,
      request_id: 'request-1',
      kind: 'recovery',
      prompt: 'The fetch may have run without completing. Choose how to carry on.',
      expires_at: '2026-11-10T00:00:00Z',
      diagnosis: {
        plan_revision: 2,
        plan_digest: 'b'.repeat(64),
        step_id: 'fetch',
        attempt: 1,
        explanation: 'The fetch ended without publishing its output.',
        unknowns: ['Whether the command finished after the stream stopped'],
        risks: ['Repeating the step may fetch the same source twice'],
        blockers: [],
        eligible_actions: ['abort', 'repeat_step', 'continue_next'] as RecoveryAction[],
        recommended_action: 'continue_next' as RecoveryAction,
        digest: 'd'.repeat(64),
      },
    }))

    const card = store.cards.get('run-1')
    const recovery = store.commandFor('run-1', 'repeat_step')
    expect(recovery!.expected_digest).toBe(card!.pendingDecision!.expected_digest)
    expect(recovery!.expected_digest).toBe('d'.repeat(64))
  })

  it('markReadOnlyIsIdempotentSoAViewWatchingTheCardStopsUpdating', () => {
    // ChatView watches the card's read-only state and marks it on every
    // change it sees. A mark that rewrote the card when nothing changed made
    // that watcher re-run forever, and the task conversation never rendered.
    const store = useTaskProgressStore()
    store.handleEvent(planProposed(1, PLAN_ONE))
    const before = store.cards.get('run-1')
    store.markReadOnly('run-1', false)
    expect(store.cards.get('run-1')).toBe(before)
    store.markReadOnly('run-1', true)
    const marked = store.cards.get('run-1')
    expect(marked).not.toBe(before)
    expect(marked!.readOnly).toBe(true)
    store.markReadOnly('run-1', true)
    expect(store.cards.get('run-1')).toBe(marked)
  })

  // --- v6 schema-2 fold legs (17B2) ---------------------------------------
  //
  // The maintained schema-2 envelopes (events/schemas.py V6_EVENT_SCHEMAS)
  // carry the SAME shared projections the reload reads produce, so a v6
  // event payload and a snapshot summary must land the same card field-for-
  // field — and the store NEVER folds the legacy lane by run here: the v6
  // lane keys its cards by task_id (chat.ts:838-842 folds schema-1 task
  // views by run_id — this lane must not inherit that identity rule).

  const taskUuid = (letter: string): string =>
    `00000000-0000-0000-0000-00000000000${letter}00-000000000000`

  // 19D item 4: ONLY the public six dimensions (allowances.py:43) ever
  // travel these fixtures — the fictional 'attempts'/'repair_cycles' words
  // are retired on the wire.
  const ALLOWANCE_ATTEMPTS = {
    dimension: 'generation_attempts',
    consumed: 1,
    reserved: 1,
    effective_limit: 3,
    hard_cap: 6,
  }
  const ALLOWANCE_CYCLES = {
    dimension: 'model_turns',
    consumed: 1,
    reserved: 0,
    effective_limit: 2,
    hard_cap: 2,
  }

  function v6Summary(letter: string, overrides: Record<string, unknown> = {}) {
    // The field-for-field TS mirror of the maintained TaskSummaryV2
    // (v6_projections.py:48) as the wire carries it.
    return {
      schema_version: 2,
      task_id: taskUuid(letter),
      origin_run_id: taskUuid('a'),
      current_run_id: taskUuid('b'),
      plan_revision: 2,
      disposition: 'partial',
      step_count: 3,
      attempt_count: 2,
      cycle_count: 1,
      source_links: ['source-artifact-1'],
      report_links: ['report-artifact-1'],
      verified_outputs: [],
      allowance_lines: [ALLOWANCE_ATTEMPTS, ALLOWANCE_CYCLES],
      pending_decision_id: null,
      ...overrides,
    }
  }

  function v6Event(sequence: number, type: string, overrides: Record<string, unknown> = {}) {
    // A schema-2 event row: the payload IS the maintained envelope (schema_version
    // 2 discriminant + the shared projection), exactly as append_schema2_event
    // stores envelope.model_dump(mode="json").
    return {
      id: `v6-event-${sequence}`,
      conversation_id: 'c1',
      run_id: taskUuid('b'),
      sequence,
      type,
      payload: { schema_version: 2, task: v6Summary('c', overrides) },
      created_at: '2026-11-12T10:00:00Z',
    }
  }

  it('folds a schema-2 task.continued envelope into the v6 card field-for-field', () => {
    const store = useTaskProgressStore()
    store.handleEvent(v6Event(1, 'task.continued'))

    // The v6 lane is keyed by task_id — the legacy run-keyed lane stays empty
    // (schema-1 handling byte-untouched, no run-guesswork linkage).
    expect(store.cardsV2.get(taskUuid('c'))).toBeDefined()
    expect(store.cards.get(taskUuid('b'))).toBeUndefined()

    const progress = store.cardsV2.get(taskUuid('c'))!.progress
    // Field-for-field against the summary the envelope carried: the attempt
    // DATA for an "attempt 2 of 3" label lives here (the label render is 17B3's).
    expect(progress.task_id).toBe(taskUuid('c'))
    expect(progress.origin_run_id).toBe(taskUuid('a'))
    expect(progress.current_run_id).toBe(taskUuid('b'))
    expect(progress.plan_revision).toBe(2)
    expect(progress.disposition).toBe('partial')
    expect(progress.step_count).toBe(3)
    expect(progress.attempt_count).toBe(2)
    expect(progress.cycle_count).toBe(1)
    expect(progress.source_links).toEqual(['source-artifact-1'])
    expect(progress.report_links).toEqual(['report-artifact-1'])
    expect(progress.verified_outputs).toEqual([])
    expect(progress.allowance_lines).toEqual([ALLOWANCE_ATTEMPTS, ALLOWANCE_CYCLES])
    expect(progress.pending_decision_id).toBeNull()
  })

  it('lands snapshot partial over the fold even after a successor delivery', () => {
    const store = useTaskProgressStore()
    // A SUCCESSFUL successor delivery moment: the run card's own read may
    // well say the run succeeded — the task lane must not inherit that.
    const taskId = taskUuid('c')
    store.handleEvent(v6Event(1, 'task.continued', { disposition: 'partial' }))
    expect(store.cardsV2.get(taskId)!.progress.disposition).toBe('partial')

    // P5 store leg: the durable word stays the display authority. The
    // snapshot lands at the reload's committed sequence AFTER the delivery
    // event (chat.ts:336-340 folds snapshot task views after replayed
    // events), and the store never rewrites the word it read.
    store.handleSnapshotTaskV2(
      {
        ...v6Summary('c', { disposition: 'partial' }),
        current_run_id: taskUuid('d'),
      },
      12,
    )
    const card = store.cardsV2.get(taskId)!
    expect(card.progress.disposition).toBe('partial')
    // The snapshot read replaced this task's folded progress entirely:
    // current run identity follows the durable read too.
    expect(card.current_run_id).toBe(taskUuid('d'))
    // Display authority stays with the durable word: a delivery never
    // upgrades the display toward 'verified', and the store NEVER guesses
    // — unknown status-shaped input would stay absent, not inferred.
    expect(card.progress.disposition).not.toBe('verified')
  })

  it('retries the v6 door with the same request ids and composer FIFO order', async () => {
    const store = useTaskProgressStore()
    const taskId = taskUuid('c')
    store.handleSnapshotTaskV2(
      { ...v6Summary('c'), pending_decision_id: taskUuid('f') },
      5,
    )

    // D2: the CALLER's command carries the ids; the store never mints and
    // never rewrites them, so a network retry re-posts the SAME logical
    // decision, and FIFO order stays what the composer issued.
    const command = {
      schema_version: 2,
      client_request_id: taskUuid('e'),
      request_id: taskUuid('f'),
      session_id: taskUuid('g'),
      epoch: 1,
      task_id: taskId,
      originating_run_id: taskUuid('a'),
      plan_revision: 2,
      expected_digest: 'd'.repeat(64),
      allowance_revision: 0,
      action: 'continue_execution',
    }
    decisionV2Submit.mockRejectedValue(({ response: { status: 0 } }) as never)
    await store.submitTaskDecisionV2(taskId, command)
    decisionV2Submit.mockResolvedValue({
      schema_version: 2,
      request_id: taskUuid('f'),
      task_id: taskId,
      originating_run_id: taskUuid('a'),
      resuming_run_id: taskUuid('b'),
      grant_id: taskUuid('h'),
      allowance_revision: 1,
      task: { ...v6Summary('c'), pending_decision_id: null },
    } as never)
    await store.submitTaskDecisionV2(taskId, command)

    const posts = decisionV2Submit.mock.calls
    expect(posts.map((call) => call[0])).toEqual([taskId, taskId])
    const postedIds = posts.map((call) => (call[1] as typeof command).request_id)
    const clientIds = posts.map((call) => (call[1] as typeof command).client_request_id)
    expect(new Set(postedIds).size).toBe(1)
    expect(new Set(clientIds).size).toBe(1)
    expect(postedIds).toEqual([taskUuid('f'), taskUuid('f')])
    expect(clientIds).toEqual([taskUuid('e'), taskUuid('e')])
  })

  // 19D: the applied v6 RESULT lands on the card (the door's own read-back),
  // bindings hydrate ONLY from the authenticated snapshot read, and a read
  // without an open decision re-binds the card to NOTHING (the older
  // binding never claims past its request).
  it('records the applied v6 result and hydrates/re-binds the decision binding', async () => {
    const store = useTaskProgressStore()
    const taskId = taskUuid('c')
    store.handleSnapshotTaskV2(
      { ...v6Summary('c'), pending_decision_id: taskUuid('f') },
      5,
    )
    const binding = {
      schema_version: 2,
      request: {
        schema_version: 2,
        request_id: taskUuid('f'),
        task_id: taskId,
        origin_run_id: taskUuid('a'),
        kind: 'execution_continuation',
        state: 'open',
        plan_revision: 2,
        expected_digest: 'd'.repeat(64),
        expires_at: '2026-12-01T00:00:00Z',
      },
      session_id: taskUuid('g'),
      epoch: 1,
      allowance_revision: 1,
    }
    store.handleSnapshotTaskDecisionV2(binding, 5)
    expect(store.cardsV2.get(taskId)!.decisionBinding).toEqual(binding)

    const applied = {
      schema_version: 2,
      request_id: taskUuid('f'),
      task_id: taskId,
      originating_run_id: taskUuid('a'),
      resuming_run_id: taskUuid('b'),
      grant_id: taskUuid('h'),
      allowance_revision: 2,
      task: { ...v6Summary('c'), pending_decision_id: null },
    }
    decisionV2Submit.mockReset().mockResolvedValue(applied as never)
    await store.submitTaskDecisionV2(
      taskId,
      {
        schema_version: 2,
        client_request_id: taskUuid('e'),
        request_id: taskUuid('f'),
        session_id: taskUuid('g'),
        epoch: 1,
        task_id: taskId,
        originating_run_id: taskUuid('a'),
        plan_revision: 2,
        expected_digest: 'd'.repeat(64),
        allowance_revision: 1,
        action: 'continue_execution',
      },
    )
    const card = store.cardsV2.get(taskId)!
    // The RESULT is recorded (its grant_id confirms only this applied
    // decision) — and the applied read replaced the card's progress.
    expect(card.lastResult).toEqual(applied)
    expect(card.progress.pending_decision_id).toBeNull()

    // A later authenticated read with NOTHING open re-binds to nothing.
    store.handleSnapshotTaskV2({ ...v6Summary('c'), pending_decision_id: null }, 9)
    expect(store.cardsV2.get(taskId)!.decisionBinding).toBeNull()
  })

  // O-2.4 (17B4): the FIFO pin above posted ONE logical decision twice, so
  // its first args were identical and a swap could not be caught. This leg
  // posts TWO DISTINCT decisions (different task ids, different request
  // ids) interleaved with a network retry of the first: call order must
  // equal submission order, and each retry repeats its own ids exactly —
  // never another decision's (D2).
  it('keeps two distinct v6 decisions in composer FIFO order and repeats a retry ids exactly', async () => {
    const store = useTaskProgressStore()
    const firstTask = taskUuid('c')
    const secondTask = taskUuid('i')
    const firstRequest = taskUuid('f')
    const secondRequest = taskUuid('j')
    const firstClient = taskUuid('e')
    const secondClient = taskUuid('k')
    // Each card's durable read names its OWN open request: the door admits
    // a command only for the request the card shows.
    store.handleSnapshotTaskV2(
      { ...v6Summary('c'), pending_decision_id: firstRequest },
      5,
    )
    store.handleSnapshotTaskV2(
      { ...v6Summary('i'), pending_decision_id: secondRequest },
      7,
    )

    // The CALLER's commands carry the ids; the store never mints them.
    const firstCommand = {
      schema_version: 2,
      client_request_id: firstClient,
      request_id: firstRequest,
      session_id: taskUuid('g'),
      epoch: 1,
      task_id: firstTask,
      originating_run_id: taskUuid('a'),
      plan_revision: 2,
      expected_digest: 'd'.repeat(64),
      allowance_revision: 0,
      action: 'continue_execution',
    }
    const secondCommand = {
      ...firstCommand,
      client_request_id: secondClient,
      request_id: secondRequest,
      task_id: secondTask,
    }

    // Composer order: decision 1, then decision 2 — and decision 1's post
    // is REFUSED by the network, so its retry lands last. The response
    // mocks are set per post: the first attempt fails, the two posts that
    // land carry their own decision's read-back.
    decisionV2Submit.mockRejectedValue(({ response: { status: 0 } }) as never)
    await store.submitTaskDecisionV2(firstTask, firstCommand)
    decisionV2Submit.mockResolvedValue(
      {
        schema_version: 2,
        request_id: secondRequest,
        task_id: secondTask,
        originating_run_id: taskUuid('a'),
        resuming_run_id: taskUuid('b'),
        grant_id: taskUuid('h'),
        allowance_revision: 1,
        task: { ...v6Summary('i'), pending_decision_id: null },
      } as never,
    )
    await store.submitTaskDecisionV2(secondTask, secondCommand)
    decisionV2Submit.mockResolvedValue(
      {
        schema_version: 2,
        request_id: firstRequest,
        task_id: firstTask,
        originating_run_id: taskUuid('a'),
        resuming_run_id: taskUuid('b'),
        grant_id: taskUuid('h'),
        allowance_revision: 1,
        task: { ...v6Summary('c'), pending_decision_id: null },
      } as never,
    )
    await store.submitTaskDecisionV2(firstTask, firstCommand)

    const posts = decisionV2Submit.mock.calls
    expect(posts).toHaveLength(3)
    // FIFO: distinct first args ⇒ a swap or a dropped post is detectable.
    expect(posts.map((call) => call[0])).toEqual([firstTask, secondTask, firstTask])
    const requestIds = posts.map((call) => (call[1] as typeof firstCommand).request_id)
    const clientIds = posts.map((call) => (call[1] as typeof firstCommand).client_request_id)
    // Retry identity stays the caller's: the retry of decision 1 repeats
    // ITS ids — never decision 2's — and the two decisions stay distinct.
    expect(requestIds).toEqual([firstRequest, secondRequest, firstRequest])
    expect(clientIds).toEqual([firstClient, secondClient, firstClient])
    expect(new Set(requestIds).size).toBe(2)
    expect(new Set(clientIds).size).toBe(2)
    // Both decisions recovered their recorded state: the retry of the
    // refused post left no error on either card.
    expect(store.cardsV2.get(firstTask)!.decisionError).toBeNull()
    expect(store.cardsV2.get(secondTask)!.decisionError).toBeNull()
  })

  // RETITLED (17B4, O-2.2): this leg is the STORE-SURFACE companion — the
  // blocker record is hand-placed on the display slot (no maintained surface
  // delivers a schema-2 pending-decision record yet, 17B2 deviation 6), so
  // what it honestly pins is that a record already ON the slot keeps its
  // words and ids byte-identical through the store, plus the waiting
  // linkage from the snapshot read. The hostile bytes THROUGH THE FOLD —
  // hostile input entering inside a schema-2 envelope, not a hand-placed
  // card — is the fold-through leg below.
  it('keeps a hand-placed blocker display slot byte-for-byte at the store surface', () => {
    const store = useTaskProgressStore()
    const taskId = taskUuid('c')
    store.handleSnapshotTaskV2(
      { ...v6Summary('c'), pending_decision_id: taskUuid('f') },
      5,
    )
    // A blocker's reason is durable public words (SessionBlockerSummary in
    // runs/sessions/projections.py:54): the store NEVER sanitizes or
    // interprets strings — inertness is 17B3's render contract. Once a
    // record sits on the display slot its words stay byte-for-byte at the
    // store surface: no escaping, no stripping, no reinterpretation.
    const blocker: SessionBlockerSummary = {
      id: 'blocker-1',
      request_id: taskUuid('f'),
      reason: '<img onerror=alert(1) on src=x>',
      configuration_digest: 'c'.repeat(64),
      expires_at: '2026-11-13T10:00:00Z',
      connector_kind: 'brave',
      connector_visibility: 'global',
      connector_revision: 1,
      connector_id: 'connector-1',
    }
    store.cardsV2.set(taskId, { ...store.cardsV2.get(taskId)!, pendingDecision: blocker })

    const card = store.cardsV2.get(taskId)!
    expect(card.progress.pending_decision_id).toBe(taskUuid('f'))
    // The words survive the fold as TEXT: same characters, same order, no
    // escaping, nothing stripped.
    expect(card.pendingDecision!.reason).toBe('<img onerror=alert(1) on src=x>')
    expect(card.pendingDecision!.request_id).toBe(taskUuid('f'))
  })

  it('carries hostile source-link bytes THROUGH THE FOLD into the v6 card as text', () => {
    const store = useTaskProgressStore()
    const taskId = taskUuid('c')
    // O-2.2 (17B4): the hostile literal enters INSIDE a schema-2
    // `task.continued` envelope — the projection's real string field
    // `source_links` (string[], v6_projections.py:48) — never hand-placed
    // on a card. The fold copies the projection as-is, so the card must
    // carry the bytes exactly.
    const hostile = '<img onerror=alert(1) on src=x>'
    const sourceLinks = [hostile, 'source-artifact-1']
    store.handleEvent(v6Event(1, 'task.continued', { source_links: sourceLinks }))

    const progress = store.cardsV2.get(taskId)!.progress
    // Byte-for-byte: the hostile ENTRY itself crossed the fold untouched —
    // identity pinned as the raw runtime === (read outside the expect
    // chain), so it is not expect()'s object semantics; same characters,
    // same order, no escape, nothing stripped, nothing split. The array
    // CONTAINER copy by the shallow projection fold is deliberately NOT
    // claimed — the bytes are the contract (17A payload authority), and
    // the entry-level pin below is the strongest byte claim.
    const sameHostileEntry = progress.source_links[0] === hostile
    expect(sameHostileEntry).toBe(true)
    expect(progress.source_links).toEqual([hostile, 'source-artifact-1'])
    expect(progress.source_links[0].includes('<img')).toBe(true)
    expect(progress.source_links[0].includes('&lt;')).toBe(false)
    // Adjacent projection fields stay exactly what the envelope said: the
    // hostile entry never disturbed the sibling links or the durable read.
    expect(progress.report_links).toEqual(['report-artifact-1'])
    expect(progress.pending_decision_id).toBeNull()
  })

  it('tolerates an unknown schema-2 task lane without throwing', () => {
    const store = useTaskProgressStore()
    store.handleEvent(v6Event(1, 'task.continued'))
    const before = store.cardsV2.get(taskUuid('c'))
    // task.repair_exhausted is in the maintained V6_EVENT_SCHEMAS mapping
    // (schemas.py:244) but has NO emitter (17A-1 open): the fold must
    // tolerate the NAME without throwing and leave the card intact.
    let failure: unknown
    try {
      store.handleEvent({ ...v6Event(2, 'task.repair_exhausted'), id: 'never-emitted-1' })
    } catch (thrown: unknown) {
      failure = thrown
    }
    expect(failure).toBeUndefined()
    expect(store.cardsV2.get(taskUuid('c'))).toBe(before)
    expect(store.cardsV2.size).toBe(1)
    // A malformed schema-2 envelope (no projection at all) must not throw
    // either — the fold claims nothing it cannot read.
    let secondFailure: unknown
    try {
      store.handleEvent({ ...v6Event(3, 'task.unmapped_lane'), id: 'no-projection-1', payload: { schema_version: 2 } })
    } catch (thrown: unknown) {
      secondFailure = thrown
    }
    expect(secondFailure).toBeUndefined()
    expect(store.cardsV2.get(taskUuid('c'))).toBe(before)
  })

  // O-2.3 (17B4), end-to-end honesty for the dormant name: through the
  // CHAT fold (processDurableEvent — the entry that writes laneTaskIds),
  // a schema-2 `task.repair_exhausted` envelope still runs the linkage
  // step before the store's claim-nothing branch. The honest claim: no
  // throw, the taskProgress side claims NOTHING (the folded card keeps
  // its Map identity/size — no mutation), and any linkage metadata
  // written comes ONLY from the ids the envelope NAMES (row run_id,
  // summary current/origin run ids → summary task_id), never
  // guesswork.
  it('routes a dormant schema-2 name through the chat fold: linkage from named ids, card claims nothing', () => {
    const chat = useChatStore()
    const store = useTaskProgressStore()
    const taskId = taskUuid('c')
    // Seed the card through the store's own live name so everything the
    // chat path below claims comes from the dormant envelope alone.
    store.handleEvent(v6Event(1, 'task.continued'))
    const before = store.cardsV2.get(taskId)
    expect(before).toBeDefined()

    let failure: unknown
    try {
      chat.processDurableEvent({ ...v6Event(2, 'task.repair_exhausted'), id: 'never-emitted-1' })
    } catch (thrown: unknown) {
      failure = thrown
    }
    expect(failure).toBeUndefined()

    // The taskProgress side stays untouched: same lane size, and the
    // card is the SAME object — the fold did not even rewrite it.
    expect(store.cardsV2.get(taskId)).toBe(before)
    expect(store.cardsV2.size).toBe(1)

    // Linkage metadata written by the dormant envelope, derived from its
    // NAMED ids only: v6Event names row run and current run (both
    // taskUuid('b')) and origin taskUuid('a'), all → taskUuid('c').
    // The inner map holds EXACTLY those two run keys, and a run the
    // envelope never names stays unlinked — no association is guessed.
    const lanes = chat.laneTaskIds.get('c1')
    expect(lanes?.size ?? 0).toBe(2)
    expect(chat.taskLaneFor('c1', taskUuid('b'))).toBe(taskId)
    expect(chat.taskLaneFor('c1', taskUuid('a'))).toBe(taskId)
    expect(chat.taskLaneFor('c1', taskUuid('d'))).toBeNull()
  })

  it('rejects an out-of-order stale snapshot response before it rewinds the card', () => {
    const store = useTaskProgressStore()
    const taskId = taskUuid('c')
    // NEWER authenticated read lands first: sequence 9, open request f, and
    // the binding hydrated from that same read.
    store.handleSnapshotTaskV2(
      { ...v6Summary('c'), pending_decision_id: taskUuid('f') },
      9,
    )
    const binding = {
      schema_version: 2,
      request: {
        schema_version: 2,
        request_id: taskUuid('f'),
        task_id: taskId,
        origin_run_id: taskUuid('a'),
        kind: 'execution_continuation',
        state: 'open',
        plan_revision: 2,
        expected_digest: 'd'.repeat(64),
        expires_at: '2026-12-01T00:00:00Z',
      },
      session_id: taskUuid('g'),
      epoch: 1,
      allowance_revision: 1,
    }
    store.handleSnapshotTaskDecisionV2(binding, 9)
    expect(store.cardsV2.get(taskId)!.decisionBinding).toEqual(binding)

    // An OLDER asynchronous response arrives AFTER it (cursor 6 < 9): it must
    // change NOTHING — rejecting it BEFORE mutating either surface keeps the
    // newer progress, the newer open request, the newer binding and the newer
    // sequence (no Math.max-repair while state rewinds).
    store.handleSnapshotTaskV2(
      { ...v6Summary('c'), pending_decision_id: taskUuid('d'), disposition: 'pending' },
      6,
    )
    store.handleSnapshotTaskDecisionV2(
      { ...binding, request: { ...binding.request, request_id: taskUuid('d') } },
      6,
    )
    const card = store.cardsV2.get(taskId)!
    expect(card.sequence).toBe(9)
    expect(card.progress.pending_decision_id).toBe(taskUuid('f'))
    expect(card.progress.disposition).toBe('partial')
    expect(card.decisionBinding).toEqual(binding)
    // The door stays honest: a command builds for the NEWER open request only,
    // never for the one the stale response named.
    const fresh = store.v6CommandFor(taskId, 'continue_execution', null)
    expect(fresh).toEqual(expect.objectContaining({ request_id: taskUuid('f') }))

    // 19D fix 2 (Important 4): the SAME rejection also freezes GROUPING —
    // THROUGH `foldSnapshotV2Surfaces`. The newer response first names its
    // run→task linkage; an OLDER async response naming DIFFERENT runs must
    // leave the lane linkage — and therefore the RunCard's task-group
    // association — exactly unchanged while the newer card state stays.
    const chat = useChatStore()
    chat.foldSnapshotV2Surfaces(
      'stale-1',
      {
        conversation_id: 'stale-1',
        sequence: 9,
        events: [],
        session: null,
        task_summaries: {
          [taskId]: { ...v6Summary('c'), current_run_id: taskUuid('b'), origin_run_id: taskUuid('a') },
        },
        task_decisions: {},
      } as never,
    )
    expect(chat.taskLaneFor('stale-1', taskUuid('b'))).toBe(taskId)
    expect(chat.taskLaneFor('stale-1', taskUuid('a'))).toBe(taskId)
    chat.foldSnapshotV2Surfaces(
      'stale-1',
      {
        conversation_id: 'stale-1',
        sequence: 6,
        events: [],
        session: null,
        task_summaries: {
          [taskId]: { ...v6Summary('c'), current_run_id: taskUuid('d'), origin_run_id: taskUuid('e') },
        },
        task_decisions: {},
      } as never,
    )
    // The rejected older response changed NOTHING: the runs it named stay
    // unlinked, the accepted grouping stays exactly as the newer read drew
    // it, and the card's bound cursor never rewound.
    expect(chat.taskLaneFor('stale-1', taskUuid('d'))).toBeNull()
    expect(chat.taskLaneFor('stale-1', taskUuid('e'))).toBeNull()
    expect(chat.taskLaneFor('stale-1', taskUuid('b'))).toBe(taskId)
    expect(chat.laneTaskIds.get('stale-1')?.size ?? 0).toBe(2)
    expect(store.cardsV2.get(taskId)!.sequence).toBe(9)
  })

  it('clears the in-flight flag on a successful submission and admits the NEXT bound decision', async () => {
    // 19D fix 2 (Important 2): in-flight state must NOT survive a resolved
    // submission — a later decision on the SAME task must become usable.
    const store = useTaskProgressStore()
    const taskId = taskUuid('c')
    store.handleSnapshotTaskV2(
      { ...v6Summary('c'), pending_decision_id: taskUuid('f') },
      5,
    )
    const bindingOne = {
      schema_version: 2,
      request: {
        schema_version: 2,
        request_id: taskUuid('f'),
        task_id: taskId,
        origin_run_id: taskUuid('a'),
        kind: 'execution_continuation',
        state: 'open',
        plan_revision: 2,
        expected_digest: 'd'.repeat(64),
        expires_at: '2026-12-01T00:00:00Z',
      },
      session_id: taskUuid('g'),
      epoch: 1,
      allowance_revision: 1,
    }
    store.handleSnapshotTaskDecisionV2(bindingOne, 5)

    // The door read-back says the task is NOW waiting on a NEW request — the
    // next decision the reader will face.
    const applied = {
      schema_version: 2,
      request_id: taskUuid('f'),
      task_id: taskId,
      originating_run_id: taskUuid('a'),
      resuming_run_id: taskUuid('b'),
      grant_id: taskUuid('h'),
      allowance_revision: 2,
      task: { ...v6Summary('c'), pending_decision_id: taskUuid('j') },
    }
    decisionV2Submit.mockReset().mockResolvedValue(applied as never)
    const first = store.v6CommandFor(taskId, 'continue_execution', null)
    expect(first).toEqual(expect.objectContaining({ action: 'continue_execution', request_id: taskUuid('f') }))
    await store.submitTaskDecisionV2(taskId, first!)

    const settled = store.cardsV2.get(taskId)!
    // The submission resolved SUCCESSFULLY: the in-flight flag is cleared —
    // it stays true only while actually awaiting a response.
    expect(settled.submitting).toBe(false)
    expect(settled.lastResult).toEqual(applied)
    expect(settled.progress.pending_decision_id).toBe(taskUuid('j'))

    // The NEXT decision on the same task hydrates and is USABLE: the store
    // returns a non-null command and a second post lands (retry discipline
    // unchanged — its own ids).
    store.handleSnapshotTaskDecisionV2({
      ...bindingOne,
      request: { ...bindingOne.request, request_id: taskUuid('j') },
    })
    const second = store.v6CommandFor(taskId, 'stop_task', null)
    expect(second).toEqual(expect.objectContaining({ action: 'stop_task', request_id: taskUuid('j') }))
    // NOTE: NO mockReset here — the call count must stay cumulative so the
    // SECOND post landing is observable (retry discipline unchanged — its own ids).
    decisionV2Submit.mockResolvedValue(
      {
        ...applied,
        request_id: taskUuid('j'),
        allowance_revision: 3,
        task: { ...v6Summary('c'), pending_decision_id: null },
      } as never,
    )
    await store.submitTaskDecisionV2(taskId, second!)
    expect(decisionV2Submit.mock.calls).toHaveLength(2)
    expect(store.cardsV2.get(taskId)!.submitting).toBe(false)
  })
})
