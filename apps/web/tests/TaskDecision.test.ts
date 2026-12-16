import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { mount } from '@vue/test-utils'
import { useTaskProgressStore } from '@/stores/taskProgress'
import { taskDecisionApi } from '@/services/api'
import TaskDecision from '@/components/chat/TaskDecision.vue'
import type { RecoveryAction, TaskCardState, TaskSummary } from '@/types'
// v6 mirror types (additive import line — 17B3's v6 decision surface).
import type { TaskCardStateV2, TaskSummaryV2, TaskDecisionResultV2, TaskDecisionBindingV2 } from '@/types'
import { submitTaskDecisionV2 } from '@/services/api'

// The five v6 controls the card mounts (TaskDecision.vue's V6_ORDER).
const V6_ALL_ACTIONS = ['continue_execution', 'authorize_repair_cycle', 'continue_and_repair', 'provide_guidance', 'stop_task']

// A decision card only ever offers what the records say is offerable, and a
// click sends a command bound to the exact request, revision and digest the
// card shows. Nothing here may choose for the reader: a suggestion is a label,
// and a bare "yes" in reply context is not a choice among recovery options.
vi.mock('@/services/api', () => ({
  default: { get: vi.fn(), post: vi.fn(), patch: vi.fn() },
  authApi: { login: vi.fn(), register: vi.fn(), logout: vi.fn() },
  conversationsApi: { list: vi.fn(), get: vi.fn() },
  modelProfilesApi: { list: vi.fn() },
  capabilitiesApi: { list: vi.fn() },
  preferencesApi: { get: vi.fn(), update: vi.fn() },
  runsApi: { submitTurn: vi.fn(), getSnapshot: vi.fn(), getRun: vi.fn(), getOperations: vi.fn(), cancelRun: vi.fn() },
  taskDecisionApi: { submit: vi.fn() },
  // The v6 door the store resolves at call time (services/api.ts:200) —
  // declared so the mounted-control lanes can watch it.
  submitTaskDecisionV2: vi.fn(),
}))

const mockSubmit = vi.mocked(taskDecisionApi)

const PLAN_ONE_REVIEW = 'a'.repeat(64)
const PLAN_TWO_REVIEW = 'b'.repeat(64)
const DIAGNOSIS_DIGEST = 'd'.repeat(64)

function card(pending: Record<string, unknown> | null, currentRevision = 1): TaskCardState {
  return {
    runId: 'run-1',
    sequence: 3,
    currentRevision,
    planRevisions: [
      { revision: 1, review_digest: PLAN_ONE_REVIEW, steps: [{ id: 'fetch', intent: 'Fetch the observations' }] },
    ],
    progress: {
      schema_version: 1,
      run_id: 'run-1',
      mode: 'copilot',
      revision: currentRevision,
      status: 'waiting',
      steps: [{ id: 'fetch', status: 'pending', attempt_count: 0, evidence_refs: [], outputs: [] }],
      skipped_steps: [],
      verified_outputs: [],
      last_disposition: 'none',
      pending_decision: null,
    },
    dispositions: [],
    pendingDecision: pending as unknown as TaskSummary['pending_decision'],
    resolvedDecisions: [],
    decisionError: null,
    readOnly: false,
  }
}

function mountDecision(cardValue: TaskCardState, readOnly = false) {
  return mount(TaskDecision, { props: { card: { ...cardValue, readOnly }, readOnly } })
}

describe('TaskDecision', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    setActivePinia(createPinia())
  })

  it('disables both approval buttons while the shared request is submitting', () => {
    const wrapper = mountDecision({ ...card({ request_id: 'r', kind: 'plan_confirmation', plan_revision: 1 }), submitting: true })
    expect(wrapper.get('[data-testid="task-decision-confirm"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[data-testid="task-decision-reject"]').attributes('disabled')).toBeDefined()
    expect(wrapper.text()).toContain('Sending choice')
  })

  it('oldRevisionButtonsCannotApproveNewPlan', async () => {
    const store = useTaskProgressStore()
    store.handleEvent({
      id: 'e1', conversation_id: 'c1', run_id: 'run-1', sequence: 1, type: 'task.plan_proposed',
      payload: { schema_version: 1, run_id: 'run-1', revision: 1, mode: 'copilot', review_digest: PLAN_ONE_REVIEW, steps: [{ id: 'fetch', intent: 'Fetch the observations', depends_on: [] }] },
      created_at: '',
    })
    store.handleEvent({
      id: 'e2', conversation_id: 'c1', run_id: 'run-1', sequence: 2, type: 'task.decision_requested',
      payload: { schema_version: 1, run_id: 'run-1', revision: 1, request_id: 'request-1', kind: 'plan_confirmation', prompt: 'Confirm this plan?', expires_at: '2026-11-10T00:00:00Z' },
      created_at: '',
    })
    // A repair published a new revision: the confirmation the old card
    // offered belongs to a plan no longer under review.
    store.handleEvent({
      id: 'e3', conversation_id: 'c1', run_id: 'run-1', sequence: 3, type: 'task.plan_proposed',
      payload: { schema_version: 1, run_id: 'run-1', revision: 2, mode: 'copilot', review_digest: PLAN_TWO_REVIEW, steps: [{ id: 'fetch', intent: 'Fetch the observations', depends_on: [] }] },
      created_at: '',
    })

    expect(store.decisionActionsDisabled('run-1')).toBe(true)
    const wrapper = mountDecision(store.cards.get('run-1')!)
    const choices = wrapper.findAll('button')
    expect(choices).toHaveLength(2)
    expect(choices.map((button) => button.attributes('aria-disabled'))).toEqual(['true', 'true'])
    await wrapper.get('[data-testid="task-decision-confirm"]').trigger('click')
    expect(wrapper.emitted('respond')).toBe(undefined)
    expect(wrapper.get('[data-testid="task-decision-stale"]').text()).toContain('superseded')

    // A hand-built command for the old revision is refused the same way.
    await store.submitTaskDecision(
      'run-1',
      {
        client_request_id: '11111111-1111-1111-1111-111111111111',
        request_id: 'request-1',
        plan_revision: 1,
        expected_digest: PLAN_ONE_REVIEW,
        action: 'confirm',
      },
    )
    expect(mockSubmit.submit.mock.calls).toHaveLength(0)
    wrapper.unmount()
  })

  it('rejectCancelExpiryAndReadOnlyScopeDisableActions', async () => {
    const store = useTaskProgressStore()
    for (const state of ['rejected', 'cancelled', 'expired']) {
      store.handleEvent({
        id: `p-${state}`, conversation_id: 'c1', run_id: `run-${state}`, sequence: 1, type: 'task.plan_proposed',
        payload: { schema_version: 1, run_id: `run-${state}`, revision: 1, mode: 'copilot', review_digest: PLAN_ONE_REVIEW, steps: [{ id: 'fetch', intent: 'Fetch the observations', depends_on: [] }] },
        created_at: '',
      })
      store.handleEvent({
        id: `ask-${state}`, conversation_id: 'c1', run_id: `run-${state}`, sequence: 2, type: 'task.decision_requested',
        payload: { schema_version: 1, run_id: `run-${state}`, revision: 1, request_id: `request-${state}`, kind: 'plan_confirmation', prompt: 'Confirm this plan?', expires_at: '2026-11-10T00:00:00Z' },
        created_at: '',
      })
      store.handleEvent({
        id: `end-${state}`, conversation_id: 'c1', run_id: `run-${state}`, sequence: 3, type: 'task.decision_resolved',
        payload: { schema_version: 1, run_id: `run-${state}`, revision: 1, request_id: `request-${state}`, state },
        created_at: '',
      })

      const open = store.cards.get(`run-${state}`)!
      expect(open.pendingDecision).toBe(null)
      // The recorded outcome stands: the card shows what happened, never a
      // second local task waiting for the same choice.
      expect(open.resolvedDecisions.map((entry) => entry.state)).toEqual([state])
      expect(store.decisionActionsDisabled(`run-${state}`)).toBe(true)
      await store.submitTaskDecision(
        `run-${state}`,
        {
          client_request_id: '22222222-2222-2222-2222-222222222222',
          request_id: `request-${state}`,
          plan_revision: 1,
          expected_digest: PLAN_ONE_REVIEW,
          action: 'confirm',
        },
      )
    }
    expect(mockSubmit.submit.mock.calls).toHaveLength(0)

    const settled = mountDecision(store.cards.get('run-rejected')!)
    expect(settled.findAll('button')).toHaveLength(0)
    settled.unmount()

    // A read-only or archived scope cannot answer either: the controls stay
    // where they are, but the recorded state is what stands.
    const readOnlyCard = card({
      request_id: 'request-readonly',
      kind: 'plan_confirmation',
      plan_revision: 1,
      expected_digest: PLAN_ONE_REVIEW,
      expires_at: '2026-11-10T00:00:00Z',
    })
    const readOnly = mountDecision(readOnlyCard, true)
    const readOnlyChoices = readOnly.findAll('button')
    expect(readOnlyChoices).toHaveLength(2)
    expect(readOnlyChoices.map((node) => node.attributes('aria-disabled'))).toEqual(['true', 'true'])
    await readOnly.get('[data-testid="task-decision-confirm"]').trigger('click')
    expect(readOnly.emitted('respond')).toBe(undefined)
    readOnly.unmount()
  })

  it('autoRecoveryShowsDiagnosisAndThreeExplicitChoices', async () => {
    const store = useTaskProgressStore()
    store.handleEvent({
      id: 'r1', conversation_id: 'c1', run_id: 'run-recovery', sequence: 1, type: 'task.plan_proposed',
      payload: {
        schema_version: 1, run_id: 'run-recovery', revision: 1, mode: 'auto', review_digest: PLAN_ONE_REVIEW,
        steps: [{ id: 'fetch', intent: 'Fetch the observations', depends_on: [] }],
      },
      created_at: '',
    })
    store.handleEvent({
      id: 'r2', conversation_id: 'c1', run_id: 'run-recovery', sequence: 2, type: 'task.decision_requested',
      payload: {
        schema_version: 1, run_id: 'run-recovery', revision: 1, request_id: 'request-recovery', kind: 'recovery',
        prompt: 'The fetch may have run without completing. Choose how to carry on.',
        expires_at: '2026-11-10T00:00:00Z',
        diagnosis: {
          plan_revision: 1,
          plan_digest: PLAN_ONE_REVIEW,
          step_id: 'fetch',
          attempt: 1,
          explanation: 'The fetch ended without publishing its output.',
          evidence_refs: ['artifact:11111111-1111-1111-1111-111111111111'],
          unknowns: ['Whether the command finished after the stream stopped'],
          risks: ['Repeating the step may fetch the same source twice'],
          blockers: [],
          eligible_actions: ['abort', 'repeat_step', 'continue_next'] as RecoveryAction[],
          recommended_action: 'continue_next' as RecoveryAction,
          digest: DIAGNOSIS_DIGEST,
        },
      },
      created_at: '',
    })

    const open = store.cards.get('run-recovery')!
    const wrapper = mountDecision(open)
    const recoveryButtonLabels = wrapper.findAll('[data-testid="task-decision-choice"]').map((node) => node.text())
    expect(recoveryButtonLabels).toEqual(['Abort', 'Repeat the step', 'Continue to the next step'])
    expect(wrapper.get('[data-testid="task-decision-diagnosis"]').text()).toContain('The fetch ended without publishing its output.')
    expect(wrapper.get('[data-testid="task-decision-unknowns"]').text()).toContain('Whether the command finished after the stream stopped')
    expect(wrapper.get('[data-testid="task-decision-risks"]').text()).toContain('Repeating the step may fetch the same source twice')
    // A recommendation is a label the reader may act on: it is never
    // preselected and never submitted on the reader's behalf.
    expect(wrapper.get('[data-testid="task-decision-recommended"]').text()).toBe('Suggested: Continue to the next step')
    expect(wrapper.findAll('[data-testid="task-decision-choice"]')).toHaveLength(3)
    expect(wrapper.find('[data-testid="task-decision-choice"]').attributes('aria-disabled')).toBe(undefined)
    const automaticRecoverySubmissions = mockSubmit.submit.mock.calls
    expect(automaticRecoverySubmissions).toHaveLength(0)

    // Choosing is one thing and sending another: only an explicit click binds.
    const recoveryPayload = store.commandFor('run-recovery', 'continue_next')
    expect(recoveryPayload!.expected_digest).toBe(open.pendingDecision!.expected_digest)
    expect(recoveryPayload!.expected_digest).toBe(DIAGNOSIS_DIGEST)
    expect(recoveryPayload!.request_id).toBe('request-recovery')
    wrapper.unmount()
  })

  it('unavailableRecoveryChoiceShowsReasonWithoutFallback', async () => {
    const store = useTaskProgressStore()
    store.handleEvent({
      id: 'u1', conversation_id: 'c1', run_id: 'run-unavailable', sequence: 1, type: 'task.plan_proposed',
      payload: {
        schema_version: 1, run_id: 'run-unavailable', revision: 1, mode: 'auto', review_digest: PLAN_ONE_REVIEW,
        steps: [{ id: 'fetch', intent: 'Fetch the observations', depends_on: [] }],
      },
      created_at: '',
    })
    store.handleEvent({
      id: 'u2', conversation_id: 'c1', run_id: 'run-unavailable', sequence: 2, type: 'task.decision_requested',
      payload: {
        schema_version: 1, run_id: 'run-unavailable', revision: 1, request_id: 'request-unavailable', kind: 'recovery',
        prompt: 'The step may already be running.',
        expires_at: '2026-11-10T00:00:00Z',
        diagnosis: {
          plan_revision: 1,
          plan_digest: PLAN_ONE_REVIEW,
          step_id: 'fetch',
          attempt: 1,
          explanation: 'The step was interrupted while its command may still have been running.',
          evidence_refs: [],
          unknowns: ['Whether the interrupted command finished'],
          risks: [],
          blockers: ['A command for this step may still be running'],
          eligible_actions: ['abort', 'continue_next'] as RecoveryAction[],
          recommended_action: null,
          digest: DIAGNOSIS_DIGEST,
        },
      },
      created_at: '',
    })

    const open = store.cards.get('run-unavailable')!
    expect(open.pendingDecision!.diagnosis!.eligible_actions).toEqual(['abort', 'continue_next'] as RecoveryAction[])
    const wrapper = mountDecision(open)
    const choices = wrapper.findAll('[data-testid="task-decision-choice"]')
    expect(choices).toHaveLength(3)
    expect(choices.map((node) => node.attributes('aria-disabled'))).toEqual([undefined, 'true', undefined])
    expect(wrapper.get('[data-testid="task-decision-reason-repeat_step"]').text()).toBe('A command for this step may still be running')

    // A keyboard user can still reach every control: disabled is not removed.
    expect(wrapper.find('[data-testid="task-decision-choice-repeat_step"]').exists()).toBe(true)
    await wrapper.get('[data-testid="task-decision-choice-repeat_step"]').trigger('click')
    expect(wrapper.emitted('respond')).toBe(undefined)

    // A bare "yes" in reply context chooses none of them.
    expect(store.replyToDecision('run-unavailable', 'yes')).toBe(null)
    const automaticRecoverySubmissions = mockSubmit.submit.mock.calls
    expect(automaticRecoverySubmissions).toHaveLength(0)
    wrapper.unmount()
  })

  // --- 17B3 v6 decision-surface legs (TaskCardStateV2, the 17B2 fold) -----
  //
  // The v6 card carries the maintained TaskSummaryV2 projection field-for-
  // field (attempt DATA for the attempt label P1, allowance lines in the
  // public six dimensions, the hard cap P4, the durable disposition word
  // P5). The card renders ONLY what these records carry — labels are display
  // words over vocabulary fields that stay strings, and a capped dimension
  // removes the three continuation controls' clicks without removing the
  // controls themselves.
  const taskUuidV6 = (letter: string): string =>
    `00000000-0000-0000-0000-00000000000${letter}00-000000000000`

  // 19D item 4: the fixtures quote ONLY the public six dimensions
  // (steps/tool_calls/model_turns/generation_attempts/output_tokens/active_ms
  // — allowances.py:43); the fictional 'attempts'/'repair_cycles' words are
  // retired everywhere on the wire.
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
  const ALLOWANCE_CYCLES_CAPPED = {
    dimension: 'model_turns',
    consumed: 1,
    reserved: 1,
    effective_limit: 2,
    hard_cap: 2,
  }

  function v6Summary(overrides: Record<string, unknown> = {}): TaskSummaryV2 {
    return {
      schema_version: 2,
      task_id: taskUuidV6('c'),
      origin_run_id: taskUuidV6('a'),
      current_run_id: taskUuidV6('b'),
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
    } as TaskSummaryV2
  }

  function v6Card(overrides: Record<string, unknown> = {}): TaskCardStateV2 {
    const progress = v6Summary(overrides)
    return {
      task_id: progress.task_id,
      origin_run_id: progress.origin_run_id,
      current_run_id: progress.current_run_id,
      sequence: 5,
      currentRevision: progress.plan_revision,
      progress,
      pendingDecision: null,
      decisionError: null,
      readOnly: false,
      decisionBinding: null,
      lastResult: null,
    }
  }

  // 19D fix 1 (finding 4): an ANSWERABLE card is one the authenticated snapshot
  // read hydrated a binding for — the durable read names the open request AND
  // the binding carries the session identity the command must name. A card
  // without that pairing has nothing to answer with (see the pins below).
  const OPEN_REQUEST = taskUuidV6('f')
  const OPEN_BINDING: TaskDecisionBindingV2 = {
    schema_version: 2,
    request: {
      schema_version: 2,
      request_id: OPEN_REQUEST,
      task_id: taskUuidV6('c'),
      origin_run_id: taskUuidV6('a'),
      kind: 'execution_continuation',
      state: 'open',
      plan_revision: 2,
      expected_digest: 'd'.repeat(64),
      expires_at: '2026-12-01T00:00:00Z',
    },
    session_id: taskUuidV6('g'),
    epoch: 1,
    allowance_revision: 1,
  }
  function v6CardOpen(binding: TaskDecisionBindingV2 = OPEN_BINDING): TaskCardStateV2 {
    return {
      ...v6Card({ pending_decision_id: binding.request.request_id }),
      decisionBinding: binding,
    }
  }

  // 19D item 4: no truthful public cycle TOTAL exists (the six dimensions
  // carry no per-step attempt denominator), so the label says `attempt N`
  // and the repair cycle COUNT is its own record field, shown separately.
  it('labels the v6 card attempt 2 with no denominator and shows the cycle count separately', () => {
    const wrapper = mount(TaskDecision, { props: { v6: v6Card() } })
    expect(wrapper.get('[data-testid="task-decision-v6-heading"]').text()).toContain('Partial')
    expect(wrapper.get('[data-testid="task-decision-v6-attempt"]').text()).toBe('attempt 2')
    expect(wrapper.get('[data-testid="task-decision-v6-cycle"]').text()).toBe('cycle 1')
    wrapper.unmount()
  })

  // 19D fix 1 (finding 6a, controller ruling): NEUTRAL confirmation. The
  // applied result's grant_id is the only place a grant is NAMED, but the
  // public result field does not say WHICH kind of grant it was (the backend
  // mints grants for continuation AND for `authorize_repair_cycle`), so the
  // wording claims no kind — and allowance headroom still mints no claim at all.
  it('confirms the applied grant neutrally and never infers one from allowance headroom', () => {
    const applied: TaskDecisionResultV2 = {
      schema_version: 2,
      request_id: taskUuidV6('f'),
      task_id: taskUuidV6('c'),
      originating_run_id: taskUuidV6('a'),
      resuming_run_id: taskUuidV6('b'),
      grant_id: taskUuidV6('h'),
      allowance_revision: 1,
      task: v6Summary(),
    }
    const wrapper = mount(TaskDecision, { props: { v6: v6Card(), lastResult: applied } })
    expect(wrapper.get('[data-testid="task-decision-grant"]').text()).toBe('Grant confirmed by this result')
    // Headroom exists in the fixture (limit 2 > spent 1) — and STILL no
    // repair-grant claim: the result names its grant, nothing else mints one.
    expect(wrapper.find('[data-testid="task-decision-grant-repair"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('disables the disabled hard-cap continuation controls with reason words', async () => {
    const capped = v6Card({ allowance_lines: [ALLOWANCE_ATTEMPTS, ALLOWANCE_CYCLES_CAPPED] })
    const wrapper = mount(TaskDecision, { props: { v6: capped } })
    // All five v6 actions stay on the card as their labels.
    const buttons = wrapper.findAll('button')
    expect(buttons).toHaveLength(5)
    for (const [action, label] of [
      ['continue_execution', 'Continue execution'],
      ['authorize_repair_cycle', 'Authorize repair cycle'],
      ['continue_and_repair', 'Continue and repair'],
      ['provide_guidance', 'Provide guidance'],
      ['stop_task', 'Stop task'],
    ]) {
      expect(wrapper.get(`[data-testid="task-decision-v6-label-${action}"]`).text()).toBe(label)
    }
    // The capped dimension disables all three continuation actions with the
    // reason words the records carry (dimension words + spent of hard cap).
    for (const action of ['continue_execution', 'authorize_repair_cycle', 'continue_and_repair']) {
      const button = wrapper.get(`[data-testid="task-decision-v6-choice-${action}"]`)
      expect(button.attributes('aria-disabled')).toBe('true')
      expect(button.attributes('disabled')).toBeDefined()
      await button.trigger('click')
      expect(wrapper.emitted('respond')).toBe(undefined)
      expect(wrapper.get(`[data-testid="task-decision-v6-reason-${action}"]`).text()).toContain('at hard cap')
      expect(wrapper.get(`[data-testid="task-decision-v6-reason-${action}"]`).text()).toContain('model_turns')
      expect(wrapper.get(`[data-testid="task-decision-v6-reason-${action}"]`).text()).toContain('2 of 2')
    }

    // An uncapped sibling keeps exactly those controls live — on a card the
    // authenticated read hydrated a binding for (19D fix 1: a card without a
    // usable binding has nothing to answer with, see the pin further below).
    const uncapped = mount(TaskDecision, { props: { v6: v6CardOpen() } })
    for (const action of ['continue_execution', 'authorize_repair_cycle', 'continue_and_repair']) {
      expect(uncapped.find(`[data-testid="task-decision-v6-reason-${action}"]`).exists()).toBe(false)
      await uncapped.get(`[data-testid="task-decision-v6-choice-${action}"]`).trigger('click')
    }
    expect(uncapped.emitted('respond')).toEqual([
      ['continue_execution', null],
      ['authorize_repair_cycle', null],
      ['continue_and_repair', null],
    ])
    wrapper.unmount()
    uncapped.unmount()
  })

  it('keeps the retained partial status after run delivery success', () => {
    // A SUCCESSFUL successor delivery was folded (the 17B2 fold above keeps
    // the durable WORD): the display shows "Partial", never a flipped verdict.
    const partial = v6Card({ disposition: 'partial', cycle_count: 1, current_run_id: taskUuidV6('d') })
    const wrapper = mount(TaskDecision, { props: { v6: partial } })
    expect(wrapper.get('[data-testid="task-decision-v6-heading"]').text()).toContain('Partial')
    expect(wrapper.text().includes('Verified')).toBe(false)
    wrapper.unmount()
  })

  // 19D fix 1 (finding 4): missing or stale hydrated bindings DISABLE the
  // mounted controls — no enabled control that silently does nothing. The
  // store's refusal (`v6CommandFor -> null`) and the visible disabled UI are
  // asserted together on the ACTUAL mounted buttons.
  it('disables every mounted control when the card has no usable binding', async () => {
    const store = useTaskProgressStore()
    // A durable read names an open request, but no authenticated snapshot read
    // has hydrated a binding for it yet (the event-only leg).
    store.handleSnapshotTaskV2(v6Summary({ pending_decision_id: OPEN_REQUEST }), 5)
    expect(store.v6CommandFor(taskUuidV6('c'), 'continue_execution', null)).toBeNull()

    const mounted = mount(TaskDecision, { props: { v6: store.cardsV2.get(taskUuidV6('c'))! } })
    for (const action of V6_ALL_ACTIONS) {
      const button = mounted.get(`[data-testid="task-decision-v6-choice-${action}"]`)
      expect(button.attributes('aria-disabled')).toBe('true')
      expect(button.attributes('disabled')).toBeDefined()
      await button.trigger('click')
      // The reason is visible: the reader knows nothing can be sent.
      expect(mounted.get(`[data-testid="task-decision-v6-reason-${action}"]`).text()).toContain('no hydrated binding')
    }
    expect(mounted.emitted('respond')).toBe(undefined)
    mounted.unmount()
  })

  it('disables the mounted controls when the binding is stale for the read', async () => {
    const store = useTaskProgressStore()
    store.handleSnapshotTaskV2(v6Summary({ pending_decision_id: OPEN_REQUEST }), 5)
    store.handleSnapshotTaskDecisionV2(OPEN_BINDING, 5)
    // A NEWER authenticated read says a DIFFERENT request is open; the older
    // binding claims nothing.
    store.handleSnapshotTaskV2(
      v6Summary({ pending_decision_id: taskUuidV6('k') }),
      9,
    )
    store.handleSnapshotTaskDecisionV2(OPEN_BINDING, 9)
    expect(store.v6CommandFor(taskUuidV6('c'), 'continue_execution', null)).toBeNull()

    const mounted = mount(TaskDecision, { props: { v6: store.cardsV2.get(taskUuidV6('c'))! } })
    for (const action of V6_ALL_ACTIONS) {
      const button = mounted.get(`[data-testid="task-decision-v6-choice-${action}"]`)
      expect(button.attributes('aria-disabled')).toBe('true')
      await button.trigger('click')
      expect(mounted.get(`[data-testid="task-decision-v6-reason-${action}"]`).text()).toContain('differs from this binding')
    }
    expect(mounted.emitted('respond')).toBe(undefined)
    mounted.unmount()
  })

  it('disables the mounted controls while a submission is in flight', async () => {
    const store = useTaskProgressStore()
    store.handleSnapshotTaskV2(v6Summary({ pending_decision_id: OPEN_REQUEST }), 5)
    store.handleSnapshotTaskDecisionV2(OPEN_BINDING, 5)
    const applied: TaskDecisionResultV2 = {
      schema_version: 2,
      request_id: OPEN_REQUEST,
      task_id: taskUuidV6('c'),
      originating_run_id: taskUuidV6('a'),
      resuming_run_id: taskUuidV6('b'),
      grant_id: taskUuidV6('h'),
      allowance_revision: 2,
      task: v6Summary({ pending_decision_id: OPEN_REQUEST }),
    }
    vi.mocked(submitTaskDecisionV2).mockReset().mockResolvedValue(applied as never)
    const command = store.v6CommandFor(taskUuidV6('c'), 'continue_execution', null)
    expect(command).toEqual(expect.objectContaining({ action: 'continue_execution' }))
    // Not awaited: the synchronous claim lands first, and the card says so.
    void store.submitTaskDecisionV2(taskUuidV6('c'), command!)
    const busy = store.cardsV2.get(taskUuidV6('c'))!
    expect(busy.submitting).toBe(true)
    expect(store.v6CommandFor(taskUuidV6('c'), 'continue_execution', null)).toBeNull()
    const mounted = mount(TaskDecision, { props: { v6: busy } })
    for (const action of V6_ALL_ACTIONS) {
      const button = mounted.get(`[data-testid="task-decision-v6-choice-${action}"]`)
      expect(button.attributes('aria-disabled')).toBe('true')
      await button.trigger('click')
      expect(mounted.get(`[data-testid="task-decision-v6-reason-${action}"]`).text()).toContain('already being sent')
    }
    expect(mounted.emitted('respond')).toBe(undefined)
    mounted.unmount()
  })

  // 19D fix 1 (finding 6b): the result-bearing surface must stay mounted once
  // the submission resolves — mount on pending decision OR resolved result.
  it('keeps the result surface mounted after the decision resolves', () => {
    const applied: TaskDecisionResultV2 = {
      schema_version: 2,
      request_id: OPEN_REQUEST,
      task_id: taskUuidV6('c'),
      originating_run_id: taskUuidV6('a'),
      resuming_run_id: taskUuidV6('b'),
      grant_id: taskUuidV6('h'),
      allowance_revision: 2,
      task: v6Summary({ pending_decision_id: null, disposition: 'verified' }),
    }
    const resolved: TaskCardStateV2 = {
      ...v6Card({ pending_decision_id: null, disposition: 'verified' }),
      decisionBinding: null,
      lastResult: applied,
    }
    const wrapper = mount(TaskDecision, { props: { v6: resolved, lastResult: applied } })
    // Nothing is pending any more — and the applied result still shows.
    expect(wrapper.find('[data-testid="task-decision-v6-waiting"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="task-decision-v6-heading"]').text()).toContain('Verified')
    expect(wrapper.get('[data-testid="task-decision-grant"]').text()).toBe('Grant confirmed by this result')
    wrapper.unmount()
  })

  it('re-enables the mounted controls once a submission resolves successfully', async () => {
    // 19D fix 2 (Important 2): the in-flight flag must not survive a
    // RESOLVED submission — after the door read-back lands, the NEXT bound
    // decision on the SAME task re-enables the actual mounted buttons.
    const store = useTaskProgressStore()
    store.handleSnapshotTaskV2(v6Summary({ pending_decision_id: OPEN_REQUEST }), 5)
    store.handleSnapshotTaskDecisionV2(OPEN_BINDING, 5)
    const applied: TaskDecisionResultV2 = {
      schema_version: 2,
      request_id: OPEN_REQUEST,
      task_id: taskUuidV6('c'),
      originating_run_id: taskUuidV6('a'),
      resuming_run_id: taskUuidV6('b'),
      grant_id: taskUuidV6('h'),
      allowance_revision: 2,
      task: v6Summary({ pending_decision_id: taskUuidV6('j') }),
    }
    vi.mocked(submitTaskDecisionV2).mockReset().mockResolvedValue(applied as never)
    const command = store.v6CommandFor(taskUuidV6('c'), 'continue_execution', null)
    expect(command).toEqual(expect.objectContaining({ action: 'continue_execution' }))
    await store.submitTaskDecisionV2(taskUuidV6('c'), command!)
    // The resolved submission cleared the flag: the store builds for the NEW
    // open request once its binding is hydrated…
    const settled = store.cardsV2.get(taskUuidV6('c'))!
    expect(settled.submitting).toBe(false)
    store.handleSnapshotTaskDecisionV2({
      ...OPEN_BINDING,
      request: { ...OPEN_BINDING.request, request_id: taskUuidV6('j') },
    })
    expect(store.v6CommandFor(taskUuidV6('c'), 'stop_task', null)).toEqual(
      expect.objectContaining({ action: 'stop_task' }),
    )
    // …and the MOUNTED controls are live again: no disabled attribute, no
    // refusal reason, and a click reaches the maintained door.
    const mounted = mount(TaskDecision, { props: { v6: store.cardsV2.get(taskUuidV6('c'))! } })
    for (const action of V6_ALL_ACTIONS) {
      const button = mounted.get(`[data-testid="task-decision-v6-choice-${action}"]`)
      expect(button.attributes('aria-disabled')).toBeUndefined()
      expect(mounted.find(`[data-testid="task-decision-v6-reason-${action}"]`).exists()).toBe(false)
    }
    await mounted.get('[data-testid="task-decision-v6-choice-stop_task"]').trigger('click')
    expect(mounted.emitted('respond')).toEqual([['stop_task', null]])
    mounted.unmount()
  })

  // ONE extending run_id: an OPEN v6 plan confirmation is answered by Approve /
  // Reject through the SAME task-scoped decision door the continuation choices
  // use — the store already admits 'confirm' (taskProgress.ts V6_DECISION_ACTIONS),
  // so the card names the request's own kind and adds no second door.
  it('renders Approve and Reject for an open v6 plan confirmation and sends the chosen action', async () => {
    const store = useTaskProgressStore()
    const planBinding: TaskDecisionBindingV2 = {
      ...OPEN_BINDING,
      request: { ...OPEN_BINDING.request, kind: 'plan_confirmation' },
    }
    store.handleSnapshotTaskV2(v6Summary({ pending_decision_id: OPEN_REQUEST }), 5)
    store.handleSnapshotTaskDecisionV2(planBinding, 5)
    const wrapper = mount(TaskDecision, { props: { v6: store.cardsV2.get(taskUuidV6('c'))! } })
    expect(wrapper.find('[data-testid="task-decision-v6-plan-actions"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="task-decision-v6-choices"]').exists()).toBe(false)
    const confirmBtn = wrapper.get('[data-testid="task-decision-v6-choice-confirm"]')
    const rejectBtn = wrapper.get('[data-testid="task-decision-v6-choice-reject"]')
    expect(confirmBtn.classes()).toContain('bg-emerald-500/10')
    expect(rejectBtn.classes()).toContain('bg-destructive/10')
    expect(wrapper.get('[data-testid="task-decision-v6-label-confirm"]').text()).toBe('Approve plan')
    expect(wrapper.get('[data-testid="task-decision-v6-label-reject"]').text()).toBe('Reject plan')
    await confirmBtn.trigger('click')
    expect(wrapper.emitted('respond')).toEqual([['confirm', null]])
    expect(store.v6CommandFor(taskUuidV6('c'), 'confirm', null)).toEqual(
      expect.objectContaining({ action: 'confirm' }),
    )
    wrapper.unmount()
  })

  it('surfaces v6 submitting state and decision errors visibly', () => {
    const busyWrapper = mount(TaskDecision, {
      props: { v6: { ...v6CardOpen(), submitting: true } },
    })
    expect(busyWrapper.get('[data-testid="task-decision-v6-submitting"]').text()).toBe('Sending choice…')
    busyWrapper.unmount()

    const errWrapper = mount(TaskDecision, {
      props: { v6: { ...v6CardOpen(), decisionError: 'Allowance revision mismatch' } },
    })
    expect(errWrapper.get('[data-testid="task-decision-v6-error"]').text()).toBe('Allowance revision mismatch')
    errWrapper.unmount()
  })

  it('scopes configuration and recovery v6 waits and allows inline guidance', async () => {
    const configBinding: TaskDecisionBindingV2 = {
      ...OPEN_BINDING,
      request: { ...OPEN_BINDING.request, kind: 'configuration' },
    }
    const configWrapper = mount(TaskDecision, { props: { v6: v6CardOpen(configBinding) } })
    expect(configWrapper.find('[data-testid="task-decision-v6-config-actions"]').exists()).toBe(true)
    expect(configWrapper.find('[data-testid="task-decision-v6-choices"]').exists()).toBe(false)
    expect(configWrapper.get('[data-testid="task-decision-v6-choice-resume_configuration"]').classes()).toContain('bg-emerald-500/10')
    expect(configWrapper.get('[data-testid="task-decision-v6-choice-stop_task"]').classes()).toContain('bg-destructive/10')
    configWrapper.unmount()

    const recoveryBinding: TaskDecisionBindingV2 = {
      ...OPEN_BINDING,
      request: { ...OPEN_BINDING.request, kind: 'recovery' },
    }
    const recoveryWrapper = mount(TaskDecision, { props: { v6: v6CardOpen(recoveryBinding) } })
    expect(recoveryWrapper.find('[data-testid="task-decision-v6-recovery-actions"]').exists()).toBe(true)
    expect(recoveryWrapper.find('[data-testid="task-decision-v6-choices"]').exists()).toBe(false)
    expect(recoveryWrapper.get('[data-testid="task-decision-v6-choice-continue_next"]').classes()).toContain('bg-emerald-500/10')
    expect(recoveryWrapper.get('[data-testid="task-decision-v6-choice-stop_task"]').classes()).toContain('bg-destructive/10')
    recoveryWrapper.unmount()

    const contWrapper = mount(TaskDecision, { props: { v6: v6CardOpen() } })
    await contWrapper.get('[data-testid="task-decision-v6-choice-provide_guidance"]').trigger('click')
    await contWrapper.get('[data-testid="task-decision-v6-guidance-input"]').setValue('  Use city pairs  ')
    await contWrapper.get('[data-testid="task-decision-v6-guidance-form"]').trigger('submit')
    expect(contWrapper.emitted('respond')).toEqual([['provide_guidance', 'Use city pairs']])
    contWrapper.unmount()
  })

  it('displays the clarification question and diagnosis context without exposing request UUIDs', () => {
    const clarificationBinding: TaskDecisionBindingV2 = {
      ...OPEN_BINDING,
      request: {
        ...OPEN_BINDING.request,
        kind: 'clarification',
        prompt: 'Which column represents trip cost: fare_amount or total_amount?',
        diagnosis: 'Both columns contain non-null currency values in taxis.csv.',
      },
    }
    const wrapper = mount(TaskDecision, { props: { v6: v6CardOpen(clarificationBinding) } })
    expect(wrapper.get('[data-testid="task-decision-v6-heading"]').text()).toContain('Clarification needed')
    expect(wrapper.get('[data-testid="task-decision-v6-prompt"]').text()).toBe(
      'Which column represents trip cost: fare_amount or total_amount?',
    )
    expect(wrapper.get('[data-testid="task-decision-v6-diagnosis"]').text()).toBe(
      'Both columns contain non-null currency values in taxis.csv.',
    )
    expect(wrapper.get('[data-testid="task-decision-v6-answer-in-composer"]').text()).toBe(
      'Answer in the composer below.',
    )
    expect(wrapper.find('[data-testid="task-decision-v6-choices"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain(OPEN_REQUEST)
    wrapper.unmount()
  })
})
