import { describe, expect, it, beforeEach, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { useChatStore } from '@/stores/chat'
import { useTaskProgressStore } from '@/stores/taskProgress'

// P7 (PlanningV2Reload.test.ts): reload WITHOUT old events — the snapshot's
// own v6 reads (Snapshot.task_summaries/session, the two nullable keys the
// API SnapshotResponse gained at events/schemas.py:334-335) must
// reconstruct the task card, the pending-decision linkage and the source/
// report link state EXACTLY as the live event sequence folded (spec P1/P7:
// emitted schema-2 rows carry the same shared projections the reload reads
// produce, so a fold from either side lands the same card). P8 store legs:
// session.status 'idle' folds to the status WORD `idle` with NO completion
// inference — the store reads words, never implies them (17A's "run success
// ≠ verified task", mirror of 17B-D4) — and `session: null` folds to NO
// session card at all.
vi.mock('@/services/api', () => ({
  default: { get: vi.fn(), post: vi.fn(), patch: vi.fn() },
  authApi: { login: vi.fn(), register: vi.fn(), logout: vi.fn() },
  conversationsApi: { list: vi.fn(), get: vi.fn() },
  modelProfilesApi: { list: vi.fn() },
  capabilitiesApi: { list: vi.fn() },
  preferencesApi: { get: vi.fn(), update: vi.fn() },
  runsApi: { submitTurn: vi.fn(), getSnapshot: vi.fn(), getRun: vi.fn(), getOperations: vi.fn(), cancelRun: vi.fn() },
  taskDecisionApi: { submit: vi.fn() },
  submitTaskDecisionV2: vi.fn(),
}))

const TASK_ID = '11111111-1111-1111-1111-111111111111'
const ORIGIN_RUN = '22222222-2222-2222-2222-222222222222'
const SUCCESSOR_RUN = '33333333-3333-3333-3333-333333333333'
const OPEN_REQUEST = '44444444-4444-4444-4444-444444444444'
const SESSION_ID = '55555555-5555-5555-5555-555555555555'

// One shared v6 projection, seeded on BOTH read paths (the event envelope's
// `task` and the snapshot's task_summaries entry): field-for-field against
// the maintained TaskSummaryV2 (v6_projections.py:48) — disposition is a
// durable WORD read, counts come from the ledger, and the links stay
// already-public.
function v6Projection() {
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
    source_links: [ORIGIN_RUN],
    report_links: [SUCCESSOR_RUN],
    verified_outputs: [],
    allowance_lines: [
      { dimension: 'generation_attempts', consumed: 1, reserved: 1, effective_limit: 3, hard_cap: 6 },
      { dimension: 'model_turns', consumed: 1, reserved: 0, effective_limit: 2, hard_cap: 2 },
    ],
    pending_decision_id: OPEN_REQUEST,
  }
}

const DECISION_BINDING = {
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

function sessionSummary(status: 'idle' | 'waiting') {
  // The maintained SessionSummaryV1 (runs/sessions/projections.py:70):
  // identity, the status WORD, lineage — the blocker only when one waits,
  // in already-public words.
  return {
    schema_version: 1,
    session_id: SESSION_ID,
    epoch: 1,
    status,
    run_id: SUCCESSOR_RUN,
    task_id: TASK_ID,
    blocker:
      status === 'waiting'
        ? {
            id: 'blocker-1',
            request_id: OPEN_REQUEST,
            reason: 'The connector needs a search before this step can carry on.',
            configuration_digest: 'c'.repeat(64),
            expires_at: '2026-11-13T10:00:00Z',
            connector_kind: 'brave',
            connector_visibility: 'global',
            connector_revision: 1,
            connector_id: 'connector-1',
          }
        : null,
  }
}

function liveEvent(sequence: number, type: string, payload: Record<string, unknown>, id = `live-${sequence}`) {
  // A schema-2 event row exactly as append_schema2_event stores it: the
  // payload IS the maintained envelope (schema_version 2 + the shared
  // projection), the row's run_id names the successor.
  return {
    id,
    conversation_id: 'c1',
    run_id: SUCCESSOR_RUN,
    sequence,
    type,
    payload,
    created_at: '2026-11-12T10:00:00Z',
  }
}

function foldLive() {
  // The live lane: the schema-2 rows the maintained emitters mint
  // (continuation.py: task.continuation_requested, task.continued,
  // session.updated) replayed through the conversation fold.
  const chat = useChatStore()
  chat.processDurableEvent(liveEvent(3, 'task.continuation_requested', { schema_version: 2, task: v6Projection() }))
  chat.processDurableEvent(liveEvent(5, 'task.continued', { schema_version: 2, task: v6Projection() }))
  chat.processDurableEvent(liveEvent(6, 'session.updated', { schema_version: 2, session: sessionSummary('idle') }))
  return chat
}

function foldSnapshotOnly(sequence: number) {
  // ZERO events replayed: a reconnect past the pruning horizon reads only
  // the snapshot (loadConversation folds these surfaces right after the
  // schema-1 task fold — chat.ts foldSnapshotV2Surfaces call site).
  const chat = useChatStore()
  chat.foldSnapshotV2Surfaces(
    'c1',
    {
      conversation_id: 'c1',
      sequence,
      events: [],
      session: sessionSummary('idle'),
      task_summaries: { [TASK_ID]: v6Projection() },
      // 19D: the snapshot's own decision bindings — the authenticated
      // read of the persisted OPEN row, keyed by the SAME task id.
      task_decisions: { [TASK_ID]: DECISION_BINDING },
    },
  )
  return chat
}

describe('planning v2 reload', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
  })

  it('replays an older task lane without rewinding the card', () => {
    const store = useTaskProgressStore()
    store.handleEvent(liveEvent(5, 'task.continued', { schema_version: 2, task: v6Projection() }))
    // A reconnect replays the stream: older sequences never rewind what
    // already landed (same fold rule the legacy lane applies).
    store.handleEvent({ ...liveEvent(2, 'task.continuation_requested', { schema_version: 2, task: v6Projection() }), id: 'older-replay' })
    expect(store.cardsV2.get(TASK_ID)!.sequence).toBe(5)
    expect(store.cardsV2.get(TASK_ID)!.progress.disposition).toBe('partial')
  })

  it('reconstructs the snapshot-only reload equal to the live fold field-for-field', () => {
    // The live fold and the snapshot-only fold run against SEPARATE Pinia
    // instances so each fold's own taskProgress store can be read without
    // the next setActivePinia swapping the wrong store into view.
    setActivePinia(createPinia())
    const live = foldLive()
    const liveCards = useTaskProgressStore().cardsV2
    setActivePinia(createPinia())
    const reload = foldSnapshotOnly(9)
    const reloadCards = useTaskProgressStore().cardsV2

    const liveCard = liveCards.get(TASK_ID)
    const reloadCard = reloadCards.get(TASK_ID)
    expect(liveCard).toBeDefined()
    expect(reloadCard).toBeDefined()
    // The decision binding hydrates ONLY from the authenticated snapshot
    // read: the event fold names the pending id (progress.pending_decision_id)
    // but claims no binding — a pending id alone strands nothing and
    // fabricates nothing, the binding follows the authenticated rehydration.
    expect(liveCard.decisionBinding).toBeNull()
    expect(reloadCard.decisionBinding).toEqual(DECISION_BINDING)

    // The equality pin: BOTH folds land the same DURABLE card fields
    // (P7/P1 authority — emitted envelope == reload read == this card).
    // The replay watermark legitimately differs: the live lane ends at its
    // last event (5), the reload lands at the committed cursor (9) —
    // pinned separately; every durable field must agree.
    expect(liveCard.sequence).toBe(5)
    expect(reloadCard.sequence).toBe(9)
    for (const other of [liveCard, reloadCard]) {
      expect(other.task_id).toBe(TASK_ID)
      expect(other.origin_run_id).toBe(ORIGIN_RUN)
      expect(other.current_run_id).toBe(SUCCESSOR_RUN)
      expect(other.currentRevision).toBe(2)
      expect(other.pendingDecision).toBeNull()
      expect(other.decisionError).toBeNull()
      expect(other.readOnly).toBe(false)
      expect(other.submitting).toBe(false)
    }
    expect(reloadCard.progress).toEqual(liveCard.progress)

    const summary = v6Projection()
    for (const card of [liveCard, reloadCard]) {
      // Field-for-field against the shared projection both paths carried:
      expect(card.progress.disposition).toBe('partial')
      expect(card.progress.attempt_count).toBe(2)
      expect(card.progress.cycle_count).toBe(1)
      expect(card.progress.source_links).toEqual(summary.source_links)
      expect(card.progress.report_links).toEqual(summary.report_links)
      expect(card.progress.allowance_lines).toEqual(summary.allowance_lines)
      expect(card.origin_run_id).toBe(ORIGIN_RUN)
      expect(card.current_run_id).toBe(SUCCESSOR_RUN)
      // Pending-decision linkage present on BOTH paths: the durable read
      // names the open request ⇒ the card shows waiting.
      expect(card.progress.pending_decision_id).toBe(OPEN_REQUEST)
    }

    // Task-grouped linkage: the timeline entries that name a run of this
    // lane carry the task_id — derived from the payload/summary ids the
    // folds NAMED, never run-guesswork.
    for (const fold of [live, reload]) {
      expect(fold.sessionCardFor('c1')!.status).toBe('idle')
      expect(fold.taskLaneFor('c1', SUCCESSOR_RUN)).toBe(TASK_ID)
      expect(fold.taskLaneFor('c1', ORIGIN_RUN)).toBe(TASK_ID)
    }

    // Constituent run audit cards stay the pipeline's own: grouping is
    // metadata, and this fold names NO run cards at all.
    expect(live.runCards.has('c1')).toBe(false)
    expect(reload.runCards.has('c1')).toBe(false)
  })

  it('folds session status word idle with no completion inference', () => {
    const chat = foldSnapshotOnly(7)
    const session = chat.sessionCardFor('c1')!
    // P8 store leg: the WORD travels as the record states it — `idle` is
    // NOT a completed conversation (17B-D4/P8): the fold adds no status,
    // no "completed" shape, and infers nothing from lineage.
    expect(session.status).toBe('idle')
    expect(session.run_id).toBe(SUCCESSOR_RUN)
    expect(session.task_id).toBe(TASK_ID)
    expect(session.blocker).toBeNull()
  })

  it('folds a null session to no session card and empty summaries claim nothing', () => {
    // The legacy-conversation shape: events/schemas.py:367-373 keeps both
    // new keys NULL/empty, so the fold claims NOTHING — no session card,
    // no task card, no linkage (P5 byte-identical reload).
    const chat = useChatStore()
    chat.foldSnapshotV2Surfaces(
      'c1',
      {
        conversation_id: 'c1',
        sequence: 8,
        events: [],
        session: null,
        task_summaries: {},
        task_decisions: {},
      },
    )
    expect(chat.sessionCardFor('c1')).toBeNull()
    expect(chat.laneTaskIds.get('c1')?.size ?? 0).toBe(0)
    expect(useTaskProgressStore().cardsV2.size).toBe(0)
  })
})
