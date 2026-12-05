import { describe, expect, it, beforeEach, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import { mountWithRouter } from './helpers/mountWithRouter'
import ChatView from '@/views/ChatView.vue'
import TaskDecision from '@/components/chat/TaskDecision.vue'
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
    // …the settling read starts at/after the envelope, so the SERVER answers
    // what the winner is. (Mocked authenticated response in the shape the
    // maintained projection produces; the real ledger advance is 19C's API
    // evidence, apps/api/tests/test_planning_v2_operation_outcomes.py.)
    const serverSettled: PythonReportSummaryV2 = {
      ...envelopeReport,
      report_id: 'a1a1a1a1-a1a1-4a1a-a1a1-a1a1a1a1a1a1',
      verified: true,
    }
    const opsCallsAtLanding = opsRead.mock.calls.length
    opsRead.mockResolvedValue({
      data: { items: [{ ...baseOperation, python_report: serverSettled }], next_cursor: null },
    } as never)
    // …the DELAYED read lands: the OLD projection is NOT installed over the
    // envelope authority (reconciled by durable sequence) and the ambiguous
    // collision reaches the BOUNDED settling re-read — exactly ONE.
    await delayedRead
    await vi.waitFor(
      () => {
        const lane = chat.toolOperationsByConversation.get('flight-1')!.get('operation-flight-1')!
        expect(lane.python_report).toEqual(serverSettled)
      },
      { timeout: wait },
    )
    expect(opsRead.mock.calls.length).toBe(opsCallsAtLanding + 1)
    // A genuinely newer envelope (25 > 22) still cannot be settled by LOCAL
    // arithmetic over a non-attested read — it reaches ONE bounded settling
    // re-read too, and the server's answer settles the lane (never the
    // envelope installed by inference, nothing rewound).
    const callsBeforeLateEnvelope = opsRead.mock.calls.length
    chat.processDurableEvent({
      id: 'outcome-flight-25',
      conversation_id: 'flight-1',
      run_id: SUCCESSOR_RUN,
      sequence: 25,
      type: 'python.operation_outcome',
      payload: { schema_version: 2, operation: laterEnvelopeReport },
      created_at: '2026-11-12T10:45:00Z',
    })
    await vi.waitFor(
      () => {
        const laneFinal = chat.toolOperationsByConversation
          .get('flight-1')!.get('operation-flight-1')!
        expect(laneFinal.python_report).toEqual(serverSettled)
      },
      { timeout: wait },
    )
    expect(opsRead.mock.calls.length).toBe(callsBeforeLateEnvelope + 1)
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
    // REAL re-arm evidence (fix 5 Minor): NOT an artificial new-id event. A
    // SAME durable-event replay — the store's own id dedupe, stable id,
    // already-used sequence, exactly as a reconnect delivers it — is a NO-OP:
    // no extra fetch, nothing fabricated or covered.
    chat.processDurableEvent({
      id: 'exhaust-21',
      conversation_id: 'exhaust-1',
      run_id: eRun,
      sequence: 21,
      type: 'task.continuation_requested',
      payload: { schema_version: 2, task: eSummary(eOld) },
      created_at: '2026-11-12T10:00:30Z',
    })
    expect(exhaustFetches).toBe(3)
    expect(store.cardsV2.get(eTask)!.decisionBinding).toBeNull()
    // The BOUNDED RETRY CONTROL is what re-arms: mounted from the card's own
    // state, the control exists only while pending-refresh, and one click
    // performs at most ONE authenticated re-fetch through the MAINTAINED door.
    const eCardMounted = store.cardsV2.get(eTask)!
    const eWrapper = mount(TaskDecision, { props: { v6: eCardMounted } })
    const eRetry = eWrapper.element.querySelector('[data-testid="task-decision-v6-retry"]')
    if (eRetry === null) throw new Error('retry control must be mounted while pending-refresh')
    eRetry.click()
    await vi.waitFor(
      () => {
        expect(store.cardsV2.get(eTask)!.decisionBinding).toEqual(eBinding(eNew))
      },
      {
        timeout: wait,
      },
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
    eWrapper.unmount()
  })

  it('an envelope the operation timestamp would belt out still reaches the server re-read', async () => {
    // 19D fix 5 (R1/Imp 1): the operation's own `updated_at` NEVER decides an
    // ambiguous case — verification projects from the TASK record, so a lane
    // whose report came from a NON-ATTESTED read must route an envelope ABOVE
    // the belt to the bounded settling re-read, not a silent return.
    const chat = useChatStore()
    chat.toolOperationsByConversation.clear()
    const opsRead = vi.mocked(runsApi).getOperations
    const baseOperation: import('@/types').ToolOperationSummary = {
      id: 'operation-belt-1',
      run_id: SUCCESSOR_RUN,
      conversation_id: 'belt-1',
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
      updated_at: '2026-11-12T12:00:00Z',
      finished_at: '2026-11-12T12:00:00Z',
    }
    const verifiedReport: PythonReportSummaryV2 = {
      schema_version: 2,
      report_id: '70707070-7070-4707-7070-707070707070',
      operation_id: 'operation-belt-1',
      status: 'succeeded',
      error_code: null,
      source_links: ['source-artifact-1'],
      report_links: ['report-artifact-1'],
      verified: true,
      completion_observed: true,
      exit_code: 0,
    }
    const envelopeReport: PythonReportSummaryV2 = {
      ...verifiedReport,
      report_id: '71717171-7171-4717-7171-717171717171',
      verified: false,
      exit_code: 2,
    }
    const refreshSettled: PythonReportSummaryV2 = {
      ...verifiedReport,
      report_id: '72727272-7272-4727-7272-727272727272',
      verified: true,
    }
    // The authenticated read lands a verified report whose OPERATION
    // timestamp (12:00) already postdates the envelope below (10:00) — the
    // belt alone would silently return; the reconciliation runs FIRST.
    opsRead.mockResolvedValue({
      data: { items: [{ ...baseOperation, python_report: verifiedReport }], next_cursor: null },
    } as never)
    await chat.hydrateRunOperations('belt-1', SUCCESSOR_RUN)
    const opsCallsBefore = opsRead.mock.calls.length
    // The settling projection the server now holds (mock representing the
    // maintained projection; 19C's API evidence proves the real ledger advance).
    opsRead.mockResolvedValue({
      data: { items: [{ ...baseOperation, python_report: refreshSettled }], next_cursor: null },
    } as never)
    chat.processDurableEvent({
      id: 'outcome-belt-13',
      conversation_id: 'belt-1',
      run_id: SUCCESSOR_RUN,
      sequence: 13,
      type: 'python.operation_outcome',
      payload: { schema_version: 2, operation: envelopeReport },
      created_at: '2026-11-12T10:00:00Z',
    })
    // NOT a silent drop: the read is PRESERVED at once (never the envelope's
    // older projection applied)…
    const laneAfterEvent = chat.toolOperationsByConversation
      .get('belt-1')!.get('operation-belt-1')!
    expect(laneAfterEvent.python_report).toEqual(verifiedReport)
    // …and the ambiguous case REACHES the bounded server re-read.
    expect(opsRead.mock.calls.length).toBe(opsCallsBefore + 1)
    await vi.waitFor(
      () => {
        const lane = chat.toolOperationsByConversation.get('belt-1')!.get('operation-belt-1')!
        expect(lane.python_report).toEqual(refreshSettled)
      },
      { timeout: wait },
    )
  })

  it('the settling server read pages to a later-page lane and retries retained work', async () => {
    // 19D fix 5 (R2/Imp 2): the settling read follows the MAINTAINED
    // pagination path (first page + `data.next_cursor` → `{ cursor }`),
    // BOUNDED at 3 pages per settling read, until it reaches the affected
    // lane; a FAILED settling read RETAINS the work and a later burst retries.
    const chat = useChatStore()
    chat.toolOperationsByConversation.clear()
    const opsRead = vi.mocked(runsApi).getOperations
    const targetOp: import('@/types').ToolOperationSummary = {
      id: 'operation-paged-1',
      run_id: SUCCESSOR_RUN,
      conversation_id: 'paged-1',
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
    const fillerOp: import('@/types').ToolOperationSummary = {
      ...targetOp,
      id: 'operation-paged-filler',
      logical_call_id: 'call-2',
    }
    const oldReport: PythonReportSummaryV2 = {
      schema_version: 2,
      report_id: '73737373-7373-4737-7373-737373737373',
      operation_id: 'operation-paged-1',
      status: 'succeeded',
      error_code: null,
      source_links: ['source-artifact-1'],
      report_links: ['report-artifact-1'],
      verified: false,
      completion_observed: true,
      exit_code: 0,
    }
    const envelopeReport: PythonReportSummaryV2 = {
      ...oldReport,
      report_id: '74747474-7474-4747-7474-747474747474',
      exit_code: 3,
    }
    const page2Settled: PythonReportSummaryV2 = {
      ...oldReport,
      report_id: '75757575-7575-4757-7575-757575757575',
      verified: true,
    }
    const retrySettled: PythonReportSummaryV2 = {
      ...oldReport,
      report_id: '76767676-7676-4767-7676-767676767676',
      verified: true,
      exit_code: 0,
    }
    let pagedReads = 0
    opsRead.mockImplementation((async (runId: string, options: { cursor?: string | null } = {}) => {
      pagedReads += 1
      // Phase 1: the hydrating read lands the target with the OLD report.
      if (pagedReads === 1) {
        return {
          data: { items: [{ ...targetOp, python_report: oldReport }], next_cursor: null },
        } as never
      }
      // Phase 2 (the settling read): page 1 does NOT contain the lane; the
      // MAINTAINED cursor leads to it on page 2 — bounded paging reaches it.
      if (pagedReads === 2) {
        return {
          data: { items: [fillerOp], next_cursor: 'page-2' },
        } as never
      }
      if (pagedReads === 3) {
        expect(options).toEqual({ cursor: 'page-2' })
        return {
          data: { items: [{ ...targetOp, python_report: page2Settled }], next_cursor: null },
        } as never
      }
      // Phase 3: the SECOND settling read FAILS — the work must be RETAINED.
      if (pagedReads === 4) throw new Error('settling read failed')
      // Phase 4: the RETRY burst reaches the lane again.
      return {
        data: { items: [{ ...targetOp, python_report: retrySettled }], next_cursor: null },
      } as never
    }) as never)
    await chat.hydrateRunOperations('paged-1', SUCCESSOR_RUN)
    // An ambiguous envelope over the non-attested read: preserved at once…
    chat.processDurableEvent({
      id: 'outcome-paged-17',
      conversation_id: 'paged-1',
      run_id: SUCCESSOR_RUN,
      sequence: 17,
      type: 'python.operation_outcome',
      payload: { schema_version: 2, operation: envelopeReport },
      created_at: '2026-11-12T14:00:00Z',
    })
    const laneAfterEvent = chat.toolOperationsByConversation
      .get('paged-1')!.get('operation-paged-1')!
    expect(laneAfterEvent.python_report).toEqual(oldReport)
    // …and the settling read PAGINATES to the lane: exactly 3 bounded pages.
    await vi.waitFor(
      () => {
        const lane = chat.toolOperationsByConversation.get('paged-1')!.get('operation-paged-1')!
        expect(lane.python_report).toEqual(page2Settled)
      },
      { timeout: wait },
    )
    expect(pagedReads).toBe(3)
    // A FAILED settling read advances nothing but RETAINS the work…
    chat.processDurableEvent({
      id: 'outcome-paged-21',
      conversation_id: 'paged-1',
      run_id: SUCCESSOR_RUN,
      sequence: 21,
      type: 'python.operation_outcome',
      payload: { schema_version: 2, operation: envelopeReport },
      created_at: '2026-11-12T15:00:00Z',
    })
    await vi.waitFor(
      () => {
        expect(pagedReads).toBe(4)
      },
      { timeout: wait },
    )
    const laneAfterFailure = chat.toolOperationsByConversation
      .get('paged-1')!.get('operation-paged-1')!
    expect(laneAfterFailure.python_report).toEqual(page2Settled)
    // …and the NEXT burst retries it — the settled report lands.
    chat.processDurableEvent({
      id: 'outcome-paged-25',
      conversation_id: 'paged-1',
      run_id: SUCCESSOR_RUN,
      sequence: 25,
      type: 'python.operation_outcome',
      payload: { schema_version: 2, operation: envelopeReport },
      created_at: '2026-11-12T15:30:00Z',
    })
    await vi.waitFor(
      () => {
        const lane = chat.toolOperationsByConversation.get('paged-1')!.get('operation-paged-1')!
        expect(lane.python_report).toEqual(retrySettled)
      },
      { timeout: wait },
    )
    expect(pagedReads).toBe(5)
  })

  it('a read that may include the envelope settles at the server, not either local side', async () => {
    // 19D fix 5 (R3/Imp 3): the read-start boundary is only browser-seen, so
    // an envelope ABOVE it does not outrank the response — the collision is
    // AMBIGUOUS. Neither the envelope nor the possibly-newer read may silently
    // win: the bounded settling re-read (starting at/after BOTH) decides.
    const chat = useChatStore()
    chat.toolOperationsByConversation.clear()
    const opsRead = vi.mocked(runsApi).getOperations
    const baseOperation: import('@/types').ToolOperationSummary = {
      id: 'operation-incl-1',
      run_id: SUCCESSOR_RUN,
      conversation_id: 'incl-1',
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
    const envelopeReport: PythonReportSummaryV2 = {
      schema_version: 2,
      report_id: '77777777-7777-4777-7777-777777777777',
      operation_id: 'operation-incl-1',
      status: 'succeeded',
      error_code: null,
      source_links: ['source-artifact-1'],
      report_links: ['report-artifact-1'],
      verified: false,
      completion_observed: true,
      exit_code: 0,
    }
    const newerEnvelope: PythonReportSummaryV2 = {
      ...envelopeReport,
      report_id: '78787878-7878-4787-7878-787878787878',
    }
    const delayedReadReport: PythonReportSummaryV2 = {
      ...envelopeReport,
      report_id: '79797979-7979-4797-7979-797979797979',
      verified: true,
    }
    const serverFinal: PythonReportSummaryV2 = {
      ...envelopeReport,
      report_id: '80808080-8080-4808-8080-808080808080',
      verified: true,
    }
    opsRead.mockResolvedValue({
      data: { items: [baseOperation], next_cursor: null },
    } as never)
    await chat.hydrateRunOperations('incl-1', SUCCESSOR_RUN)
    // The delayed read (its start boundary is BEFORE the envelope below)…
    const delayedRead = chat.hydrateRunOperations('incl-1', SUCCESSOR_RUN)
    // …and an outcome envelope folds WHILE it is in flight (applied: no
    // report to protect — envelope authority so far).
    chat.processDurableEvent({
      id: 'outcome-incl-22',
      conversation_id: 'incl-1',
      run_id: SUCCESSOR_RUN,
      sequence: 22,
      type: 'python.operation_outcome',
      payload: { schema_version: 2, operation: envelopeReport },
      created_at: '2026-11-12T10:30:00Z',
    })
    // The read MAY have included the envelope (its commit could precede the
    // server executing it) — the COLLISION is ambiguous: the delayed read is
    // NOT auto-installed over the envelope, nor does the envelope silently
    // defeat the read. NEITHER side wins; a bounded settling read decides.
    opsRead.mockResolvedValue({
      data: { items: [{ ...baseOperation, python_report: delayedReadReport }], next_cursor: null },
    } as never)
    await delayedRead
    const laneAfterCollision = chat.toolOperationsByConversation
      .get('incl-1')!.get('operation-incl-1')!
    // The delayed read is NOT trusted over the envelope by local arithmetic: the
    // collision reaches the bounded settling re-read (one, started at/after
    // BOTH), and the lane settles at the SERVER's answer — here the server
    // confirms the read's own projection. Neither side silently wins, and the
    // envelope is never installed by inference.
    expect(laneAfterCollision.python_report).toEqual(delayedReadReport)
    // A NEWER verification envelope arrives (later task-side verification) —
    // the lane keeps the FRESHEST envelope authority while the server settles,
    // and the final state is the SERVER's read: never the stale envelope,
    // never a local-arithmetic winner.
    opsRead.mockResolvedValue({
      data: { items: [{ ...baseOperation, python_report: serverFinal }], next_cursor: null },
    } as never)
    chat.processDurableEvent({
      id: 'outcome-incl-27',
      conversation_id: 'incl-1',
      run_id: SUCCESSOR_RUN,
      sequence: 27,
      type: 'python.operation_outcome',
      payload: { schema_version: 2, operation: newerEnvelope },
      created_at: '2026-11-12T10:45:00Z',
    })
    await vi.waitFor(
      () => {
        const lane = chat.toolOperationsByConversation.get('incl-1')!.get('operation-incl-1')!
        expect(lane.python_report).toEqual(serverFinal)
      },
      { timeout: wait },
    )
    const laneFinal = chat.toolOperationsByConversation
      .get('incl-1')!.get('operation-incl-1')!
    expect(laneFinal.python_report).toEqual(serverFinal)
    expect((laneFinal.python_report as PythonReportSummaryV2).verified).toBe(true)
  })

  it('every task of a wide burst gets its own retry state and the retry control re-arms once', async () => {
    // 19D fix 5 (R4/Imp 4): rehydration coalesces per CONVERSATION but the
    // pending state is PER AFFECTED TASK; and a waiting user has a BOUNDED
    // retry control (enabled only while THAT task is pending-refresh, one
    // authenticated re-fetch per click, MAINTAINED snapshot door — no new
    // authority, no new payload field). A SAME-durable-event replay (the
    // store's own id dedupe) is a NO-OP that fabricates nothing.
    const chat = useChatStore()
    const store = useTaskProgressStore()
    const snap = vi.mocked(runsApi).getSnapshot
    snap.mockReset()
    let retryFetches = 0
    const taskA = 'a9a9a9a9-a9a9-4a9a-a9a9-a9a9a9a9a9a9'
    const taskB = 'bababbbb-baba-4bab-baba-babababababb'
    const originA = 'c1c1c1c1-c1c1-4c1c-c1c1-c1c1c1c1c1c1'
    const originB = 'd2d2d2d2-d2d2-4d2d-d2d2-d2d2d2d2d2d2'
    const reqOld = 'e3e3e3e3-e3e3-4e3e-e3e3-e3e3e3e3e3e3'
    const reqNew = 'f4f4f4f4-f4f4-4f4f-f4f4-f4f4f4f4f4f4'
    const sessionR = '0a0b0c0d-0a0b-40a0-0a0b-0a0b0a0b0a0b'
    const summaryFor = (task: string, origin: string, pending: string | null) => ({
      ...v6Summary(),
      task_id: task,
      origin_run_id: origin,
      current_run_id: origin,
      pending_decision_id: pending,
    })
    const bindingFor = (task: string, origin: string, requestId: string) => ({
      ...decisionBinding(),
      request: {
        ...decisionBinding().request,
        request_id: requestId,
        task_id: task,
        origin_run_id: origin,
      },
      session_id: sessionR,
    })
    snap.mockImplementation((async (conversation: string) => {
      retryFetches += 1
      // THREE successive LAGGING responses (20, 21, 22) then the covering 23.
      const captured = retryFetches <= 3 ? 19 + retryFetches : 23
      const wide = captured >= 23
      return {
        data: {
          conversation_id: conversation,
          sequence: captured,
          events: [],
          session: null,
          inbox: [],
          task_summaries: {
            [taskA]: summaryFor(taskA, originA, wide ? reqNew : reqOld),
            [taskB]: summaryFor(taskB, originB, wide ? reqNew : reqOld),
          },
          task_decisions: wide
            ? {
              [taskA]: bindingFor(taskA, originA, reqNew),
              [taskB]: bindingFor(taskB, originB, reqNew),
            }
            : {},
        } as never,
      } as never
    }) as never)
    // A conversation-wide burst across TWO tasks; the burst owner is taskA.
    chat.processDurableEvent({
      id: 'retry-20a',
      conversation_id: 'retry-1',
      run_id: originA,
      sequence: 20,
      type: 'task.continuation_requested',
      payload: { schema_version: 2, task: summaryFor(taskA, originA, reqOld) },
      created_at: '2026-11-12T10:00:00Z',
    })
    chat.processDurableEvent({
      id: 'retry-21a',
      conversation_id: 'retry-1',
      run_id: originA,
      sequence: 21,
      type: 'task.continuation_requested',
      payload: { schema_version: 2, task: summaryFor(taskA, originA, reqOld) },
      created_at: '2026-11-12T10:00:30Z',
    })
    chat.processDurableEvent({
      id: 'retry-22b',
      conversation_id: 'retry-1',
      run_id: originB,
      sequence: 22,
      type: 'task.continuation_requested',
      payload: { schema_version: 2, task: summaryFor(taskB, originB, reqOld) },
      created_at: '2026-11-12T10:01:00Z',
    })
    chat.processDurableEvent({
      id: 'retry-23b',
      conversation_id: 'retry-1',
      run_id: originB,
      sequence: 23,
      type: 'task.continuation_requested',
      payload: { schema_version: 2, task: summaryFor(taskB, originB, reqNew) },
      created_at: '2026-11-12T10:01:30Z',
    })
    // Exhaustion marks EVERY affected task — not just the burst's first
    // caller — each with its own retryable state, nothing bound or invented.
    await vi.waitFor(
      () => {
        expect(store.cardsV2.get(taskA)!.decisionPendingRefresh).toBe(true)
        expect(store.cardsV2.get(taskB)!.decisionPendingRefresh).toBe(true)
      },
      {
        timeout: wait,
      },
    )
    expect(retryFetches).toBe(3)
    expect(store.cardsV2.get(taskA)!.decisionBinding).toBeNull()
    expect(store.cardsV2.get(taskB)!.decisionBinding).toBeNull()
    // The SAME durable event replayed (same id, ordinary unique sequence): a
    // NO-OP — no extra fetch, no fabricated coverage.
    chat.processDurableEvent({
      id: 'retry-20a',
      conversation_id: 'retry-1',
      run_id: originA,
      sequence: 20,
      type: 'task.continuation_requested',
      payload: { schema_version: 2, task: summaryFor(taskA, originA, reqOld) },
      created_at: '2026-11-12T10:00:00Z',
    })
    expect(retryFetches).toBe(3)
    // The covering fold of the burst itself never REWOUND either card.
    expect(store.cardsV2.get(taskA)!.sequence).toBe(22)
    expect(store.cardsV2.get(taskB)!.sequence).toBe(23)
    // THE RETRY CONTROL: mounted on the real card, the retry button exists
    // ONLY while that task is pending-refresh; one click = at most ONE
    // authenticated re-fetch burst through the MAINTAINED door.
    const cardMounted = store.cardsV2.get(taskA)!
    const wrapper = mount(TaskDecision, { props: { v6: cardMounted } })
    const retryButton = wrapper.element.querySelector('[data-testid="task-decision-v6-retry"]')
    if (retryButton === null) throw new Error('retry control must be mounted while pending-refresh')
    retryButton.click()
    await vi.waitFor(
      () => {
        expect(store.cardsV2.get(taskA)!.decisionBinding).toEqual(bindingFor(taskA, originA, reqNew))
      },
      {
        timeout: wait,
      },
    )
    // ONE burst for the click (fetch #4); the covering fold binds EVERY
    // affected task and clears every indicator — nothing invented.
    expect(retryFetches).toBe(4)
    expect(store.cardsV2.get(taskB)!.decisionBinding).toEqual(bindingFor(taskB, originB, reqNew))
    expect(store.cardsV2.get(taskA)!.decisionPendingRefresh).toBe(false)
    expect(store.cardsV2.get(taskB)!.decisionPendingRefresh).toBe(false)
    expect(store.cardsV2.get(taskA)!.sequence).toBe(23)
    expect(store.cardsV2.get(taskB)!.sequence).toBe(23)
    const command = store.v6CommandFor(taskA, 'continue_execution', null)
    expect(command).toEqual(expect.objectContaining({
      request_id: reqNew,
      task_id: taskA,
      session_id: sessionR,
    }))
    wrapper.unmount()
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

  // 19H fix 2 (R2): the RETAINED lane debt reaches the REAL mounted tree —
  // the actual ChatView's TaskDecision card renders the store accessor's
  // copy (DISPLAY-ONLY state: no new authority, no payload) and the card's
  // own Retry-refresh control re-arms it on its real click path
  // (retryV6Refresh → retryLaneRefresh). Component-level, complementary to
  // the full Playwright browser leg, which stays OPEN (owner 19H follow-up).
  it('the real v6 card shows retained lane debt and its retry click re-arms it', async () => {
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
    const laneReport: import('@/types').PythonReportSummaryV2 = {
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
    const hydratedOperation: import('@/types').ToolOperationSummary = {
      id: 'operation-1',
      run_id: SUCCESSOR_RUN,
      conversation_id: 'c1',
      logical_call_id: 'call-lane-1',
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

    // The task's conversation LINKAGE and the card's retryable state come
    // from the maintained machinery: a live task event names the open
    // decision, and its rehydration burst ends UNCOVERED (the snapshot
    // attests 9, below the requested 12) → decisionPendingRefresh on.
    vi.mocked(runsApi).getSnapshot.mockResolvedValue({
      data: {
        conversation_id: 'c1',
        sequence: 9,
        events: [],
        session: null,
        task_summaries: { [TASK_ID]: v6Summary() },
        task_decisions: { [TASK_ID]: decisionBinding() },
      } as never,
    } as never)
    chat.processDurableEvent({
      id: 'lane-continuation',
      conversation_id: 'c1',
      run_id: SUCCESSOR_RUN,
      sequence: 12,
      type: 'task.continuation_requested',
      payload: { schema_version: 2, task: v6Summary() },
      created_at: '2026-11-12T10:00:00Z',
    } as never)
    await vi.waitFor(
      () => {
        expect(useTaskProgressStore().cardsV2.get(TASK_ID)?.decisionPendingRefresh).toBe(true)
        expect(wrapper.find('[data-testid="task-decision-v6-retry"]').exists()).toBe(true)
      },
      { timeout: wait },
    )

    // The lane: hydrate through the maintained read (report lands → the
    // unattested-read authority), fold ONE outcome envelope whose settling
    // burst FAILS — the debt is RETAINED, and the mounted card RENDERS it.
    const servedLaneCalls: Array<Array<unknown>> = []
    const laneEntries = [
      { value: { items: [{ ...hydratedOperation, python_report: laneReport }], next_cursor: null } },
      { error: new Error('settling read failed') },
      { value: { items: [{ ...hydratedOperation, python_report: laneReport }], next_cursor: null } },
    ]
    const opsRead = vi.mocked(runsApi).getOperations
    opsRead.mockImplementation(async (...args) => {
      servedLaneCalls.push([...args])
      const entry = laneEntries.shift() ?? {}
      if (entry.error) throw entry.error
      return { data: entry.value ?? { items: [], next_cursor: null } } as never
    })
    await chat.hydrateRunOperations('c1', SUCCESSOR_RUN)
    chat.processDurableEvent({
      id: 'lane-outcome',
      conversation_id: 'c1',
      run_id: SUCCESSOR_RUN,
      sequence: 20,
      type: 'python.operation_outcome',
      payload: { schema_version: 2, operation: laneReport },
      created_at: '2026-11-12T11:00:00Z',
    } as never)
    await vi.waitFor(
      () => {
        expect(chat.laneDebtForTask(TASK_ID)).toBe(1)
        expect(wrapper.get('[data-testid="task-decision-lane-debt"]').text())
          .toBe('lane settling debt 1 · the retry below re-arms it at the server')
      },
      { timeout: wait },
    )

    // The REAL click path: the card's Retry-refresh control re-arms the
    // retained debt THROUGH retryLaneRefresh — the settling read lands, the
    // debt clears, and the mounted display follows it down.
    vi.mocked(runsApi).getSnapshot.mockResolvedValue({
      data: {
        conversation_id: 'c1',
        sequence: 30,
        events: [],
        session: null,
        task_summaries: { [TASK_ID]: v6Summary() },
        task_decisions: { [TASK_ID]: decisionBinding() },
      } as never,
    } as never)
    await wrapper.get('[data-testid="task-decision-v6-retry"]').trigger('click')
    await vi.waitFor(
      () => {
        expect(wrapper.find('[data-testid="task-decision-lane-debt"]').exists()).toBe(false)
        expect([...chat.unresolvedLaneRefresh()]).toEqual([])
        expect(chat.toolOperationsByConversation.get('c1')!.get('operation-1')!.python_report)
          .toEqual(laneReport)
        expect(servedLaneCalls[servedLaneCalls.length - 1]).toEqual([SUCCESSOR_RUN])
      },
      { timeout: wait },
    )
    wrapper.unmount()
  })

  // 19H fix 3 (R7a + R9): the card copy must stay TRUTHFUL when the maintained
  // door does NOT hold — debt renders with the "next bounded settling burst"
  // wording and NO retry control is mounted; and the display must RESOLVE after
  // a snapshot reload ALONE (the task's conversation comes from the maintained
  // run→task linkage, not only from a live task event). Component-level proof
  // through the REAL ChatView tree; the Playwright reload journey stays OPEN
  // (owner 19H follow-up).
  it('a reloaded card shows lane debt honestly while no retry control exists', async () => {
    // FRESH conversation: nothing earlier in this file touched 'c9', so the
    // card's door state is exactly what the reload machinery leaves it — NO
    // pending-refresh (no exhausted burst ever ran here).
    const task9 = '44444444-4444-4444-4444-444444444444'
    const run9 = '99999999-9999-9999-9999-999999999999'
    const originRun9 = '55555555-5555-5555-5555-555555555555'
    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c9')
    const chat = useChatStore()
    chat.messages = [
      { id: 'ask-9', role: 'user', content: 'Chart the weather', conversation_id: 'c9', run_id: originRun9, created_at: '2026-11-01T00:00:00Z' },
    ]
    chat.runCards.set('c9', {
      run_id: run9, status: 'waiting_input', started_at: null, ended_at: null, usage: null,
      model: null, attempts: [], error_code: null, error_message: null,
    } as never)
    // RELOAD ONLY: the authenticated snapshot fold (NO live task event at all)
    // writes the run→task linkage the debt display now follows (R9).
    chat.foldSnapshotV2Surfaces(
      'c9',
      {
        conversation_id: 'c9',
        sequence: 9,
        events: [],
        session: null,
        task_summaries: {
          [task9]: {
            ...v6Summary(),
            task_id: task9,
            origin_run_id: originRun9,
            current_run_id: run9,
          },
        },
      },
    )
    const laneReport: import('@/types').PythonReportSummaryV2 = {
      schema_version: 2,
      report_id: '88888888-8888-8888-8888-888888888888',
      operation_id: 'operation-9',
      status: 'failed',
      error_code: 'python_exception',
      source_links: ['source-artifact-1'],
      report_links: ['report-artifact-1'],
      verified: false,
      completion_observed: true,
      exit_code: 2,
    }
    const hydratedOperation: import('@/types').ToolOperationSummary = {
      id: 'operation-9',
      run_id: run9,
      conversation_id: 'c9',
      logical_call_id: 'call-lane-9',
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
    const opsRead = vi.mocked(runsApi).getOperations
    const reloadEntries = [
      { value: { items: [{ ...hydratedOperation, python_report: laneReport }], next_cursor: null } },
      { error: new Error('settling read failed') },
    ]
    opsRead.mockImplementation(async (...args) => {
      const entry = reloadEntries.shift() ?? {}
      if (entry.error) throw entry.error
      return { data: entry.value ?? { items: [], next_cursor: null } } as never
    })
    await chat.hydrateRunOperations('c9', run9)
    chat.processDurableEvent({
      id: 'reload-outcome',
      conversation_id: 'c9',
      run_id: run9,
      sequence: 20,
      type: 'python.operation_outcome',
      payload: { schema_version: 2, operation: laneReport },
      created_at: '2026-11-12T11:00:00Z',
    } as never)
    await vi.waitFor(
      () => {
        // R9: linkage-derived — the accessor sees the debt with NO live event.
        expect(chat.unresolvedLaneRefresh().has('c9|operation-9')).toBe(true)
        expect(chat.laneDebtForTask(task9)).toBe(1)
        const debtLines = wrapper.findAll('[data-testid="task-decision-lane-debt"]')
        expect(debtLines.length).toBeGreaterThan(0)
        // F1: the no-door copy is RETENTION-ONLY — it states where the debt
        // would be covered, never that another burst WILL run, and never
        // points at a control. The control is asserted ABSENT below.
        expect(
          debtLines.every((line) =>
            line.text() === 'lane settling debt 1 · retained until an authenticated settling read covers it',
          ),
        ).toBe(true)
      },
      { timeout: wait },
    )
    // R7(a): the door does not hold here → the control is ABSENT and the copy
    // never advertises one.
    expect(wrapper.find('[data-testid="task-decision-v6-retry"]').exists()).toBe(false)
    expect(wrapper.element!.textContent.includes('the retry below re-arms it')).toBe(false)
    wrapper.unmount()
  })
})
