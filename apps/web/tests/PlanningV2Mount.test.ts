import { describe, expect, it, beforeEach, vi } from 'vitest'
import { nextTick } from 'vue'
import { mountWithRouter } from './helpers/mountWithRouter'
import ChatView from '@/views/ChatView.vue'
import { useChatStore } from '@/stores/chat'
import { useTaskProgressStore } from '@/stores/taskProgress'
import api, { conversationsApi, projectsApi, runsApi, submitTaskDecisionV2 } from '@/services/api'
import {
  apiError,
  fixtureConversations,
  healthyChatApiGet,
} from './helpers/chatFixtures'
import type {
  PythonReportSummaryV2,
  SessionSummaryV1,
  TaskCardStateV2,
  TaskDecisionBindingV2,
  TaskSummaryV2,
} from '@/types'

// 19D mount pins: the v6 cards reach the REAL ChatView tree — the session
// card mounts from the folded `sessionCards`, the task-group labels come
// from the store's NAMED linkage (audit run cards stay their own entries),
// a v6 decision is reachable from the actual stream and run-card child
// call sites and only a hydrated decision binding can reach the door
// (missing/stale bindings build nothing), a retry of the same logical
// request re-sends the identical command, and the python outcome EVENT
// fold equals the operation-page RELOAD field-for-field — including the
// exit word and its completion certainty (P15: event vs snapshot agree).
vi.mock('@/services/api', () => ({
  default: { get: vi.fn(), post: vi.fn() },
  authApi: { login: vi.fn(), register: vi.fn(), logout: vi.fn() },
  projectsApi: {
    list: vi.fn(), create: vi.fn(), rename: vi.fn(), archive: vi.fn(), restore: vi.fn(),
  },
  conversationsApi: { list: vi.fn(), get: vi.fn(), archive: vi.fn(), restore: vi.fn() },
  connectorsApi: {
    listProjectConnectors: vi.fn(),
    getProjectDefault: vi.fn(),
    setProjectDefault: vi.fn(),
    getProjectCapabilities: vi.fn(),
    getSetupContext: vi.fn(),
    listGlobalConnectors: vi.fn(),
  },
  runsApi: {
    submitTurn: vi.fn(),
    submitMessage: vi.fn().mockResolvedValue({
      data: {
        message_id: 'msg-reply-1',
        disposition: 'clarification',
        status: 'attached',
        run_id: 'run-ask',
        request_id: 'request-ask',
      },
    }),
    cancelRun: vi.fn(),
    getSnapshot: vi.fn(),
    getRun: vi.fn(),
    // 19D fix 1 (Minor): the authenticated operation-page read the maintained
    // hydration path performs (runsApi.getOperations → mergeToolOperations).
    getOperations: vi.fn(),
  },
  taskDecisionApi: { submit: vi.fn() },
  artifactsApi: { list: vi.fn(), download: vi.fn(), delete: vi.fn() },
  workspaceApi: {
    get: vi.fn(),
    readFile: vi.fn(),
  },
  // The v6 submission door — declared so the mount lanes can watch the
  // store's call-time resolution through the api module.
  submitTaskDecisionV2: vi.fn(),
}))

const mockConversationsApi = vi.mocked(conversationsApi)
const mockApi = vi.mocked(api)
const mockSubmitV2 = vi.mocked(submitTaskDecisionV2)
const wait = 3000

const TASK_ID = '11111111-1111-1111-1111-111111111111'
const ORIGIN_RUN = '22222222-2222-2222-2222-222222222222'
const SUCCESSOR_RUN = '33333333-3333-3333-3333-333333333333'
const OPEN_REQUEST = '44444444-4444-4444-4444-444444444444'
const SESSION_ID = '55555555-5555-5555-5555-555555555555'

// Only the PUBLIC six dimensions ever appear in these fixtures (19D item 4
// — the fictional `attempts`/`repair_cycles` words are retired).
function v6Summary(): TaskSummaryV2 {
  return {
    schema_version: 2,
    task_id: TASK_ID,
    origin_run_id: ORIGIN_RUN,
    current_run_id: SUCCESSOR_RUN,
    plan_revision: 2,
    disposition: 'partial',
    step_count: 3,
    attempt_count: 2,
    cycle_count: 1,
    source_links: ['source-artifact-1'],
    report_links: ['report-artifact-1'],
    verified_outputs: [],
    allowance_lines: [
      { dimension: 'generation_attempts', consumed: 1, reserved: 1, effective_limit: 3, hard_cap: 6 },
      { dimension: 'model_turns', consumed: 1, reserved: 0, effective_limit: 2, hard_cap: 2 },
    ],
    pending_decision_id: OPEN_REQUEST,
  }
}

function decisionBinding(): TaskDecisionBindingV2 {
  // The authenticated snapshot's binding (TaskDecisionBindingV2): the
  // persisted request row's public read plus the session identity fields
  // the read carried ONLY from the row's validated allowlist.
  return {
    schema_version: 2,
    request: {
      schema_version: 2,
      request_id: OPEN_REQUEST,
      task_id: TASK_ID,
      origin_run_id: ORIGIN_RUN,
      kind: 'execution_continuation',
      state: 'open',
      plan_revision: 2,
      expected_digest: 'd'.repeat(64),
      expires_at: '2026-11-13T10:00:00Z',
    },
    session_id: SESSION_ID,
    epoch: 3,
    allowance_revision: 7,
  }
}

function sessionSummary(): SessionSummaryV1 {
  return {
    schema_version: 1,
    session_id: SESSION_ID,
    epoch: 3,
    status: 'waiting',
    run_id: SUCCESSOR_RUN,
    task_id: TASK_ID,
    blocker: {
      id: 'blocker-1',
      request_id: OPEN_REQUEST,
      reason: 'The connector needs a search before this step can carry on.',
      configuration_digest: 'c'.repeat(64),
      expires_at: '2026-11-13T10:00:00Z',
      connector_kind: 'brave',
      connector_visibility: 'global',
      connector_revision: 1,
      connector_id: 'connector-1',
    },
  }
}

describe('PlanningV2Mount', () => {
  beforeEach(() => {
    document.body.innerHTML = ''
    localStorage.clear()
    vi.clearAllMocks()
    vi.mocked(projectsApi).list.mockResolvedValue({
      data: [{ id: 'project-1', name: 'Production' }],
    } as never)
    mockApi.get.mockImplementation(
      (async (url: string) => healthyChatApiGet(url)) as never,
    )
    mockConversationsApi.list.mockImplementation(async (state = 'active') => ({
      data: fixtureConversations
        .filter((conversation) => state === 'active' || conversation.archived_at)
        .map((conversation) => ({ ...conversation })),
    } as never))
    mockConversationsApi.get.mockImplementation(async (id: string) => {
      const conversation = fixtureConversations.find((item) => item.id === id)
      if (!conversation) throw apiError('Conversation not found')
      return { data: { ...conversation } } as never
    })
  })

  it('mounts the session card and the v6 lane in the actual ChatView tree', async () => {
    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    const chat = useChatStore()
    chat.messages = [
      { id: 'ask', role: 'user', content: 'Chart the weather', conversation_id: 'c1', run_id: ORIGIN_RUN, created_at: '2026-11-01T00:00:00Z' },
    ]
    chat.runCards.set('c1', {
      run_id: SUCCESSOR_RUN, status: 'waiting_input', started_at: null, ended_at: null, usage: null,
      model: null, attempts: [], error_code: null, error_message: null,
    } as never)
    chat.foldSnapshotV2Surfaces(
      'c1',
      {
        conversation_id: 'c1',
        sequence: 9,
        events: [],
        session: sessionSummary(),
        task_summaries: { [TASK_ID]: v6Summary() },
        task_decisions: { [TASK_ID]: decisionBinding() },
      },
    )
    await vi.waitFor(
      () => {
        expect(wrapper.find('[data-testid="session-status"]').exists()).toBe(true)
      },
      { timeout: wait },
    )

    // The session is visible in the ACTUAL ChatView tree, in the record's
    // own words — never an inferred status.
    expect(wrapper.find('[data-testid="session-status"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="session-status-word"]').text()).toBe('Waiting')
    expect(wrapper.get('[data-testid="session-blocker-reason"]').text()).toContain('connector needs a search')

    // One task group: BOTH the origin-anchored timeline entry and the
    // successor run's audit card name the SAME task group from the store's
    // NAMED linkage — the audit card stays its own entry with its own run.
    expect(wrapper.get('[data-testid="task-lane-v6"]').text()).toBe(`Task ${TASK_ID} · waiting`)
    expect(wrapper.get('[data-testid="run-lane-task"]').text()).toBe(`Task group ${TASK_ID}`)

    // The v6 decision is reachable from the actual stream child call site:
    // a click on the card's own choice builds ONLY from the hydrated
    // binding and reaches the maintained door.
    const choice = wrapper.get('[data-testid="task-decision-v6-choice-continue_execution"]')
    await choice.trigger('click')
    expect(mockSubmitV2.mock.calls).toHaveLength(1)
    expect(mockSubmitV2.mock.calls[0][0]).toBe(TASK_ID)
    expect(mockSubmitV2.mock.calls[0][1]).toMatchObject({
      schema_version: 2,
      request_id: OPEN_REQUEST,
      session_id: SESSION_ID,
      epoch: 3,
      task_id: TASK_ID,
      originating_run_id: ORIGIN_RUN,
      plan_revision: 2,
      expected_digest: 'd'.repeat(64),
      allowance_revision: 7,
      action: 'continue_execution',
    })
    wrapper.unmount()
  })

  it('the composer yes sends no v6 command and no door post', async () => {
    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    const chat = useChatStore()
    chat.messages = [
      { id: 'ask', role: 'user', content: 'Chart the weather', conversation_id: 'c1', run_id: ORIGIN_RUN, created_at: '2026-11-01T00:00:00Z' },
    ]
    chat.runCards.set('c1', {
      run_id: SUCCESSOR_RUN, status: 'waiting_input', started_at: null, ended_at: null, usage: null,
      model: null, attempts: [], error_code: null, error_message: null,
    } as never)
    chat.foldSnapshotV2Surfaces(
      'c1',
      {
        conversation_id: 'c1',
        sequence: 9,
        events: [],
        session: sessionSummary(),
        task_summaries: { [TASK_ID]: v6Summary() },
        task_decisions: { [TASK_ID]: decisionBinding() },
      },
    )
    await vi.waitFor(
      () => {
        expect(wrapper.find('[data-testid="session-status"]').exists()).toBe(true)
      },
      { timeout: wait },
    )

    const composer = wrapper.get('[data-testid="composer"]')
    const textarea = wrapper.get('textarea')
    await textarea.setValue('yes')
    await composer.trigger('submit')
    // A typed "yes" travels the composer's own admission path: it never
    // consumes a bound continuation.
    expect(mockSubmitV2.mock.calls).toHaveLength(0)
    wrapper.unmount()
  })

  it('hydrates bindings from the snapshot read and builds v6 commands from them only', () => {
    const store = useTaskProgressStore()
    store.handleSnapshotTaskV2(v6Summary(), 9)
    store.handleSnapshotTaskDecisionV2(decisionBinding(), 9)
    const card = store.cardsV2.get(TASK_ID)!
    expect(card.decisionBinding).toEqual(decisionBinding())

    const first = store.v6CommandFor(TASK_ID, 'continue_execution', null)
    expect(first).toEqual(expect.objectContaining({
      schema_version: 2,
      request_id: OPEN_REQUEST,
      session_id: SESSION_ID,
      epoch: 3,
      task_id: TASK_ID,
      originating_run_id: ORIGIN_RUN,
      plan_revision: 2,
      expected_digest: 'd'.repeat(64),
      allowance_revision: 7,
      action: 'continue_execution',
    }))
    expect(first!.client_request_id).toMatch(/^[0-9a-f-]{36}$/i)

    // A retry of the same logical request/action re-uses the cached
    // client id: the retried command is identical (retried == first).
    const retried = store.v6CommandFor(TASK_ID, 'continue_execution', null)
    expect(retried).toEqual(first as unknown)
    expect(retried!.client_request_id).toBe(first!.client_request_id)

    // Missing binding cannot submit: a card whose durable read names an
    // open request but carries no hydrated binding builds nothing.
    store.handleSnapshotTaskV2({ ...v6Summary(), task_id: '66666666-6666-6666-6666-666666666666' }, 9)
    expect(
      store.v6CommandFor('66666666-6666-6666-6666-666666666666', 'stop_task', null),
    ).toBeNull()

    // A stale binding is refused the same way: the snapshot read says a
    // DIFFERENT request is open, so the older binding claims nothing.
    store.handleSnapshotTaskV2(
      { ...v6Summary(), pending_decision_id: '77777777-7777-7777-7777-777777777777' },
      12,
    )
    store.handleSnapshotTaskDecisionV2(decisionBinding(), 12)
    expect(store.v6CommandFor(TASK_ID, 'continue_execution', null)).toBeNull()

    // Text actions need their bounded text: the CURRENT read plus its
    // binding admit guidance only with the text itself.
    store.handleSnapshotTaskV2(v6Summary(), 15)
    store.handleSnapshotTaskDecisionV2(decisionBinding(), 15)
    expect(store.v6CommandFor(TASK_ID, 'provide_guidance', null)).toBeNull()
    const guided = store.v6CommandFor(TASK_ID, 'provide_guidance', 'chart the daily readings')
    expect(guided).toEqual(expect.objectContaining({ answer: 'chart the daily readings' }))
  })

  it('folds the python outcome event and rehydrates it from a mocked authenticated operation read', async () => {
    const chat = useChatStore()
    const report: PythonReportSummaryV2 = {
      schema_version: 2,
      report_id: '88888888-8888-8888-8888-888888888888',
      operation_id: 'operation-1',
      status: 'failed',
      error_code: 'python_exception',
      source_links: ['source-artifact-1'],
      report_links: ['report-artifact-1'],
      verified: false,
      completion_observed: true,
      exit_code: 2,
    }
    const hydrated: import('@/types').ToolOperationSummary = {
      id: 'operation-1',
      run_id: SUCCESSOR_RUN,
      conversation_id: 'c1',
      logical_call_id: 'call-1',
      capability_id: 'python_execute',
      capability_version: '1.0.0',
      manifest_digest: 'a'.repeat(64),
      status: 'failed',
      error_code: 'python_exception',
      error: null,
      result: null,
      artifacts: [],
      attempts: [],
      created_at: '2026-11-12T09:00:00Z',
      updated_at: '2026-11-12T09:00:00Z',
      finished_at: '2026-11-12T10:00:00Z',
    }
    chat.toolOperationsByConversation.clear()
    const opsRead = vi.mocked(runsApi).getOperations

    // HYDRATION THROUGH THE MAINTAINED PATH (19D fix 1, Minor): the operation
    // lands through the authenticated operation-page read the live UI
    // actually performs (hydrateRunOperations → runsApi.getOperations →
    // mergeToolOperations) — not a hand-placed map entry. The read carries
    // the operation WITHOUT the report lane (the lane arrives on its own
    // envelope).
    opsRead.mockResolvedValue({ data: { items: [hydrated], next_cursor: null } } as never)
    await chat.hydrateRunOperations('c1', SUCCESSOR_RUN)
    expect(chat.toolOperationsByConversation.get('c1')!.get('operation-1')!.python_report).toBeUndefined()

    // The schema-2 outcome envelope patches the lane onto the operation
    // whose OWN id it names — the event never mints an operation.
    chat.processDurableEvent({
      id: 'outcome-1',
      conversation_id: 'c1',
      run_id: SUCCESSOR_RUN,
      sequence: 11,
      type: 'python.operation_outcome',
      payload: { schema_version: 2, operation: report },
      created_at: '2026-11-12T10:00:00Z',
    })
    const eventReport = chat.toolOperationsByConversation
      .get('c1')!.get('operation-1')!.python_report
    expect(eventReport).toEqual(report)
    // The envelope never mints an operation of its own.
    expect(chat.toolOperationsByConversation.get('c1')!.size).toBe(1)

    // RELOAD THROUGH THE SAME AUTHENTICATED READ (19D fix 1, Minor): the
    // parity Terra asked for is READ evidence, not fixture equivalence —
    // the mocked operation-page response re-projects an equal lane, so the
    // event fold and the read agree field-for-field (P15), including the
    // exit word and its completion certainty.
    opsRead.mockResolvedValue({
      data: { items: [{ ...hydrated, python_report: report }], next_cursor: null },
    } as never)
    await chat.hydrateRunOperations('c1', SUCCESSOR_RUN)
    const reloadedOutcome = chat.toolOperationsByConversation
      .get('c1')!.get('operation-1')!.python_report
    expect(reloadedOutcome).toEqual(eventReport)
    expect((reloadedOutcome as PythonReportSummaryV2).exit_code).toBe(2)
    expect((reloadedOutcome as PythonReportSummaryV2).completion_observed).toBe(true)

    // FRESHNESS (19D fix 1, finding 2): a NEWER authenticated read lands its
    // verified projection (its persisted updated_at is later)…
    const verifiedReport: PythonReportSummaryV2 = {
      ...report,
      status: 'succeeded',
      error_code: null,
      verified: true,
      exit_code: 0,
    }
    opsRead.mockResolvedValue({
      data: {
        items: [{
          ...hydrated,
          status: 'succeeded',
          error_code: null,
          updated_at: '2026-11-12T12:00:00Z',
          finished_at: '2026-11-12T12:00:00Z',
          python_report: verifiedReport,
        }],
        next_cursor: null,
      },
    } as never)
    await chat.hydrateRunOperations('c1', SUCCESSOR_RUN)
    expect(chat.toolOperationsByConversation.get('c1')!.get('operation-1')!.python_report).toEqual(verifiedReport)

    // …and a REPLAYED outcome envelope from BEFORE that moment (a higher-sequence
    // replay whose created_at predates the read) must not turn the newer
    // verified report back into the older projection — the fold's read-freshness
    // bound refuses it…
    chat.processDurableEvent({
      id: 'outcome-replay-old',
      conversation_id: 'c1',
      run_id: SUCCESSOR_RUN,
      sequence: 13,
      type: 'python.operation_outcome',
      payload: { schema_version: 2, operation: report },
      created_at: '2026-11-12T10:00:00Z',
    })
    // …and an older-sequence replay is refused by the fold's sequence bound.
    chat.processDurableEvent({
      id: 'outcome-replay-older-seq',
      conversation_id: 'c1',
      run_id: SUCCESSOR_RUN,
      sequence: 9,
      type: 'python.operation_outcome',
      payload: { schema_version: 2, operation: report },
      created_at: '2026-11-12T09:30:00Z',
    })
    const laneAfter = chat.toolOperationsByConversation
      .get('c1')!.get('operation-1')!.python_report
    expect(laneAfter).toEqual(verifiedReport)
    expect((laneAfter as PythonReportSummaryV2).exit_code).toBe(0)
  })

  it('hydrates the binding from the authenticated snapshot when a live task event names an open decision', async () => {
    const chat = useChatStore()
    const store = useTaskProgressStore()
    // Lane ids used ONLY by this live lane: the cards a prior fold hydrated
    // must not stand in for the read this lane is about to perform.
    const liveTask = '9a9a9a9a-9a9a-4a9a-9a9a-9a9a9a9a9a9a'
    const liveOrigin = 'abababab-abab-4bab-abab-abababababab'
    const liveRun = 'cdcdcdcd-cdcd-4dcd-cdcd-cdcdcdcdcdcd'
    const liveRequest = 'efefefef-efef-4fef-efef-efefefefefef'
    const liveSession = 'a1a1a1a1-a1a1-4a1a-a1a1-a1a1a1a1a1a1'
    const liveSummary = (): TaskSummaryV2 => ({
      ...v6Summary(),
      task_id: liveTask,
      origin_run_id: liveOrigin,
      current_run_id: liveRun,
      pending_decision_id: liveRequest,
    })
    const liveBinding = (): TaskDecisionBindingV2 => ({
      ...decisionBinding(),
      request: {
        ...decisionBinding().request,
        request_id: liveRequest,
        task_id: liveTask,
        origin_run_id: liveOrigin,
      },
      session_id: liveSession,
    })
    const mockGetSnapshot = vi.mocked(runsApi).getSnapshot
    mockGetSnapshot.mockResolvedValue({
      data: {
        conversation_id: 'live-1',
        sequence: 12,
        events: [],
        session: null,
        task_summaries: { [liveTask]: liveSummary() },
        task_decisions: { [liveTask]: liveBinding() },
      } as never,
    } as never)
    // A LIVE task event names an OPEN decision — the envelope carries no
    // session identity, so right after the fold nothing can be sent…
    chat.processDurableEvent({
      id: 'live-continuation-1',
      conversation_id: 'live-1',
      run_id: liveRun,
      sequence: 12,
      type: 'task.continuation_requested',
      payload: { schema_version: 2, task: liveSummary() },
      created_at: '2026-11-12T10:00:00Z',
    })
    expect(store.cardsV2.get(liveTask)!.decisionBinding).toBeNull()
    expect(store.v6CommandFor(liveTask, 'continue_execution', null)).toBeNull()
    // …but the event-driven AUTHENTICATED REHYDRATION (chat.ts rehydrateV6FromSnapshot
    // through the maintained runsApi.getSnapshot + foldSnapshotV2Surfaces) lands
    // the binding the read states — NO full page reload, and the binding never
    // comes from the envelope.
    await vi.waitFor(
      () => {
        expect(store.cardsV2.get(liveTask)!.decisionBinding).toEqual(liveBinding())
      },
      { timeout: wait },
    )
    // The decision is USABLE: the command builds non-null from the hydrated
    // binding, naming the session identity the authenticated read carried.
    const command = store.v6CommandFor(liveTask, 'continue_execution', null)
    expect(command).toEqual(expect.objectContaining({
      request_id: liveRequest,
      session_id: liveSession,
      task_id: liveTask,
      epoch: 3,
      allowance_revision: 7,
      action: 'continue_execution',
    }))
    // The bounded fold storms nothing: this event burst fetched the snapshot
    // exactly once through the maintained door.
    expect(mockGetSnapshot.mock.calls).toHaveLength(1)
  })

  it('refuses an older outcome event over a verification-advanced authenticated read whose operation timestamp never moved', async () => {
    // 19D fix 2+3 — the REAL verification-advance case as the maintained
    // projection produces it: the operation is a SUCCEEDED python run, and
    // `verified` is projected from the TASK record (`TaskRecord.verified_steps_json`
    // GROWS, projections.py:364-368 sets verified=True ONLY for succeeded
    // operations) with verification bumping the TASK timestamp (v6_state.py:108-116)
    // — the OPERATION timestamps never move. Nothing here fakes `updated_at`:
    // the verified read carries the SAME 09:00 operation timestamps as the
    // unverified one.
    const chat = useChatStore()
    const baseOperation: import('@/types').ToolOperationSummary = {
      id: 'operation-verify-1',
      run_id: SUCCESSOR_RUN,
      conversation_id: 'fresh-1',
      logical_call_id: 'call-1',
      capability_id: 'python_execute',
      capability_version: '1.0.0',
      manifest_digest: 'a'.repeat(64),
      status: 'succeeded',
      error_code: null,
      error: null,
      result: null,
      artifacts: [],
      attempts: [],
      created_at: '2026-11-12T09:00:00Z',
      updated_at: '2026-11-12T09:00:00Z',
      finished_at: '2026-11-12T10:00:00Z',
    }
    const unverified: PythonReportSummaryV2 = {
      schema_version: 2,
      report_id: '88888888-8888-8888-8888-888888888888',
      operation_id: 'operation-verify-1',
      status: 'succeeded',
      error_code: null,
      source_links: ['source-artifact-1'],
      report_links: ['report-artifact-1'],
      verified: false,
      completion_observed: true,
      exit_code: 0,
    }
    const verified: PythonReportSummaryV2 = {
      ...unverified,
      verified: true,
    }
    const opsRead = vi.mocked(runsApi).getOperations
    chat.toolOperationsByConversation.clear()
    // The operation lands WITHOUT a lane (authenticated page read #1).
    opsRead.mockResolvedValue({ data: { items: [baseOperation], next_cursor: null } } as never)
    await chat.hydrateRunOperations('fresh-1', SUCCESSOR_RUN)
    // An outcome envelope at sequence 11 populates the lane UNVERIFIED
    // (a succeeded operation whose step verification has not landed yet).
    chat.processDurableEvent({
      id: 'outcome-fresh-11',
      conversation_id: 'fresh-1',
      run_id: SUCCESSOR_RUN,
      sequence: 11,
      type: 'python.operation_outcome',
      payload: { schema_version: 2, operation: unverified },
      created_at: '2026-11-12T10:00:00Z',
    })
    // Verification advances on the TASK side: durable state moves to
    // sequence 15 (a session envelope — no operation timestamp involved)…
    chat.processDurableEvent({
      id: 'session-fresh-15',
      conversation_id: 'fresh-1',
      run_id: SUCCESSOR_RUN,
      sequence: 15,
      type: 'session.updated',
      payload: { schema_version: 2, session: undefined },
      created_at: '2026-11-12T11:00:00Z',
    })
    // …and the authenticated operation read lands the VERIFIED projection
    // with the operation's timestamp EXACTLY where it was (09:00).
    opsRead.mockResolvedValue({
      data: { items: [{ ...baseOperation, python_report: verified }], next_cursor: null },
    } as never)
    await chat.hydrateRunOperations('fresh-1', SUCCESSOR_RUN)
    expect(chat.toolOperationsByConversation.get('fresh-1')!.get('operation-verify-1')!.updated_at).toBe('2026-11-12T09:00:00Z')
    const laneAfterRead = chat.toolOperationsByConversation.get('fresh-1')!.get('operation-verify-1')!
    expect(laneAfterRead.python_report).toEqual(verified)
    // An OLDER outcome envelope (sequence 13 — older than the read's
    // watermark 15, though NEWER than the last outcome event's 11) now
    // arrives and MUST NOT downgrade the verified report: the READ MARKER
    // refuses it. (The operation's own timestamp could not have — it never
    // moved — so only the read authority can, which is the point.)
    chat.processDurableEvent({
      id: 'outcome-fresh-13',
      conversation_id: 'fresh-1',
      run_id: SUCCESSOR_RUN,
      sequence: 13,
      type: 'python.operation_outcome',
      payload: { schema_version: 2, operation: unverified },
      created_at: '2026-11-12T10:00:00Z',
    })
    const laneAfterReplay = chat.toolOperationsByConversation
      .get('fresh-1')!.get('operation-verify-1')!
    expect(laneAfterReplay.python_report).toEqual(verified)
    expect((laneAfterReplay.python_report as PythonReportSummaryV2).verified).toBe(true)
    expect(laneAfterReplay.updated_at).toBe('2026-11-12T09:00:00Z')
  })

  it('starts exactly ONE authenticated fetch for a burst of qualifying events', async () => {
    // 19D fix 2 (Important 3): the coalescing marker is set SYNCHRONOUSLY
    // before the fetch, so a burst of qualifying task events — all landing
    // before ANY response resolves, exactly like the retained events replayed
    // during initial load — starts ONE snapshot fetch, not one per event.
    const chat = useChatStore()
    const store = useTaskProgressStore()
    const burstTask = 'c1c1c1c1-c1c1-4c1c-c1c1-c1c1c1c1c1c1'
    const burstOrigin = 'd1d1d1d1-d1d1-4d1d-d1d1-d1d1d1d1d1d1'
    const burstRun = 'e1e1e1e1-e1e1-4e1e-e1e1-e1e1e1e1e1e1'
    const burstRequest = 'f1f1f1f1-f1f1-4f1f-f1f1-f1f1f1f1f1f1'
    const burstSession = 'a2a2a2a2-a2a2-4a2a-a2a2-a2a2a2a2a2a2'
    const burstSummary = (): TaskSummaryV2 => ({
      ...v6Summary(),
      task_id: burstTask,
      origin_run_id: burstOrigin,
      current_run_id: burstRun,
      pending_decision_id: burstRequest,
    })
    const burstBinding = (): TaskDecisionBindingV2 => ({
      ...decisionBinding(),
      request: {
        ...decisionBinding().request,
        request_id: burstRequest,
        task_id: burstTask,
        origin_run_id: burstOrigin,
      },
      session_id: burstSession,
    })
    let snapshotFetches = 0
    const snap = vi.mocked(runsApi).getSnapshot
    snap.mockReset()
    snap.mockImplementation((async (conversation: string) => {
      snapshotFetches += 1
      return {
        data: {
          conversation_id: conversation,
          sequence: 22,
          events: [],
          session: null,
          task_summaries: { [burstTask]: burstSummary() },
          task_decisions: { [burstTask]: burstBinding() },
        } as never,
      } as never
    }) as never)
    // THREE qualifying task events fire back-to-back BEFORE any response can
    // resolve — the initial-load replay pattern.
    chat.processDurableEvent({
      id: 'burst-20',
      conversation_id: 'burst-1',
      run_id: burstRun,
      sequence: 20,
      type: 'task.continuation_requested',
      payload: { schema_version: 2, task: burstSummary() },
      created_at: '2026-11-12T10:00:00Z',
    })
    chat.processDurableEvent({
      id: 'burst-21',
      conversation_id: 'burst-1',
      run_id: burstRun,
      sequence: 21,
      type: 'task.continued',
      payload: { schema_version: 2, task: burstSummary() },
      created_at: '2026-11-12T10:01:00Z',
    })
    chat.processDurableEvent({
      id: 'burst-22',
      conversation_id: 'burst-1',
      run_id: burstRun,
      sequence: 22,
      type: 'task.continuation_requested',
      payload: { schema_version: 2, task: burstSummary() },
      created_at: '2026-11-12T10:02:00Z',
    })
    // All three land before resolution: exactly ONE fetch serves the burst.
    await vi.waitFor(
      () => {
        expect(store.cardsV2.get(burstTask)!.decisionBinding).toEqual(burstBinding())
      },
      { timeout: wait },
    )
    expect(snapshotFetches).toBe(1)
    const command = store.v6CommandFor(burstTask, 'continue_execution', null)
    expect(command).toEqual(expect.objectContaining({
      request_id: burstRequest,
      session_id: burstSession,
      task_id: burstTask,
    }))
  })

  it('only a SERVER-ATTESTED cursor protects a lane — envelope above applies, below refuses', async () => {
    // 19D fix 4 (R1): the lane marker is a coverage cursor the reading RESPONSE
    // ATTESTS — only snapshot folds have one (their own `sequence`, pruned
    // included). Reads that state NO coverage (operation-page/run/submission)
    // stamp NOTHING and protect nothing by sequence arithmetic — "above the
    // lower bound ⇒ apply" is gone everywhere; the ambiguous case settles with
    // a bounded server re-read instead (lane below). These two directions are
    // now pinned at TRUE server evidence.
    const chat = useChatStore()
    chat.toolOperationsByConversation.clear()
    mockConversationsApi.get.mockResolvedValue({
      data: {
        id: 'attest-1',
        project_id: 'p1',
        project_name: 'Attested lane',
        project_archived_at: null,
        title: 'Attested lane',
        created_at: '2026-11-01T00:00:00Z',
        updated_at: '2026-11-02T00:00:00Z',
        archived_at: null,
      },
    } as never)
    mockApi.get.mockResolvedValue({ data: [] } as never)
    const baseOperation: import('@/types').ToolOperationSummary = {
      id: 'operation-attest-1',
      run_id: SUCCESSOR_RUN,
      conversation_id: 'attest-1',
      logical_call_id: 'call-1',
      capability_id: 'python_execute',
      capability_version: '1.0.0',
      manifest_digest: 'a'.repeat(64),
      status: 'succeeded',
      error_code: null,
      error: null,
      result: null,
      artifacts: [],
      attempts: [],
      created_at: '2026-11-12T09:00:00Z',
      updated_at: '2026-11-12T09:00:00Z',
      finished_at: '2026-11-12T10:00:00Z',
    }
    const verifiedReport: PythonReportSummaryV2 = {
      schema_version: 2,
      report_id: '99999999-9999-4999-9999-999999999999',
      operation_id: 'operation-attest-1',
      status: 'succeeded',
      error_code: null,
      source_links: ['source-artifact-1'],
      report_links: ['report-artifact-1'],
      verified: true,
      completion_observed: true,
      exit_code: 0,
    }
    const laterReport: PythonReportSummaryV2 = {
      ...verifiedReport,
      verified: false,
    }
    // A snapshot fold attests its OWN moment: the lane lands verified.
    vi.mocked(runsApi).getSnapshot.mockResolvedValue({
      data: {
        conversation_id: 'attest-1',
        sequence: 15,
        events: [],
        inbox: [],
        session: null,
        runs: [
          {
            id: SUCCESSOR_RUN,
            status: 'succeeded',
            operations: [{ ...baseOperation, python_report: verifiedReport }],
            operations_next_cursor: null,
          },
        ],
        task_summaries: {},
        task_decisions: {},
      } as never,
    } as never)
    await chat.loadConversation('attest-1')
    const laneAfterLoad = chat.toolOperationsByConversation
      .get('attest-1')!.get('operation-attest-1')!
    expect(laneAfterLoad.python_report).toEqual(verifiedReport)
    // Newer durable state — a MERGE-TIME marker would have moved to 20 and
    // swallowed the 18 envelope below; the ATTESTED cursor stays 15.
    chat.processDurableEvent({
      id: 'session-attest-20',
      conversation_id: 'attest-1',
      run_id: SUCCESSOR_RUN,
      sequence: 20,
      type: 'session.updated',
      payload: { schema_version: 2, session: undefined },
      created_at: '2026-11-12T12:00:00Z',
    })
    // Direction 1: an envelope at sequence 12 <= the server-ATTESTED cursor
    // (the snapshot's OWN 15) is older evidence the fold already covered —
    // REFUSED, even though its wall-clock moment is NEWER than the operation's
    // own timestamps (the timestamp belt alone could not refuse it).
    chat.processDurableEvent({
      id: 'outcome-attest-12',
      conversation_id: 'attest-1',
      run_id: SUCCESSOR_RUN,
      sequence: 12,
      type: 'python.operation_outcome',
      payload: { schema_version: 2, operation: laterReport },
      created_at: '2026-11-12T14:00:00Z',
    })
    const laneAfterOld = chat.toolOperationsByConversation
      .get('attest-1')!.get('operation-attest-1')!
    expect(laneAfterOld.python_report).toEqual(verifiedReport)
    // Direction 2 (R1-a): an envelope at sequence 18 ABOVE the server-attested
    // 15 is LEGITIMATELY newer evidence — it APPLIES. Server evidence decides
    // (the fold attests covering through 15), never local arithmetic guessing.
    chat.processDurableEvent({
      id: 'outcome-attest-18',
      conversation_id: 'attest-1',
      run_id: SUCCESSOR_RUN,
      sequence: 18,
      type: 'python.operation_outcome',
      payload: { schema_version: 2, operation: laterReport },
      created_at: '2026-11-12T15:00:00Z',
    })
    const laneAfterNew = chat.toolOperationsByConversation
      .get('attest-1')!.get('operation-attest-1')!
    expect(laneAfterNew.python_report).toEqual(laterReport)
  })

  it('a pruned initial snapshot still attests its own sequence for lane freshness', async () => {
    // 19D fix 3 (Important 1, second half): the INITIAL snapshot merges run
    // operations BEFORE foldSnapshotV2Surfaces records the snapshot's moment.
    // With events pruned there is no watermark race at all — so the merge
    // must attest the snapshot's OWN sequence, or an older outcome would
    // silently overwrite the verified lane the load just landed.
    const chat = useChatStore()
    chat.toolOperationsByConversation.clear()
    mockConversationsApi.get.mockResolvedValue({
      data: {
        id: 'pruned-1',
        project_id: 'p1',
        project_name: 'Pruned lane',
        project_archived_at: null,
        title: 'Pruned lane',
        created_at: '2026-11-01T00:00:00Z',
        updated_at: '2026-11-02T00:00:00Z',
        archived_at: null,
      },
    } as never)
    mockApi.get.mockResolvedValue({ data: [] } as never)
    const prunedOperation: import('@/types').ToolOperationSummary = {
      id: 'operation-pruned-1',
      run_id: SUCCESSOR_RUN,
      conversation_id: 'pruned-1',
      logical_call_id: 'call-1',
      capability_id: 'python_execute',
      capability_version: '1.0.0',
      manifest_digest: 'b'.repeat(64),
      status: 'succeeded',
      error_code: null,
      error: null,
      result: null,
      artifacts: [],
      attempts: [],
      created_at: '2026-11-11T09:00:00Z',
      updated_at: '2026-11-11T10:00:00Z',
      finished_at: '2026-11-11T10:00:00Z',
    }
    const prunedVerified: PythonReportSummaryV2 = {
      schema_version: 2,
      report_id: 'aaaaaaa1-aaaa-4aaa-aaaa-aaaaaaaaaaaa',
      operation_id: 'operation-pruned-1',
      status: 'succeeded',
      error_code: null,
      source_links: ['source-artifact-1'],
      report_links: ['report-artifact-1'],
      verified: true,
      completion_observed: true,
      exit_code: 0,
    }
    const staleReport: PythonReportSummaryV2 = {
      ...prunedVerified,
      verified: false,
      exit_code: 2,
    }
    const lateReport: PythonReportSummaryV2 = {
      ...prunedVerified,
      verified: false,
    }
    // A PRUNED snapshot: NO events at all — the snapshot's own sequence 30
    // is the only attestation available, and the lane lands from THIS read.
    vi.mocked(runsApi).getSnapshot.mockResolvedValue({
      data: {
        conversation_id: 'pruned-1',
        sequence: 30,
        events: [],
        inbox: [],
        session: null,
        runs: [
          {
            id: SUCCESSOR_RUN,
            status: 'succeeded',
            operations: [{ ...prunedOperation, python_report: prunedVerified }],
            operations_next_cursor: null,
          },
        ],
        task_summaries: {},
        task_decisions: {},
      } as never,
    } as never)
    await chat.loadConversation('pruned-1')
    const laneAfterLoad = chat.toolOperationsByConversation
      .get('pruned-1')!.get('operation-pruned-1')!
    expect(laneAfterLoad.python_report).toEqual(prunedVerified)
    // An OLDER outcome envelope (sequence 12 <= attested 30) whose wall clock
    // is NEWER than the operation's own timestamps — the timestamp belt
    // alone could NOT refuse this; the attested marker does.
    chat.processDurableEvent({
      id: 'outcome-pruned-12',
      conversation_id: 'pruned-1',
      run_id: SUCCESSOR_RUN,
      sequence: 12,
      type: 'python.operation_outcome',
      payload: { schema_version: 2, operation: staleReport },
      created_at: '2026-11-12T14:00:00Z',
    })
    const laneAfterOld = chat.toolOperationsByConversation
      .get('pruned-1')!.get('operation-pruned-1')!
    expect(laneAfterOld.python_report).toEqual(prunedVerified)
    // An envelope NEWER than the attested cursor still applies.
    chat.processDurableEvent({
      id: 'outcome-pruned-35',
      conversation_id: 'pruned-1',
      run_id: SUCCESSOR_RUN,
      sequence: 35,
      type: 'python.operation_outcome',
      payload: { schema_version: 2, operation: lateReport },
      created_at: '2026-11-12T15:00:00Z',
    })
    const laneAfterNew = chat.toolOperationsByConversation
      .get('pruned-1')!.get('operation-pruned-1')!
    expect(laneAfterNew.python_report).toEqual(lateReport)
  })

  it('a coalescing burst follows up when the server snapshot trails the requested moment', async () => {
    // 19D fix 3 (Important 2): coalescing must NOT drop the refresh a later
    // event needs. Server captured snapshot sequence 20; event 21 arrives
    // while the fetch is in flight; the older fold is rejected by the card
    // as stale; the bounded follow-up (<=2 per burst) then binds the
    // decision — and the card's newer state is never rewound.
    const chat = useChatStore()
    const store = useTaskProgressStore()
    const fTask = 'f0f0f0f0-f0f0-4f0f-f0f0-f0f0f0f0f0f0'
    const fOrigin = '0a0a0a0a-0a0a-4a0a-0a0a-0a0a0a0a0a0a'
    const fRun = '1b1b1b1b-1b1b-4b1b-1b1b-1b1b1b1b1b1b'
    const fOld = '2c2c2c2c-2c2c-4c2c-2c2c-2c2c2c2c2c2c'
    const fNew = '3d3d3d3d-3d3d-4d3d-3d3d-3d3d3d3d3d3d'
    const fSession = '4e4e4e4e-4e4e-4e4e-4e4e-4e4e4e4e4e4e'
    const fSummary = (pending: string | null) => ({
      ...v6Summary(),
      task_id: fTask,
      origin_run_id: fOrigin,
      current_run_id: fRun,
      pending_decision_id: pending,
    })
    const fBinding = (requestId: string) => ({
      ...decisionBinding(),
      request: {
        ...decisionBinding().request,
        request_id: requestId,
        task_id: fTask,
        origin_run_id: fOrigin,
      },
      session_id: fSession,
    })
    let followSnapshotFetches = 0
    const snap = vi.mocked(runsApi).getSnapshot
    snap.mockReset()
    snap.mockImplementation((async (conversation: string) => {
      followSnapshotFetches += 1
      // The server captured sequence 20: its first response does NOT cover
      // the event-21 decision at all.
      const captured = followSnapshotFetches === 1 ? 20 : 21
      return {
        data: {
          conversation_id: conversation,
          sequence: captured,
          events: [],
          session: null,
          inbox: [],
          task_summaries: { [fTask]: fSummary(captured === 21 ? fNew : fOld) },
          task_decisions: captured === 21 ? { [fTask]: fBinding(fNew) } : {},
        } as never,
      } as never
    }) as never)
    chat.processDurableEvent({
      id: 'follow-20',
      conversation_id: 'follow-1',
      run_id: fRun,
      sequence: 20,
      type: 'task.continuation_requested',
      payload: { schema_version: 2, task: fSummary(fOld) },
      created_at: '2026-11-12T10:00:00Z',
    })
    // Event 21 lands BEFORE any response resolves: coalesced — no second
    // fetch started — but the REQUESTED moment moves to 21.
    chat.processDurableEvent({
      id: 'follow-21',
      conversation_id: 'follow-1',
      run_id: fRun,
      sequence: 21,
      type: 'task.continuation_requested',
      payload: { schema_version: 2, task: fSummary(fNew) },
      created_at: '2026-11-12T10:01:00Z',
    })
    // Only the burst owner had started a fetch at this moment.
    expect(snap.mock.calls).toHaveLength(1)
    expect(store.cardsV2.get(fTask)!.sequence).toBe(21)
    // Resolution: the seq-20 fold is STALE (the card already reached 21) —
    // rejected BEFORE mutating — and the bounded follow-up then binds the
    // decision the trailing event needs.
    await vi.waitFor(
      () => {
        expect(store.cardsV2.get(fTask)!.decisionBinding).toEqual(fBinding(fNew))
      },
      { timeout: wait },
    )
    // Observed on the mocked service: exactly ONE coalesced burst fetch plus
    // ONE bounded follow-up (the burst never storms: <=2 follow-ups).
    expect(followSnapshotFetches).toBe(2)
    expect(snap.mock.calls).toHaveLength(2)
    const card = store.cardsV2.get(fTask)!
    // The card's NEWER state survived the rejected older fold untouched.
    expect(card.sequence).toBe(21)
    expect(card.progress.pending_decision_id).toBe(fNew)
    const command = store.v6CommandFor(fTask, 'continue_execution', null)
    expect(command).toEqual(expect.objectContaining({
      request_id: fNew,
      task_id: fTask,
      session_id: fSession,
    }))
  })

  it('an ambiguous delayed envelope settles at the bounded server re-read, never by inference', async () => {
    // 19D fix 4 (R1, case c): the lane's report came from an operation-page
    // read that states NO coverage cursor. An envelope ABOVE the read's LOWER
    // bound is not proven to postdate the read — its commit may precede the
    // read while its delivery lagged — so it MUST NOT downgrade the read's
    // report by sequence inference. Authority: PRESERVE the read, and resolve
    // AT THE SERVER with ONE bounded authenticated re-read through the
    // maintained operation-projection door (the response starts at or after
    // this envelope's delivery, so the freshest SERVER read wins).
    const chat = useChatStore()
    chat.toolOperationsByConversation.clear()
    const opsRead = vi.mocked(runsApi).getOperations
    const baseOperation: import('@/types').ToolOperationSummary = {
      id: 'operation-ambig-1',
      run_id: SUCCESSOR_RUN,
      conversation_id: 'ambig-1',
      logical_call_id: 'call-1',
      capability_id: 'python_execute',
      capability_version: '1.0.0',
      manifest_digest: 'a'.repeat(64),
      status: 'succeeded',
      error_code: null,
      error: null,
      result: null,
      artifacts: [],
      attempts: [],
      created_at: '2026-11-12T09:00:00Z',
      updated_at: '2026-11-12T09:00:00Z',
      finished_at: '2026-11-12T10:00:00Z',
    }
    const readReport: PythonReportSummaryV2 = {
      schema_version: 2,
      report_id: 'a1a1a1a1-a1a1-4a1a-a1a1-a1a1a1a1a1a1',
      operation_id: 'operation-ambig-1',
      status: 'succeeded',
      error_code: null,
      source_links: ['source-artifact-1'],
      report_links: ['report-artifact-1'],
      verified: false,
      completion_observed: true,
      exit_code: 0,
    }
    const envelopeReport: PythonReportSummaryV2 = {
      ...readReport,
      report_id: 'b2b2b2b2-b2b2-4b2b-b2b2-b2b2b2b2b2b2',
      exit_code: 2,
    }
    const serverSettled: PythonReportSummaryV2 = {
      ...readReport,
      report_id: 'c3c3c3c3-c3c3-4c3c-c3c3-c3c3c3c3c3c3',
      verified: true,
    }
    opsRead.mockResolvedValue({
      data: { items: [{ ...baseOperation, python_report: readReport }], next_cursor: null },
    } as never)
    await chat.hydrateRunOperations('ambig-1', SUCCESSOR_RUN)
    const laneAfterRead = chat.toolOperationsByConversation
      .get('ambig-1')!.get('operation-ambig-1')!
    expect(laneAfterRead.python_report).toEqual(readReport)
    const opsCallsAfterRead = opsRead.mock.calls.length
    // The NEXT authenticated projection the server holds (delivery of a
    // verification advance — timestamps do not move, projections.py:364-368).
    opsRead.mockResolvedValue({
      data: { items: [{ ...baseOperation, python_report: serverSettled }], next_cursor: null },
    } as never)
    // The AMBIGUOUS delayed envelope (sequence above the read's lower bound,
    // commit could precede the read): the read is PRESERVED — never
    // overwritten by inference — and exactly ONE bounded re-read starts.
    chat.processDurableEvent({
      id: 'outcome-ambig-17',
      conversation_id: 'ambig-1',
      run_id: SUCCESSOR_RUN,
      sequence: 17,
      type: 'python.operation_outcome',
      payload: { schema_version: 2, operation: envelopeReport },
      created_at: '2026-11-12T14:00:00Z',
    })
    const laneAfterEnvelope = chat.toolOperationsByConversation
      .get('ambig-1')!.get('operation-ambig-1')!
    expect(laneAfterEnvelope.python_report).toEqual(readReport)
    expect(opsRead.mock.calls.length).toBe(opsCallsAfterRead + 1)
    // A SECOND ambiguous envelope while the re-read is pending: still bounded
    // (no storm), still preserved.
    chat.processDurableEvent({
      id: 'outcome-ambig-19',
      conversation_id: 'ambig-1',
      run_id: SUCCESSOR_RUN,
      sequence: 19,
      type: 'python.operation_outcome',
      payload: { schema_version: 2, operation: envelopeReport },
      created_at: '2026-11-12T14:30:00Z',
    })
    expect(opsRead.mock.calls.length).toBe(opsCallsAfterRead + 1)
    // The SERVER settles: the re-read's response — at the read's authority —
    // is the final lane; NEVER either envelope's projection (no inference
    // downgrade), asserted as server-read evidence.
    await vi.waitFor(
      () => {
        const lane = chat.toolOperationsByConversation.get('ambig-1')!.get('operation-ambig-1')!
        expect(lane.python_report).toEqual(serverSettled)
      },
      { timeout: wait },
    )
    const laneFinal = chat.toolOperationsByConversation
      .get('ambig-1')!.get('operation-ambig-1')!
    expect(laneFinal.python_report).toEqual(serverSettled)
    expect((laneFinal.python_report as PythonReportSummaryV2).verified).toBe(true)
  })

  it('a delayed read never installs over an outcome envelope folded during its flight', async () => {
    // 19D fix 4 (Important 2 — the ACTUAL ordering Terra named): the outcome
    // envelope arrives AFTER the read started but BEFORE the delayed response
    // lands; operation `updated_at` is unchanged. The older response must NOT
    // silently replace the fresher envelope authority — the read reconciles.
    const chat = useChatStore()
    chat.toolOperationsByConversation.clear()
    const opsRead = vi.mocked(runsApi).getOperations
    const baseOperation: import('@/types').ToolOperationSummary = {
      id: 'operation-flight-1',
      run_id: SUCCESSOR_RUN,
      conversation_id: 'flight-1',
      logical_call_id: 'call-1',
      capability_id: 'python_execute',
      capability_version: '1.0.0',
      manifest_digest: 'a'.repeat(64),
      status: 'succeeded',
      error_code: null,
      error: null,
      result: null,
      artifacts: [],
      attempts: [],
      created_at: '2026-11-12T09:00:00Z',
      updated_at: '2026-11-12T09:00:00Z',
      finished_at: '2026-11-12T10:00:00Z',
    }
    const readReport: PythonReportSummaryV2 = {
      schema_version: 2,
      report_id: 'd4d4d4d4-d4d4-4d4d-d4d4-d4d4d4d4d4d4',
      operation_id: 'operation-flight-1',
      status: 'succeeded',
      error_code: null,
      source_links: ['source-artifact-1'],
      report_links: ['report-artifact-1'],
      verified: false,
      completion_observed: true,
      exit_code: 0,
    }
    const envelopeReport: PythonReportSummaryV2 = {
      ...readReport,
      report_id: 'e5e5e5e5-e5e5-4e5e-e5e5-e5e5e5e5e5e5',
      completion_observed: true,
    }
    const laterEnvelopeReport: PythonReportSummaryV2 = {
      ...envelopeReport,
      report_id: 'f6f6f6f6-f6f6-4f6f-f6f6-f6f6f6f6f6f6',
    }
    // Landing WITHOUT a report…
    opsRead.mockResolvedValue({ data: { items: [baseOperation], next_cursor: null } } as never)
    await chat.hydrateRunOperations('flight-1', SUCCESSOR_RUN)
    // …then START a read that will land an OLDER projection — its start
    // boundary is captured synchronously, BEFORE the envelope below arrives.
    opsRead.mockResolvedValue({
      data: { items: [{ ...baseOperation, python_report: readReport }], next_cursor: null },
    } as never)
    const delayedRead = chat.hydrateRunOperations('flight-1', SUCCESSOR_RUN)
    // The outcome envelope folds WHILE the read is in flight — it applies
    // (fresher authority: the lane has no report to protect)…
    chat.processDurableEvent({
      id: 'outcome-flight-22',
      conversation_id: 'flight-1',
      run_id: SUCCESSOR_RUN,
      sequence: 22,
      type: 'python.operation_outcome',
      payload: { schema_version: 2, operation: envelopeReport },
      created_at: '2026-11-12T10:30:00Z',
    })
    const laneMid = chat.toolOperationsByConversation
      .get('flight-1')!.get('operation-flight-1')!
    expect(laneMid.python_report).toEqual(envelopeReport)
    // …the DELAYED read lands now — the OLD projection is NOT installed over
    // the newer envelope authority (reconciled by durable sequence).
    await delayedRead
    const laneAfter = chat.toolOperationsByConversation
      .get('flight-1')!.get('operation-flight-1')!
    expect(laneAfter.python_report).toEqual(envelopeReport)
    expect(laneAfter.updated_at).toBe('2026-11-12T09:00:00Z')
    // The reconciled authority still accepts genuinely newer envelopes — the
    // fold's own sequence bound (25 > 22) and the timestamp belt say yes.
    chat.processDurableEvent({
      id: 'outcome-flight-25',
      conversation_id: 'flight-1',
      run_id: SUCCESSOR_RUN,
      sequence: 25,
      type: 'python.operation_outcome',
      payload: { schema_version: 2, operation: laterEnvelopeReport },
      created_at: '2026-11-12T10:45:00Z',
    })
    const laneFinal = chat.toolOperationsByConversation
      .get('flight-1')!.get('operation-flight-1')!
    expect(laneFinal.python_report).toEqual(laterEnvelopeReport)
  })

  it('a bounded burst that cannot cover the request re-arms and surfaces a retryable state', async () => {
    // 19D fix 4 (Important 3): BOUND EXHAUSTION — THREE successive lagging
    // snapshot responses exhaust the bounded follow-ups while event 23's
    // decision is still requested. The requested moment is NEVER marked
    // covered: a pending retry re-arms a LATER replayed event even at a
    // sequence <= the last attested, the card shows a retryable UI state
    // (display only — no new authority), and NOTHING rewinds or invents.
    const chat = useChatStore()
    const store = useTaskProgressStore()
    const eTask = 'e7e7e7e7-e7e7-4e7e-e7e7-e7e7e7e7e7e7'
    const eOrigin = '1a1a1a1a-1a1a-4a1a-1a1a-1a1a1a1a1a1a'
    const eRun = '2b2b2b2b-2b2b-4b2b-2b2b-2b2b2b2b2b2b'
    const eOld = '3c3c3c3c-3c3c-4c3c-3c3c-3c3c3c3c3c3c'
    const eNew = '4d4d4d4d-4d4d-4d4d-4d4d-4d4d4d4d4d4d'
    const eSession = '5e5e5e5e-5e5e-45e5-5e5e-5e5e5e5e5e5e'
    const eSummary = (pending: string | null) => ({
      ...v6Summary(),
      task_id: eTask,
      origin_run_id: eOrigin,
      current_run_id: eRun,
      pending_decision_id: pending,
    })
    const eBinding = (requestId: string) => ({
      ...decisionBinding(),
      request: {
        ...decisionBinding().request,
        request_id: requestId,
        task_id: eTask,
        origin_run_id: eOrigin,
      },
      session_id: eSession,
    })
    const snap = vi.mocked(runsApi).getSnapshot
    snap.mockReset()
    let exhaustFetches = 0
    snap.mockImplementation((async (conversation: string) => {
      exhaustFetches += 1
      // THREE successive LAGGING responses (20, 21, 22): the server never
      // catches up to the requested moment (23) inside the burst's bounds.
      const captured = exhaustFetches <= 3 ? 19 + exhaustFetches : 23
      return {
        data: {
          conversation_id: conversation,
          sequence: captured,
          events: [],
          session: null,
          inbox: [],
          task_summaries: { [eTask]: eSummary(captured >= 23 ? eNew : eOld) },
          task_decisions: captured >= 23 ? { [eTask]: eBinding(eNew) } : {},
        } as never,
      } as never
    }) as never)
    // Events 20-23 land synchronously: ONE burst owner, three coalesced.
    chat.processDurableEvent({
      id: 'exhaust-20',
      conversation_id: 'exhaust-1',
      run_id: eRun,
      sequence: 20,
      type: 'task.continuation_requested',
      payload: { schema_version: 2, task: eSummary(eOld) },
      created_at: '2026-11-12T10:00:00Z',
    })
    chat.processDurableEvent({
      id: 'exhaust-21',
      conversation_id: 'exhaust-1',
      run_id: eRun,
      sequence: 21,
      type: 'task.continuation_requested',
      payload: { schema_version: 2, task: eSummary(eOld) },
      created_at: '2026-11-12T10:00:30Z',
    })
    chat.processDurableEvent({
      id: 'exhaust-22',
      conversation_id: 'exhaust-1',
      run_id: eRun,
      sequence: 22,
      type: 'task.continuation_requested',
      payload: { schema_version: 2, task: eSummary(eOld) },
      created_at: '2026-11-12T10:01:00Z',
    })
    chat.processDurableEvent({
      id: 'exhaust-23',
      conversation_id: 'exhaust-1',
      run_id: eRun,
      sequence: 23,
      type: 'task.continuation_requested',
      payload: { schema_version: 2, task: eSummary(eNew) },
      created_at: '2026-11-12T10:01:30Z',
    })
    // One burst fetch while the events fold; the card reaches 23 unbound.
    expect(snap.mock.calls).toHaveLength(1)
    const cardEarly = store.cardsV2.get(eTask)!
    expect(cardEarly.sequence).toBe(23)
    expect(cardEarly.decisionBinding).toBeNull()
    // Exhaustion is VISIBLE: bounded (1 + 2 follow-ups), retry pending,
    // retryable UI state on the card, and NO binding invented.
    await vi.waitFor(
      () => {
        expect(store.cardsV2.get(eTask)!.decisionPendingRefresh).toBe(true)
      },
      { timeout: wait },
    )
    expect(exhaustFetches).toBe(3)
    const cardMid = store.cardsV2.get(eTask)!
    expect(cardMid.decisionBinding).toBeNull()
    expect(cardMid.sequence).toBe(23)
    expect(cardMid.progress.pending_decision_id).toBe(eNew)
    // RE-ARM: a replayed qualifying event BELOW the last attested cursor
    // (21 <= 22) — without the pending retry it would never re-fire —
    // triggers the authenticated read again.
    chat.processDurableEvent({
      id: 'exhaust-21b',
      conversation_id: 'exhaust-1',
      run_id: eRun,
      sequence: 21,
      type: 'task.continuation_requested',
      payload: { schema_version: 2, task: eSummary(eNew) },
      created_at: '2026-11-12T10:02:00Z',
    })
    await vi.waitFor(
      () => {
        expect(store.cardsV2.get(eTask)!.decisionBinding).toEqual(eBinding(eNew))
      },
      { timeout: wait },
    )
    // Bounded still: exactly ONE fetch for the retry burst — four total.
    expect(exhaustFetches).toBe(4)
    const card = store.cardsV2.get(eTask)!
    // The retry cleared once the request was covered…
    expect(card.decisionPendingRefresh).toBe(false)
    // …and NOTHING was rewound or invented by the lagging folds.
    expect(card.sequence).toBe(23)
    expect(card.progress.pending_decision_id).toBe(eNew)
    const command = store.v6CommandFor(eTask, 'continue_execution', null)
    expect(command).toEqual(expect.objectContaining({
      request_id: eNew,
      task_id: eTask,
      session_id: eSession,
    }))
  })

  it('the actual ChatView tree mounts the RunCard subtree with the resolved v6 result after a submission read-back', async () => {
    // 19D fix 2 (Minor): the RunCard RULING at the parent level — no direct
    // `cardV2` prop supply here. Through the ChatView tree, the store's NAMED
    // linkage (taskLaneFor) hands the v6 card to the audit card's RunCard
    // child call site; a mounted choice reaches the maintained door; and the
    // door's read-back renders in the RUNCARD SUBTREE (`task-decision-result`)
    // for the task's durable id. The component-level RunCard.test.ts pin
    // stays as COMPLEMENTARY evidence of the same surface.
    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    const chat = useChatStore()
    chat.messages = [
      { id: 'ask', role: 'user', content: 'Chart the weather', conversation_id: 'c1', run_id: ORIGIN_RUN, created_at: '2026-11-01T00:00:00Z' },
    ]
    chat.runCards.set('c1', {
      run_id: SUCCESSOR_RUN, status: 'waiting_input', started_at: null, ended_at: null, usage: null,
      model: null, attempts: [], error_code: null, error_message: null,
    } as never)
    chat.foldSnapshotV2Surfaces(
      'c1',
      {
        conversation_id: 'c1',
        sequence: 9,
        events: [],
        session: null,
        task_summaries: { [TASK_ID]: v6Summary() },
        task_decisions: { [TASK_ID]: decisionBinding() },
      },
    )
    // The audit card files under the SAME task group the stream entry names.
    await vi.waitFor(
      () => {
        expect(wrapper.get('[data-testid="run-lane-task"]').text()).toBe(`Task group ${TASK_ID}`)
      },
      { timeout: wait },
    )
    // A mounted choice (the single interactive control at the stream site)
    // takes the maintained door with the hydrated binding's identity…
    const applied = {
      schema_version: 2,
      request_id: OPEN_REQUEST,
      task_id: TASK_ID,
      originating_run_id: ORIGIN_RUN,
      resuming_run_id: SUCCESSOR_RUN,
      grant_id: SESSION_ID,
      allowance_revision: 8,
      task: { ...v6Summary(), pending_decision_id: null },
    }
    mockSubmitV2.mockReset().mockResolvedValue(applied as never)
    const choice = wrapper.get('[data-testid="task-decision-v6-choice-continue_execution"]')
    await choice.trigger('click')
    expect(mockSubmitV2.mock.calls).toHaveLength(1)
    expect(mockSubmitV2.mock.calls[0][0]).toBe(TASK_ID)
    // …and the read-back lands on the card.
    const store = useTaskProgressStore()
    await vi.waitFor(
      () => {
        expect(store.cardsV2.get(TASK_ID)!.lastResult).toEqual(applied)
      },
      { timeout: wait },
    )
    // THE PARENT-TREE PROOF: the RunCard subtree under the ChatView tree
    // renders the resolved v6 RESULT for the same durable task id — reached
    // through the named linkage, not by supplying `cardV2` to a bare RunCard.
    await vi.waitFor(
      () => {
        expect(wrapper.find('[data-testid="task-decision-result"]').exists()).toBe(true)
      },
      { timeout: wait },
    )
    expect(wrapper.get('[data-testid="task-decision-result"]').text()).toBe('Applied result · Partial')
    expect(wrapper.get('[data-testid="task-decision-result-grant"]').text()).toBe('Grant confirmed by this result')
    wrapper.unmount()
  })
})
