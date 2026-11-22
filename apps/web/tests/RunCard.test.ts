import { describe, it, expect } from 'vitest'
import { mount } from '@vue/test-utils'
import RunCard from '@/components/chat/RunCard.vue'
import type {
  ProviderAttemptSummary as Attempt,
  RunCard as RunCardType,
  RunModelSummary as Model,
  UsageSummary as Usage,
  TaskCardState,
  TaskCardStateV2,
  TaskSummaryV2,
  TaskDecisionResultV2,
} from '@/types'

// A card is only ever what a run read said. Nothing here is filled in for a
// missing field: an older run, or one that reported nothing, says so.
function card(props: Partial<RunCardType>): RunCardType {
  return {
    run_id: '',
    status: 'queued',
    started_at: null,
    ended_at: null,
    usage: null,
    error_code: null,
    error_message: null,
    model: null,
    attempts: [],
    ...props,
  } as RunCardType
}

function render(props: Partial<RunCardType>) {
  return mount(RunCard, { props: { card: card(props) } })
}

describe('RunCard', () => {
  it('makes task progress the primary status and puts the decision and full plan in details', async () => {
    const task: TaskCardState = {
      runId: 'run-1', sequence: 4, currentRevision: 1,
      planRevisions: [{ revision: 1, review_digest: 'a'.repeat(64), steps: [{ id: 'fetch', intent: 'Fetch data' }, { id: 'chart', intent: 'Chart it' }] }],
      progress: { schema_version: 1, run_id: 'run-1', status: 'waiting', mode: 'copilot', steps: [{ id: 'fetch', status: 'verified' }, { id: 'chart', status: 'pending' }] },
      dispositions: [], pendingDecision: { request_id: 'decision-1', plan_revision: 1, kind: 'plan_confirmation', prompt: 'Approve the plan?', expected_digest: 'a'.repeat(64) },
      resolvedDecisions: [], decisionError: null, readOnly: false,
    }
    const wrapper = mount(RunCard, { props: { card: card({ run_id: 'run-1', status: 'paused' }), task } })

    const summary = wrapper.get('[data-testid="run-summary"]')
    expect(summary.text()).toContain('1 of 2 verified')
    expect(summary.text()).toContain('Action needed')
    expect(wrapper.get('[data-testid="run-attention-dot"]').attributes('aria-hidden')).toBe('true')
    expect(wrapper.find('[data-testid="task-plan"]').exists()).toBe(false)
    await summary.trigger('click')
    expect(wrapper.get('[data-testid="run-details"] [data-testid="task-plan"]').text()).toContain('chart')
    expect(wrapper.get('[data-testid="run-details"] [data-testid="task-plan"]').text()).toContain('Chart it')
    await wrapper.get('[data-testid="run-details"] [data-testid="task-decision-reject"]').trigger('click')
    expect(wrapper.emitted('respond')).toEqual([['reject', null]])
  })

  it('labels a parked plan run as waiting for the user instead of exposing a raw status', () => {
    const task: TaskCardState = {
      runId: 'run-waiting', sequence: 2, currentRevision: 1,
      planRevisions: [{ revision: 1, review_digest: 'a'.repeat(64), steps: [{ id: 'chart', intent: 'Chart data' }] }],
      progress: { schema_version: 1, run_id: 'run-waiting', status: 'waiting' },
      dispositions: [], pendingDecision: { request_id: 'request-1', kind: 'plan_confirmation', plan_revision: 1, expected_digest: 'a'.repeat(64), prompt: 'Approve the plan?' },
      resolvedDecisions: [], decisionError: null, readOnly: false,
    }
    const wrapper = mount(RunCard, { props: { card: card({ run_id: 'run-waiting', status: 'waiting_plan' }), task } })
    expect(wrapper.get('[data-testid="run-summary"]').text()).toContain('Waiting for you')
    expect(wrapper.get('[data-testid="run-summary"]').text()).not.toContain('waiting_plan')
  })

  it('shows planned steps before execution has reported per-step statuses', () => {
    const task: TaskCardState = {
      runId: 'run-queued', sequence: 1, currentRevision: 1,
      planRevisions: [{ revision: 1, review_digest: 'a'.repeat(64), steps: [{ id: 'fetch', intent: 'Fetch data' }, { id: 'chart', intent: 'Chart data' }] }],
      progress: { schema_version: 1, run_id: 'run-queued', status: 'planned' },
      dispositions: [], pendingDecision: null, resolvedDecisions: [], decisionError: null, readOnly: false,
    }
    const wrapper = mount(RunCard, { props: { card: card({ run_id: 'run-queued', status: 'queued' }), task } })
    expect(wrapper.get('[data-testid="run-task-progress"]').text()).toBe('0 of 2 verified')
  })

  it('shows the active step beside verified progress without marking unfinished work done', () => {
    const task: TaskCardState = {
      runId: 'run-working', sequence: 2, currentRevision: 1,
      planRevisions: [{ revision: 1, review_digest: 'a'.repeat(64), steps: [{ id: 'fetch', intent: 'Fetch data' }, { id: 'chart', intent: 'Chart data' }] }],
      progress: { schema_version: 1, run_id: 'run-working', status: 'running', steps: [{ id: 'fetch', status: 'verified' }, { id: 'chart', status: 'running' }] },
      dispositions: [], pendingDecision: null, resolvedDecisions: [], decisionError: null, readOnly: false,
    }
    const wrapper = mount(RunCard, { props: { card: card({ run_id: 'run-working', status: 'running' }), task } })
    expect(wrapper.get('[data-testid="run-summary"]').text()).toContain('1 of 2 verified')
    expect(wrapper.get('[data-testid="run-current-step"]').text()).toContain('Chart data')
  })

  it('retains available context and token figures on a narrow action-ready summary', () => {
    const wrapper = mount(RunCard, { props: {
      card: card({ run_id: 'run-stats', status: 'running', usage: {
        input_tokens: 1000, output_tokens: 100, total_tokens: 1100, cached_input_tokens: null, reasoning_tokens: null, source: 'provider',
      }, model: { profile_id: 'p', label: 'P', adapter: 'openai', requested_model: 'm', actual_model: 'm', destination_label: null, fallback_profile_ids: [], recorded: true, serving_context_tokens: 10000 } }),
      hasActions: true,
    } })
    expect(wrapper.get('[data-testid="run-metrics"]').text()).toContain('Context 10.0%')
    expect(wrapper.get('[data-testid="run-metrics"]').text()).toContain('1,100 tokens')
    expect(wrapper.get('[data-testid="run-summary"]').text()).toContain('Running')
  })
  it('renders run status badge', () => {
    const wrapper = render({
      run_id: 'run-1',
      status: 'running',
      started_at: '2026-10-04T00:00:00Z',
    })
    expect(wrapper.text()).toContain('Running')
  })

  it('explains a pre-dispatch connector wait and exposes resume, setup, resubmit, and cancel actions', async () => {
    const wrapper = mount(RunCard, {
      props: {
        card: card({
          run_id: 'run-waiting',
          status: 'waiting_connector',
          connector_blocker: {
            id: 'blocker-1', request_id: 'request-1', reason: 'credential_unavailable',
            configuration_digest: 'a'.repeat(64), expires_at: '2026-10-23T00:00:00Z',
            connector_kind: 'aws', connector_visibility: 'project', connector_revision: 2,
            connector_id: 'connector-1',
          },
        }),
        canResumeConnector: true,
      },
    })

    expect(wrapper.get('[data-testid="run-summary"]').text()).toContain('Waiting for connector')
    expect(wrapper.get('[data-testid="connector-blocker"]').text()).toContain('No provider or cloud request was sent')
    await wrapper.get('[data-testid="resume-connector"]').trigger('click')
    await wrapper.get('[data-testid="setup-connector"]').trigger('click')
    await wrapper.get('[data-testid="resubmit-connector"]').trigger('click')
    await wrapper.get('[data-testid="dismiss-connector"]').trigger('click')

    expect(wrapper.emitted('resume-connector')).toHaveLength(1)
    expect(wrapper.emitted('setup-connector')).toHaveLength(1)
    expect(wrapper.emitted('resubmit-connector')).toHaveLength(1)
    expect(wrapper.emitted('dismiss-connector')).toHaveLength(1)
  })

  it('does not offer exact resume when current connector settings do not match the blocker', () => {
    const wrapper = mount(RunCard, {
      props: {
        card: card({
          run_id: 'run-changed',
          status: 'waiting_connector',
          connector_blocker: {
            id: 'blocker-1', request_id: 'request-1', reason: 'credential_unavailable',
            configuration_digest: 'a'.repeat(64), expires_at: '2026-10-23T00:00:00Z',
            connector_kind: 'aws', connector_visibility: 'project', connector_revision: 1,
            connector_id: 'connector-1',
          },
        }),
        canResumeConnector: false,
      },
    })

    expect(wrapper.find('[data-testid="resume-connector"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="connector-blocker"]').text()).toContain('Resubmit it as a new turn')
    expect(wrapper.find('[data-testid="resubmit-connector"]').exists()).toBe(true)
  })

  it('shows only duration, context use, and provider-reported total tokens when collapsed', async () => {
    const usage: Usage = {
      input_tokens: 613,
      output_tokens: 105,
      total_tokens: 718,
      cached_input_tokens: null,
      reasoning_tokens: null,
      source: 'fixture provider',
    }
    const wrapper = render({
      run_id: 'run-2',
      status: 'succeeded',
      started_at: '2026-10-04T00:00:00Z',
      ended_at: '2026-10-04T00:00:05Z',
      usage,
      model: {
        profile_id: 'primary-fixture',
        label: 'Fixture primary',
        adapter: 'openai',
        requested_model: 'primary-model',
        actual_model: 'primary-model',
        destination_label: 'fixture.provider.test',
        serving_profile_id: 'primary-fixture',
        serving_context_tokens: 128000,
        serving_label: 'Fixture primary',
        serving_adapter: 'openai',
        serving_destination_label: 'fixture.provider.test',
        fallback_profile_ids: [],
        recorded: true,
      },
    })

    const summary = wrapper.get('[data-testid="run-summary"]')
    expect(summary.attributes('aria-expanded')).toBe('false')
    expect(summary.text()).toContain('Duration 5s')
    expect(summary.text()).toContain('Context 0.5%')
    expect(summary.text()).toContain('718 tokens')
    expect(wrapper.find('[data-testid="run-details"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('Requested:')
    await summary.trigger('click')
    expect(wrapper.get('[data-testid="run-details"]').text()).toContain('Context window 128,000 tokens')
    expect(wrapper.get('[data-testid="run-details"]').text()).toContain('Input 613')
    expect(wrapper.get('[data-testid="run-details"]').text()).toContain('Output 105')
  })

  it('omits unavailable statistics', () => {
    const wrapper = render({
      run_id: 'run-3',
      status: 'succeeded',
      usage: null,
    })
    expect(wrapper.get('[data-testid="run-summary"]').text()).toContain('Completed')
    expect(wrapper.text()).not.toContain('Duration')
    expect(wrapper.text()).not.toContain('Context')
    expect(wrapper.text()).not.toContain('tokens')
  })

  it('keeps actionable controls visible while details stay collapsed', () => {
    const wrapper = mount(RunCard, {
      props: {
        card: card({ run_id: 'run-actions', status: 'running' }),
        hasActions: true,
      },
      slots: {
        default: '<button aria-label="Cancel run">Cancel</button>',
      },
    })

    const action = wrapper.get('[aria-label="Cancel run"]')
    expect(wrapper.get('[data-testid="run-card"]').attributes('data-has-actions')).toBe('true')
    expect(wrapper.find('[data-testid="run-details"]').exists()).toBe(false)
    expect(action.element.closest('[data-testid="run-details"]')).toBeNull()
    expect(action.isVisible()).toBe(true)
  })

  it('does not reserve row space for actions when none are actionable', () => {
    const wrapper = mount(RunCard, {
      props: {
        card: card({ run_id: 'run-settled', status: 'succeeded' }),
        hasActions: false,
      },
      slots: {
        default: '<button aria-label="Cancel run">Cancel</button>',
      },
    })

    expect(wrapper.get('[data-testid="run-card"]').attributes('data-has-actions')).toBe('false')
    expect(wrapper.find('[data-testid="run-actions"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="run-summary"]').text()).toContain('Completed')
  })

  it('omits token and context statistics when their provider counts are absent', () => {
    const usage: Usage = {
      input_tokens: null,
      output_tokens: 20,
      total_tokens: null,
      cached_input_tokens: null,
      reasoning_tokens: null,
      source: null,
    }
    const wrapper = render({
      run_id: 'run-4',
      status: 'succeeded',
      usage,
    })
    expect(wrapper.text()).not.toContain('Context')
    expect(wrapper.text()).not.toContain('tokens')
  })

  it('reveals provider details when the compact status is expanded', async () => {
    const model: Model = {
      profile_id: 'primary-fixture',
      label: 'Fixture primary',
      adapter: 'openai',
      requested_model: 'primary-model',
      actual_model: 'primary-model-2026',
      destination_label: 'fixture.provider.test',
      fallback_profile_ids: [],
      recorded: true,
    }
    const wrapper = render({
      run_id: 'run-5',
      status: 'succeeded',
      model,
    })
    expect(wrapper.text()).not.toContain('Fixture primary')
    await wrapper.get('[data-testid="run-summary"]').trigger('click')
    expect(wrapper.text()).toContain('Fixture primary')
    // The model that actually served is stated, not the one merely asked for.
    expect(wrapper.text()).toContain('primary-model-2026')
    expect(wrapper.text()).toContain('fixture.provider.test')
  })

  it('separates requested primary details from the successful fallback destination', async () => {
    const model: Model = {
      profile_id: 'primary-fixture',
      label: 'Primary profile',
      adapter: 'openai',
      requested_model: 'primary-model',
      actual_model: 'backup-served-model',
      destination_label: 'primary.provider.test',
      serving_profile_id: 'secondary-fixture',
      serving_label: 'Backup profile',
      serving_adapter: 'anthropic',
      serving_destination_label: 'backup.provider.test',
      fallback_profile_ids: ['secondary-fixture'],
      recorded: true,
    }
    const wrapper = render({
      run_id: 'run-fallback',
      status: 'succeeded',
      model,
    })
    await wrapper.get('[data-testid="run-summary"]').trigger('click')
    const text = wrapper.text()

    expect(text).toContain('Requested: Primary profile · primary-model at primary.provider.test')
    expect(text).toContain('Served by: Backup profile · anthropic · backup-served-model at backup.provider.test')
    expect(text).not.toContain('backup-served-model at primary.provider.test')
  })

  it('says so for a run from before profiles existed after expanding details', async () => {
    const wrapper = render({
      run_id: 'run-6',
      status: 'succeeded',
      model: null,
    })
    await wrapper.get('[data-testid="run-summary"]').trigger('click')
    expect(wrapper.text()).toContain('Provider not recorded')
  })

  it('shows the requests actually made, including a fallback, when expanded', async () => {
    const attempts: Attempt[] = [
      {
        ordinal: 1,
        profile_id: 'primary-fixture',
        adapter: 'openai',
        requested_model: 'primary-model',
        actual_model: null,
        destination_label: 'fixture.provider.test',
        outcome: 'rate_limited',
        error_code: 'rate_limited',
        usage: null,
        started_at: null,
        ended_at: null,
      },
      {
        ordinal: 2,
        profile_id: 'secondary-fixture',
        adapter: 'openai',
        requested_model: 'backup-model',
        actual_model: 'backup-model',
        destination_label: 'backup.provider.test',
        outcome: 'success',
        error_code: null,
        usage: null,
        started_at: null,
        ended_at: null,
      },
    ]
    const wrapper = render({
      run_id: 'run-7',
      status: 'succeeded',
      attempts,
    })
    await wrapper.get('[data-testid="run-summary"]').trigger('click')
    // A fallback is part of the chain rather than hidden, because it is what
    // a reader would want to know.
    expect(wrapper.text()).toContain('primary-fixture')
    expect(wrapper.text()).toContain('secondary-fixture')
    expect(wrapper.text()).toContain('→')
  })

  it('states a provider failure in settled copy, never a raw body', async () => {
    const wrapper = render({
      run_id: 'run-8',
      status: 'failed',
      error_code: 'output_limit_exceeded',
      error_message: 'The answer hit the limit set for this profile.',
    })
    await wrapper.get('[data-testid="run-summary"]').trigger('click')
    expect(wrapper.text()).toContain(
      'The answer hit the limit set for this profile.',
    )
  })

  it('mounts the v6 applied-result surface for the task group its audit entry is filed under', () => {
    // 19D fix 1 (finding 5, controller ruling): RunCard ACCEPTS the durable v6
    // card (cardV2) and mounts the RESULT surface from it — an applied result
    // for the task's durable id renders in the RunCard subtree, filed under
    // the SAME task group the timeline entry names. The audit card's own
    // identity and status pipeline stay untouched, and NO interactive v6
    // control mounts here — the single decision control stays at the ChatStream
    // call site (the approved one-control-per-task shape).
    const taskId = '11111111-1111-1111-1111-111111111111'
    const originRun = '22222222-2222-2222-2222-222222222222'
    const successorRun = '33333333-3333-3333-3333-333333333333'
    const summary: TaskSummaryV2 = {
      schema_version: 2,
      task_id: taskId,
      origin_run_id: originRun,
      current_run_id: successorRun,
      plan_revision: 2,
      disposition: 'partial',
      step_count: 3,
      attempt_count: 2,
      cycle_count: 1,
      source_links: ['source-artifact-1'],
      report_links: ['report-artifact-1'],
      verified_outputs: [],
      allowance_lines: [],
      pending_decision_id: null,
    }
    const applied: TaskDecisionResultV2 = {
      schema_version: 2,
      request_id: '44444444-4444-4444-4444-444444444444',
      task_id: taskId,
      originating_run_id: originRun,
      resuming_run_id: successorRun,
      grant_id: '55555555-5555-5555-5555-555555555555',
      allowance_revision: 2,
      task: summary,
    }
    const v6: TaskCardStateV2 = {
      task_id: taskId,
      origin_run_id: originRun,
      current_run_id: successorRun,
      sequence: 9,
      currentRevision: 2,
      progress: summary,
      pendingDecision: null,
      decisionError: null,
      readOnly: false,
      submitting: false,
      decisionBinding: null,
      lastResult: applied,
    }
    const wrapper = mount(RunCard, {
      props: {
        card: card({ run_id: successorRun, status: 'succeeded' }),
        cardV2: v6,
        laneTaskId: taskId,
      },
    })
    // One task group: the audit entry stays its own run's entry but names the
    // SAME durable task the timeline entry filed it under…
    expect(wrapper.get('[data-testid="run-lane-task"]').text()).toBe(`Task group ${taskId}`)
    // …and the applied result renders from cardV2.lastResult (the RESULT
    // surface, `task-decision-result`) — the task's own durable disposition
    // word, quoted from the result's read-back.
    expect(wrapper.get('[data-testid="task-decision-result"]').text()).toBe('Applied result · Partial')
    // Grant wording stays NEUTRAL (finding 6a): the result's grant_id confirms
    // only that this result carried a grant — no KIND is claimed from the id.
    expect(wrapper.get('[data-testid="task-decision-result-grant"]').text()).toBe('Grant confirmed by this result')
    expect(wrapper.text().includes('continuation')).toBe(false)
    // Audit identity unchanged by the added surface.
    expect(wrapper.get('[data-testid="run-summary"]').text()).toContain('Completed')
    wrapper.unmount()
  })
})
