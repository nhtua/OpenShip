import { describe, expect, it } from 'vitest'
import type { ChatMessage, TaskCardState, TaskCardStateV2, ToolOperationSummary } from '@/types'
import { buildConversationTimeline, insertTaskV2Entries } from '@/lib/chatTimeline'

function message(id: string, created_at: string): ChatMessage {
  return { id, role: 'user', content: id, conversation_id: 'c1', created_at }
}

function runMessage(
  id: string,
  role: ChatMessage['role'],
  run_id: string,
  created_at: string,
): ChatMessage {
  return { id, role, content: id, conversation_id: 'c1', run_id, created_at }
}

function operation(id: string, created_at: string): ToolOperationSummary {
  return {
    id,
    run_id: `run-${id}`,
    conversation_id: 'c1',
    logical_call_id: id,
    capability_id: 'brave_web_search',
    capability_version: '1.0.0',
    manifest_digest: 'a'.repeat(64),
    status: 'succeeded',
    error_code: null,
    error: null,
    result: { query: id, items: [] },
    artifacts: [],
    attempts: [],
    created_at,
    updated_at: created_at,
    finished_at: created_at,
  }
}

describe('buildConversationTimeline', () => {
  it('keeps appended follow-ups after history even when the browser clock is behind', () => {
    const history = [
      runMessage('old-user', 'user', 'old-run', '2026-11-12T12:00:00Z'),
      runMessage('old-answer', 'assistant', 'old-run', '2026-11-12T12:01:00Z'),
    ]
    const pending = message('temp-followup', '2026-11-12T11:02:00Z')
    const expected = ['old-user', 'old-answer', 'temp-followup']
    expect(buildConversationTimeline([...history, pending], []).map((entry) => entry.id)).toEqual(expected)

    const admitted = { ...pending, id: 'followup', run_id: 'new-run' }
    expect(buildConversationTimeline([...history, admitted], [
      { ...operation('new-tool', '2026-11-12T10:00:00Z'), run_id: 'new-run' },
    ]).map((entry) => entry.id)).toEqual(['old-user', 'old-answer', 'followup', 'new-tool'])
  })

  it('preserves message order with equal, missing and invalid timestamps', () => {
    const timeline = buildConversationTimeline([
      message('z-first', ''),
      message('z-second', '2026-11-12T12:00:00Z'),
      message('a-third', '2026-11-12T12:00:00Z'),
      message('pending-one', 'not-a-date'),
      message('pending-two', '2026-11-12T11:00:00Z'),
    ], [])
    expect(timeline.map((entry) => entry.id)).toEqual([
      'z-first', 'z-second', 'a-third', 'pending-one', 'pending-two',
    ])
  })

  it('orders messages and tool operations together without manufacturing transcript messages', () => {
    const messages = [message('user-1', '2026-10-20T12:00:00Z'), message('user-2', '2026-10-20T12:00:02Z')]
    const operations = [operation('search-2', '2026-10-20T12:00:03Z'), operation('search-1', '2026-10-20T12:00:01Z')]

    const timeline = buildConversationTimeline(messages, operations)

    expect(timeline.map((entry) => `${entry.kind}:${entry.id}`)).toEqual([
      'message:user-1',
      'tool:search-1',
      'message:user-2',
      'tool:search-2',
    ])
    expect(messages).toHaveLength(2)
    expect(timeline.filter((entry) => entry.kind === 'message')).toHaveLength(2)
  })

  it('preserves message order for equal timestamps and keeps undated operations at the end', () => {
    const timeline = buildConversationTimeline(
      [message('message-b', '2026-10-20T12:00:00Z'), message('message-a', '2026-10-20T12:00:00Z')],
      [operation('search-a', '2026-10-20T12:00:00Z'), operation('search-undated', '')],
    )

    expect(timeline.map((entry) => entry.id)).toEqual([
      'message-b',
      'message-a',
      'search-a',
      'search-undated',
    ])
  })

  it('keeps each run’s tools between its user message and answer when operation times are unreliable', () => {
    const timeline = buildConversationTimeline(
      [
        runMessage('user-first', 'user', 'run-first', '2026-10-20T12:00:00Z'),
        runMessage('assistant-first', 'assistant', 'run-first', '2026-10-20T12:00:10Z'),
        runMessage('user-second', 'user', 'run-second', '2026-10-20T12:01:00Z'),
        runMessage('assistant-second', 'assistant', 'run-second', '2026-10-20T12:01:10Z'),
      ],
      [
        { ...operation('search-second', '2026-10-20T11:00:00Z'), run_id: 'run-second' },
        { ...operation('search-first', '2026-10-20T11:00:01Z'), run_id: 'run-first' },
      ],
    )

    expect(timeline.map((entry) => `${entry.kind}:${entry.id}`)).toEqual([
      'message:user-first',
      'tool:search-first',
      'message:assistant-first',
      'message:user-second',
      'tool:search-second',
      'message:assistant-second',
    ])
  })

  it('places tool operations after a run’s user message while its answer is still pending', () => {
    const timeline = buildConversationTimeline(
      [runMessage('user-live', 'user', 'run-live', '2026-10-20T12:00:00Z')],
      [{ ...operation('search-live', ''), run_id: 'run-live' }],
    )

    expect(timeline.map((entry) => `${entry.kind}:${entry.id}`)).toEqual([
      'message:user-live',
      'tool:search-live',
    ])
  })

  it('keeps earlier tools before later clarification replies in the same run', () => {
    const timeline = buildConversationTimeline([
      runMessage('request', 'user', 'run-1', '2026-11-12T12:00:00Z'),
      runMessage('clarification', 'user', 'run-1', '2026-11-12T12:00:10Z'),
      runMessage('answer', 'assistant', 'run-1', '2026-11-12T12:00:20Z'),
    ], [
      { ...operation('after-reply', '2026-11-12T12:00:15Z'), run_id: 'run-1' },
      { ...operation('before-reply', '2026-11-12T12:00:05Z'), run_id: 'run-1' },
    ])
    expect(timeline.map((entry) => entry.id)).toEqual([
      'request', 'before-reply', 'clarification', 'after-reply', 'answer',
    ])
  })

  it('places later-turn tools after the later user message on an extending run_id', () => {
    const timeline = buildConversationTimeline(
      [
        runMessage('user-1', 'user', 'run-extending', '2026-10-20T12:00:00Z'),
        runMessage('assistant-1', 'assistant', 'run-extending', '2026-10-20T12:00:20Z'),
        runMessage('user-2', 'user', 'run-extending', '2026-10-20T12:01:00Z'),
      ],
      [
        { ...operation('search-1', '2026-10-20T12:00:05Z'), run_id: 'run-extending' },
        { ...operation('search-2', '2026-10-20T12:01:05Z'), run_id: 'run-extending' },
      ],
    )

    expect(timeline.map((entry) => `${entry.kind}:${entry.id}`)).toEqual([
      'message:user-1',
      'tool:search-1',
      'message:assistant-1',
      'message:user-2',
      'tool:search-2',
    ])
  })

  it('keeps extending-run tools after an unlinked follow-up message when created after the prior answer', () => {
    const timeline = buildConversationTimeline(
      [
        runMessage('user-1', 'user', 'run-extending', '2026-10-20T12:00:00Z'),
        runMessage('assistant-1', 'assistant', 'run-extending', '2026-10-20T12:00:20Z'),
        message('user-2-optimistic', '2026-10-20T12:01:00Z'),
      ],
      [
        { ...operation('search-1', '2026-10-20T12:00:05Z'), run_id: 'run-extending' },
        { ...operation('search-2', '2026-10-20T12:01:05Z'), run_id: 'run-extending' },
      ],
    )

    expect(timeline.map((entry) => `${entry.kind}:${entry.id}`)).toEqual([
      'message:user-1',
      'tool:search-1',
      'message:assistant-1',
      'message:user-2-optimistic',
      'tool:search-2',
    ])
  })

  it('places each plan revision in chronological order across turns and within a repair turn', () => {
    const taskCard: TaskCardState = {
      runId: 'run-extending',
      sequence: 5,
      currentRevision: 3,
      planRevisions: [
        {
          revision: 1,
          review_digest: 'a'.repeat(64),
          steps: [{ id: 's1', intent: 'Search MacBook' }],
          created_at: '2026-10-20T12:00:01Z',
        },
        {
          revision: 2,
          review_digest: 'b'.repeat(64),
          steps: [{ id: 's2', intent: 'Search Lenovo' }],
          created_at: '2026-10-20T12:01:01Z',
        },
        {
          revision: 3,
          review_digest: 'c'.repeat(64),
          steps: [{ id: 's3', intent: 'Retry Lenovo' }],
          created_at: '2026-10-20T12:01:10Z',
        },
      ],
      progress: { schema_version: 1, run_id: 'run-extending', revision: 3, mode: 'auto' },
      dispositions: [],
      pendingDecision: null,
      resolvedDecisions: [],
      decisionError: null,
      readOnly: false,
    }
    const timeline = buildConversationTimeline(
      [
        runMessage('user-1', 'user', 'run-extending', '2026-10-20T12:00:00Z'),
        runMessage('assistant-1', 'assistant', 'run-extending', '2026-10-20T12:00:20Z'),
        runMessage('user-2', 'user', 'run-extending', '2026-10-20T12:01:00Z'),
      ],
      [
        { ...operation('search-1', '2026-10-20T12:00:05Z'), run_id: 'run-extending' },
        { ...operation('search-2', '2026-10-20T12:01:05Z'), run_id: 'run-extending' },
        { ...operation('search-3', '2026-10-20T12:01:15Z'), run_id: 'run-extending' },
      ],
      [taskCard],
      'run-extending',
    )

    expect(timeline.map((entry) => `${entry.kind}:${entry.id}`)).toEqual([
      'message:user-1',
      'task:run-extending:rev:1',
      'tool:search-1',
      'message:assistant-1',
      'message:user-2',
      'task:run-extending:rev:2',
      'tool:search-2',
      'task:run-extending:rev:3',
      'tool:search-3',
    ])
  })

  it('orders naive UTC message/event timestamps consistently with Z-suffixed tool operations', () => {
    const taskCard: TaskCardState = {
      runId: 'run-extending',
      sequence: 4,
      currentRevision: 2,
      planRevisions: [
        {
          revision: 1,
          review_digest: 'a'.repeat(64),
          steps: [{ id: 's1', intent: 'Search Dell laptops' }],
          created_at: '2026-12-16T01:40:02.100000',
        },
        {
          revision: 2,
          review_digest: 'b'.repeat(64),
          steps: [{ id: 's2', intent: 'Search iPad prices' }],
          created_at: '2026-12-16T01:41:02.100000',
        },
      ],
      progress: { schema_version: 1, run_id: 'run-extending', revision: 2, mode: 'auto' },
      dispositions: [],
      pendingDecision: null,
      resolvedDecisions: [],
      decisionError: null,
      readOnly: false,
    }
    const timeline = buildConversationTimeline(
      [
        runMessage('user-1', 'user', 'run-extending', '2026-12-16T01:40:00.100000'),
        runMessage('assistant-1', 'assistant', 'run-extending', '2026-12-16T01:40:20.100000'),
        runMessage('user-2', 'user', 'run-extending', '2026-12-16T01:41:00.100000'),
        runMessage('assistant-2', 'assistant', 'run-extending', '2026-12-16T01:41:20.100000'),
      ],
      [
        { ...operation('search-dell', '2026-12-16T01:40:05.100000Z'), run_id: 'run-extending' },
        { ...operation('search-ipad', '2026-12-16T01:41:05.100000Z'), run_id: 'run-extending' },
      ],
      [taskCard],
      'run-extending',
    )

    expect(timeline.map((entry) => `${entry.kind}:${entry.id}`)).toEqual([
      'message:user-1',
      'task:run-extending:rev:1',
      'tool:search-dell',
      'message:assistant-1',
      'message:user-2',
      'task:run-extending:rev:2',
      'tool:search-ipad',
      'message:assistant-2',
    ])
  })

  it('places task-v6 decisions chronologically after the matching plan revision or tool call', () => {
    const taskCard: TaskCardState = {
      runId: 'run-1',
      sequence: 10,
      currentRevision: 2,
      planRevisions: [
        {
          revision: 1,
          review_digest: 'a'.repeat(64),
          steps: [{ id: 's1', intent: 'Inspect schema' }],
          created_at: '2026-12-16T01:40:02Z',
        },
        {
          revision: 2,
          review_digest: 'b'.repeat(64),
          steps: [{ id: 's2', intent: 'Compute costs' }],
          created_at: '2026-12-16T01:40:10Z',
        },
      ],
      progress: { schema_version: 1, run_id: 'run-1', revision: 2, mode: 'copilot' },
      dispositions: [],
      pendingDecision: null,
      resolvedDecisions: [],
      decisionError: null,
      readOnly: false,
    }
    const baseTimeline = buildConversationTimeline(
      [runMessage('user-1', 'user', 'run-1', '2026-12-16T01:40:00Z')],
      [{ ...operation('python-1', '2026-12-16T01:40:05Z'), run_id: 'run-1' }],
      [taskCard],
      'run-1',
    )
    const v6PlanCard: TaskCardStateV2 = {
      task_id: 'task-1',
      origin_run_id: 'run-1',
      current_run_id: 'run-1',
      sequence: 10,
      currentRevision: 2,
      progress: {
        schema_version: 2,
        task_id: 'task-1',
        origin_run_id: 'run-1',
        current_run_id: 'run-1',
        plan_revision: 2,
        disposition: 'pending',
        step_count: 1,
        attempt_count: 1,
        cycle_count: 1,
        source_links: [],
        report_links: [],
        verified_outputs: [],
        allowance_lines: [],
        pending_decision_id: 'req-2',
      },
      pendingDecision: null,
      decisionError: null,
      readOnly: false,
      submitting: false,
      decisionBinding: null,
      lastResult: null,
    }

    const withPlanDecision = insertTaskV2Entries(baseTimeline, [v6PlanCard])
    expect(withPlanDecision.map((entry) => `${entry.kind}:${entry.id}`)).toEqual([
      'message:user-1',
      'task:run-1:rev:1',
      'tool:python-1',
      'task:run-1:rev:2',
      'task-v6:task-1',
    ])

    const rev1Timeline = buildConversationTimeline(
      [runMessage('user-1', 'user', 'run-1', '2026-12-16T01:40:00Z')],
      [{ ...operation('python-1', '2026-12-16T01:40:05Z'), run_id: 'run-1' }],
      [{ ...taskCard, currentRevision: 1, planRevisions: [taskCard.planRevisions[0]] }],
      'run-1',
    )
    const withToolDecision = insertTaskV2Entries(rev1Timeline, [
      { ...v6PlanCard, currentRevision: 1, progress: { ...v6PlanCard.progress, plan_revision: 1 } },
    ])
    expect(withToolDecision.map((entry) => `${entry.kind}:${entry.id}`)).toEqual([
      'message:user-1',
      'task:run-1:rev:1',
      'tool:python-1',
      'task-v6:task-1',
    ])
  })
})
