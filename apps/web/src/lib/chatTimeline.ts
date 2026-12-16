import type { ChatMessage, TaskCardState, TaskCardStateV2, ToolOperationSummary } from '@/types'
import { compareInstants, timestampInstant, type TimestampInstant } from '@/lib/timestamp'

export type ConversationEntry =
  | { kind: 'message'; id: string; runId: string | null; createdAt: string | null; message: ChatMessage }
  | { kind: 'tool'; id: string; runId: string | null; createdAt: string | null; operation: ToolOperationSummary }
  | { kind: 'task'; id: string; runId: string | null; createdAt: string | null; card: TaskCardState; planRevision: number | null }

export type TimelineEntry =
  | ConversationEntry
  | { kind: 'task-v6'; id: string; cardV2: TaskCardStateV2 }

type TimelineGapItem = Extract<ConversationEntry, { kind: 'tool' | 'task' }>

interface RunSegment {
  startUser: number | null
  lastUser: number | null
  answer: number | null
}

function buildRunSegments(messages: ChatMessage[]): Map<string, RunSegment[]> {
  const segmentsByRun = new Map<string, RunSegment[]>()
  messages.forEach((message, index) => {
    if (!message.run_id) return
    let segments = segmentsByRun.get(message.run_id)
    if (!segments) {
      segments = []
      segmentsByRun.set(message.run_id, segments)
    }
    if (message.role === 'user') {
      const current = segments.at(-1)
      if (!current || current.answer !== null) {
        segments.push({ startUser: index, lastUser: index, answer: null })
      } else {
        current.lastUser = index
      }
    } else if (message.role === 'assistant') {
      const current = segments.at(-1)
      if (current && current.answer === null) {
        current.answer = index
      } else {
        segments.push({ startUser: null, lastUser: null, answer: index })
      }
    }
  })
  return segmentsByRun
}

function anchorOperationPosition(
  instant: TimestampInstant | null,
  rawPosition: number,
  segments: RunSegment[] | undefined,
  messageInstants: Array<TimestampInstant | null>,
  messages: ChatMessage[],
): number {
  if (!segments?.length) return rawPosition
  // Extending sessions reuse one run_id across turns; pick the first turn
  // segment whose assistant answer is not strictly before this operation.
  const segment = segments.find((candidate) => {
    if (candidate.answer === null) return true
    if (!instant) return false
    const answerInstant = messageInstants[candidate.answer]
    return !answerInstant || compareInstants(instant, answerInstant) <= 0
  }) ?? segments.at(-1)!

  if (
    segment === segments.at(-1) &&
    segment.answer !== null &&
    segment.answer < messages.length - 1
  ) {
    const answerInstant = messageInstants[segment.answer]
    const hasLaterUnlinkedUser = messages
      .slice(segment.answer + 1)
      .some((message) => message.role === 'user' && !message.run_id)
    const afterAnswer = instant
      ? answerInstant !== null && compareInstants(instant, answerInstant) > 0
      : hasLaterUnlinkedUser
    if (afterAnswer && hasLaterUnlinkedUser) {
      return Math.max(segment.answer + 1, rawPosition)
    }
  }

  if (segment.startUser !== null) {
    const end = segment.answer ?? segment.lastUser! + 1
    return Math.max(segment.startUser + 1, Math.min(rawPosition, end))
  }
  return segment.answer !== null ? Math.min(rawPosition, segment.answer) : rawPosition
}

function findTaskFallbackPosition(
  messages: ChatMessage[],
  runId: string,
  isActive: boolean,
): number {
  let currentTurnStart = -1
  let lastTurnStart = -1
  let sawAnswer = false
  let unlinkedUserAfterAnswer = -1
  messages.forEach((message, index) => {
    if (message.run_id === runId) {
      if (message.role === 'user') {
        if (currentTurnStart < 0 || sawAnswer) {
          currentTurnStart = index
          sawAnswer = false
        }
        lastTurnStart = currentTurnStart
      } else if (message.role === 'assistant') {
        sawAnswer = true
      }
    } else if (
      isActive &&
      sawAnswer &&
      !message.run_id &&
      message.role === 'user' &&
      unlinkedUserAfterAnswer < 0
    ) {
      unlinkedUserAfterAnswer = index
    }
  })
  const anchor = sawAnswer && unlinkedUserAfterAnswer >= 0 ? unlinkedUserAfterAnswer : lastTurnStart
  if (anchor >= 0) return anchor + 1
  return isActive ? messages.length : -1
}

function positionForTimestamp(
  createdAt: string | null | undefined,
  runId: string | null | undefined,
  segmentsByRun: Map<string, RunSegment[]>,
  messageInstants: Array<TimestampInstant | null>,
  messages: ChatMessage[],
): number {
  const instant = timestampInstant(createdAt)
  const nextMessage = instant
    ? messageInstants.findIndex((messageInstant) => messageInstant !== null && compareInstants(messageInstant, instant) > 0)
    : -1
  const rawPosition = nextMessage < 0 ? messages.length : nextMessage
  return anchorOperationPosition(
    instant,
    rawPosition,
    runId ? segmentsByRun.get(runId) : undefined,
    messageInstants,
    messages,
  )
}

/** Preserve the store's message order, inserting tools and task plan revisions for presentation only. */
export function buildConversationTimeline(
  messages: ChatMessage[],
  operations: ToolOperationSummary[],
  tasks: TaskCardState[] = [],
  activeTaskRunId: string | null = null,
): ConversationEntry[] {
  const messageEntries: ConversationEntry[] = messages.map((message) => ({
    kind: 'message',
    id: message.id,
    runId: message.run_id ?? null,
    createdAt: message.created_at || null,
    message,
  }))
  const messageInstants = messages.map((message) => timestampInstant(message.created_at))
  const segmentsByRun = buildRunSegments(messages)

  // History is already ordered by the server, and local sends are appended by
  // the store. Never re-sort these messages against the browser clock: an
  // optimistic send (even after its ID is acknowledged) can otherwise jump
  // above history until completion replaces its timestamp with the server's.
  const itemsByPosition: TimelineGapItem[][] = Array.from(
    { length: messages.length + 1 }, () => [],
  )
  for (const operation of operations) {
    // Timestamps choose a gap (including between clarification replies), never
    // reorder messages. Run segments keep skewed worker clocks inside the turn.
    const position = positionForTimestamp(
      operation.created_at,
      operation.run_id,
      segmentsByRun,
      messageInstants,
      messages,
    )
    itemsByPosition[position].push({
      kind: 'tool',
      id: operation.id,
      runId: operation.run_id || null,
      createdAt: operation.created_at || null,
      operation,
    })
  }

  for (const card of tasks) {
    if (!card.planRevisions.length && !card.pendingDecision && !card.resolvedDecisions.length) continue
    const fallbackPosition = findTaskFallbackPosition(
      messages,
      card.runId,
      card.runId === activeTaskRunId,
    )
    if (card.planRevisions.length) {
      for (const plan of card.planRevisions) {
        const createdAt = plan.created_at || null
        const hasTimestamp = timestampInstant(createdAt) !== null
        const position = hasTimestamp
          ? positionForTimestamp(createdAt, card.runId, segmentsByRun, messageInstants, messages)
          : fallbackPosition
        if (position < 0) continue
        itemsByPosition[position].push({
          kind: 'task',
          id: `${card.runId}:rev:${plan.revision}`,
          runId: card.runId,
          createdAt,
          card,
          planRevision: plan.revision,
        })
      }
    } else if (fallbackPosition >= 0) {
      itemsByPosition[fallbackPosition].push({
        kind: 'task',
        id: card.runId,
        runId: card.runId,
        createdAt: null,
        card,
        planRevision: null,
      })
    }
  }

  const entries: ConversationEntry[] = []
  messageEntries.forEach((entry, index) => {
    itemsByPosition[index].sort(compareGapItems)
    entries.push(...itemsByPosition[index], entry)
  })
  itemsByPosition[messages.length].sort(compareGapItems)
  entries.push(...itemsByPosition[messages.length])
  return entries
}

function compareGapItems(left: TimelineGapItem, right: TimelineGapItem): number {
  const leftInstant = timestampInstant(left.createdAt)
  const rightInstant = timestampInstant(right.createdAt)
  if (leftInstant && rightInstant) {
    const byInstant = compareInstants(leftInstant, rightInstant)
    if (byInstant !== 0) return byInstant
  }
  // An undated plan card anchors at the start of its turn before tools;
  // undated tools stay after dated items in the same gap.
  if (Boolean(leftInstant) !== Boolean(rightInstant)) {
    if (left.kind === 'task' && !leftInstant) return -1
    if (right.kind === 'task' && !rightInstant) return 1
    return leftInstant ? -1 : 1
  }
  if (left.kind !== right.kind) return left.kind === 'task' ? -1 : 1
  if (left.kind === 'task' && right.kind === 'task') {
    const revDiff = (left.planRevision ?? 0) - (right.planRevision ?? 0)
    if (revDiff !== 0) return revDiff
  }
  return left.id.localeCompare(right.id)
}

/** Place each v6 task card in chronological timeline order after its matching plan, tool call, or user turn. */
export function insertTaskV2Entries(
  timeline: ConversationEntry[],
  tasksV2: TaskCardStateV2[],
): TimelineEntry[] {
  const result: TimelineEntry[] = [...timeline]
  for (const card of tasksV2) {
    const matchesRun = (runId: string | null) =>
      runId !== null && (runId === card.current_run_id || runId === card.origin_run_id)
    let anchor = -1
    for (let i = result.length - 1; i >= 0; i--) {
      const entry = result[i]
      if (
        entry.kind === 'task' &&
        matchesRun(entry.runId) &&
        (!card.progress.plan_revision || entry.planRevision === card.progress.plan_revision)
      ) {
        anchor = i
        break
      }
    }
    if (anchor < 0) {
      for (let i = result.length - 1; i >= 0; i--) {
        const entry = result[i]
        if (entry.kind === 'task' && matchesRun(entry.runId)) {
          anchor = i
          break
        }
      }
    }
    if (anchor >= 0) {
      while (anchor + 1 < result.length) {
        const nextEntry = result[anchor + 1]
        if (nextEntry.kind !== 'tool' || !matchesRun(nextEntry.runId)) break
        anchor += 1
      }
    } else {
      for (let i = result.length - 1; i >= 0; i--) {
        const entry = result[i]
        if (
          entry.kind !== 'task-v6' &&
          matchesRun(entry.runId) &&
          (entry.kind === 'tool' || (entry.kind === 'message' && entry.message.role === 'user'))
        ) {
          anchor = i
          break
        }
      }
    }
    const item: TimelineEntry = { kind: 'task-v6', id: card.task_id, cardV2: card }
    if (anchor >= 0) result.splice(anchor + 1, 0, item)
    else result.push(item)
  }
  return result
}
