import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import { generateRequestId } from '@/lib/requestId'
import { lifecycleConflictCode } from '@/lib/lifecycleErrors'
import api, { runsApi, modelProfilesApi, capabilitiesApi, conversationsApi } from '@/services/api'
import { useAgentModeStore } from '@/stores/agentMode'
import { useTaskProgressStore } from '@/stores/taskProgress'
import type {
  CapabilitySummary,
  ChatMessage,
  Conversation,
  DurableEvent,
  ErrorSummary,
  InboxMessageSummary,
  MessageAdmissionResponse,
  MessageAttachment,
  ModelProfileCatalog,
  PythonReportSummaryV2,
  Run,
  RunCard,
  SessionSummaryV1,
  Snapshot,
  SnapshotRun,
  TaskSummaryV2,
  ToolCommandRequest,
  ToolOperationSummary,
  TurnSubmitRequest,
} from '@/types'

export const useChatStore = defineStore('chat', () => {
  const conversations = ref<Conversation[]>([])
  const archivedConversations = ref<Conversation[]>([])
  const currentConversation = ref<Conversation | null>(null)
  const conversationMetadataReady = ref(false)
  const currentConversationReadOnly = computed(() => Boolean(
    currentConversation.value && (
      !conversationMetadataReady.value ||
      currentConversation.value.archived_at ||
      currentConversation.value.project_archived_at
    ),
  ))
  const messages = ref<ChatMessage[]>([])
  const isStreaming = ref(false)
  const error = ref<string | null>(null)

  // Durable run state
  // Run cards: one per conversation, keyed by conversation ID
  const runCards = ref<Map<string, RunCard>>(new Map())
  // Search operations are independent durable timeline entries. Keep them by
  // conversation because the pinned run card only describes the latest run.
  const toolOperationsByConversation = ref<Map<string, Map<string, ToolOperationSummary>>>(new Map())
  // Pending requests: request_id -> the exact payload that was sent. A retry
  // replays this payload, so the provider it named travels with it.
  const pendingRequests = ref<Map<string, { conversation_id: string; payload: TurnSubmitRequest; attachments?: MessageAttachment[] }>>(
    new Map(),
  )
  const pendingToolRequests = ref<Map<string, { conversation_id: string; payload: ToolCommandRequest }>>(
    new Map(),
  )
  // The card a follow-up turn may EXTEND, stashed while that turn's admission
  // is in flight: nothing states which run a turn belongs to until the
  // admission names its run_id, so the card is chosen once that is known — a
  // same-run follow-up keeps what the run accumulated, a new run starts fresh.
  const priorCardsByRequest = new Map<string, RunCard>()
  // Applied event IDs (for deduplication)
  const appliedEventIds = ref<Set<string>>(new Set())
  // Cursor per conversation (last committed sequence)
  const cursors = ref<Map<string, number>>(new Map())
  // Durable inbox states per conversation, keyed by message ID. Admission and
  // status events fold into this map, and a reload replaces it with the
  // snapshot's own bounded projection. It is a fold, never a second authority.
  const inboxMessages = ref<Map<string, Map<string, InboxMessageSummary>>>(new Map())
  // The last event sequence folded per message, so a replay never regresses a
  // promoted or failed state back to queued.
  const inboxEventSequences = ref<Map<string, Map<string, number>>>(new Map())
  // Planning v2 surfaces (the conversation snapshot response's own session
  // and v6 task reads — see Snapshot.session/task_summaries in @/types, the
  // two nullable keys events/schemas.py:334-335 gained): the session card
  // entry per conversation keeps the folded SessionSummaryV1 with the
  // sequence the timeline can order it at — its status WORD travels whole
  // and is NEVER implied from delivery (idle ≠ completed, P8 store leg), and
  // the NEW SessionStatus.vue render stays 17B3's.
  const sessionCards = ref<Map<string, { session: SessionSummaryV1 | null; sequence: number }>>(new Map())
  // Task-grouped history LINKAGE (metadata for 17B3 to render — the audit-
  // card pipeline stays exactly as it is): every timeline entry that names
  // a run in a v6 lane carries the task_id linkage, derived ONLY from the
  // durable ids the event payloads and summary keys state — never run-
  // guesswork, never inferred from lineage order.
  const laneTaskIds = ref<Map<string, Map<string, string>>>(new Map())

  // What this installation offers, and what the next turn will use. A browser
  // names a profile only: never an endpoint, adapter, or credential.
  const modelProfiles = ref<ModelProfileCatalog | null>(null)
  const selectedProfileId = ref<string | null>(null)
  const selectedFallbackIds = ref<string[]>([])
  // A missing catalog is stated where the choice is made, not as a page-wide
  // failure: the installation still answers with its default.
  const profileError = ref<string | null>(null)
  const searchCapabilities = ref<CapabilitySummary[]>([])
  const capabilityError = ref<string | null>(null)
  // True only while the submit request itself is in flight. The payload — and
  // with it the provider — is already fixed, so a selection change cannot
  // land in this turn. A run that already exists keeps its own provider
  // regardless of what is selected next.
  const isSubmitting = ref(false)
  let conversationLoadGeneration = 0
  let activeListGeneration = 0
  let archivedListGeneration = 0
  let lifecycleIdentityGeneration = 0
  const conversationOperationGenerations = new Map<string, number>()
  const inboxStreams = new Set<string>()
  const inboxPending = new Set<string>()

  async function getConversations() {
    const generation = ++activeListGeneration
    const identity = lifecycleIdentityGeneration
    try {
      const response = await conversationsApi.list('active')
      if (generation !== activeListGeneration || identity !== lifecycleIdentityGeneration) return
      conversations.value = response.data
    } catch (err: unknown) {
      if (generation !== activeListGeneration || identity !== lifecycleIdentityGeneration) return
      const axiosErr = err as { response?: { data?: { detail?: string } } }
      error.value =
        axiosErr.response?.data?.detail ?? 'Failed to load conversations'
    }
  }

  async function loadArchivedConversations(): Promise<void> {
    const generation = ++archivedListGeneration
    const identity = lifecycleIdentityGeneration
    try {
      const response = await conversationsApi.list('archived')
      if (generation !== archivedListGeneration || identity !== lifecycleIdentityGeneration) return
      archivedConversations.value = response.data
    } catch (err: unknown) {
      if (generation !== archivedListGeneration || identity !== lifecycleIdentityGeneration) return
      error.value = safeMessage(err, 'Failed to load archived conversations')
    }
  }

  function applyConversationMetadata(conversation: Conversation): void {
    const activeIndex = conversations.value.findIndex(
      (item) => item.id === conversation.id,
    )
    const archivedIndex = archivedConversations.value.findIndex(
      (item) => item.id === conversation.id,
    )
    const active = conversations.value.filter((item) => item.id !== conversation.id)
    const archived = archivedConversations.value.filter((item) => item.id !== conversation.id)
    if (conversation.archived_at) {
      archived.splice(
        archivedIndex < 0 ? 0 : Math.min(archivedIndex, archived.length),
        0,
        conversation,
      )
    } else if (!conversation.project_archived_at) {
      active.splice(
        activeIndex < 0 ? 0 : Math.min(activeIndex, active.length),
        0,
        conversation,
      )
    }
    conversations.value = active
    archivedConversations.value = archived
  }

  async function refreshLifecycleAfterConflict(conversationId: string): Promise<void> {
    const identity = lifecycleIdentityGeneration
    const message = error.value
    await Promise.all([getConversations(), loadArchivedConversations()])
    if (identity !== lifecycleIdentityGeneration) return
    try {
      const response = await conversationsApi.get(conversationId)
      if (identity !== lifecycleIdentityGeneration) return
      const conversation = response.data
      applyConversationMetadata(conversation)
      if (currentConversation.value?.id === conversationId) {
        currentConversation.value = conversation
        conversationMetadataReady.value = true
      }
    } catch {
      // The caller retains the safe conflict message; a removed scope may no
      // longer be available to refresh as metadata.
    }
    if (identity === lifecycleIdentityGeneration) error.value = message
  }

  async function archiveConversation(conversationId: string): Promise<void> {
    activeListGeneration += 1
    archivedListGeneration += 1
    const identity = lifecycleIdentityGeneration
    const operation = (conversationOperationGenerations.get(conversationId) ?? 0) + 1
    conversationOperationGenerations.set(conversationId, operation)
    try {
      const response = await conversationsApi.archive(conversationId)
      if (identity !== lifecycleIdentityGeneration || conversationOperationGenerations.get(conversationId) !== operation) return
      applyConversationMetadata(response.data)
      if (currentConversation.value?.id === conversationId) {
        currentConversation.value = response.data
        conversationMetadataReady.value = true
      }
    } catch (err: unknown) {
      const currentOperation = conversationOperationGenerations.get(conversationId) === operation
      if (identity === lifecycleIdentityGeneration && currentOperation) {
        error.value = safeMessage(err, 'The conversation could not be archived. Reload and try again.')
      }
      if (statusCode(err) === 409 && identity === lifecycleIdentityGeneration && currentOperation) {
        await refreshLifecycleAfterConflict(conversationId)
      }
      throw err
    }
  }

  async function restoreConversation(conversationId: string): Promise<Conversation> {
    activeListGeneration += 1
    archivedListGeneration += 1
    const identity = lifecycleIdentityGeneration
    const operation = (conversationOperationGenerations.get(conversationId) ?? 0) + 1
    conversationOperationGenerations.set(conversationId, operation)
    try {
      const response = await conversationsApi.restore(conversationId)
      if (identity === lifecycleIdentityGeneration && conversationOperationGenerations.get(conversationId) === operation) {
        applyConversationMetadata(response.data)
        if (currentConversation.value?.id === conversationId) {
          currentConversation.value = response.data
          conversationMetadataReady.value = true
        }
      }
      return response.data
    } catch (err: unknown) {
      const currentOperation = conversationOperationGenerations.get(conversationId) === operation
      if (identity === lifecycleIdentityGeneration && currentOperation) {
        error.value = safeMessage(err, 'The conversation could not be restored. Reload and try again.')
      }
      if (statusCode(err) === 409 && identity === lifecycleIdentityGeneration && currentOperation) {
        await refreshLifecycleAfterConflict(conversationId)
      }
      throw err
    }
  }

  async function createConversation(title: string, projectId?: string | null): Promise<Conversation | null> {
    try {
      const res = await api.post('/conversations', {
        title,
        ...(projectId ? { project_id: projectId } : {}),
      })
      const conv = res.data as unknown as Conversation
      conversations.value.unshift(conv)
      return conv
    } catch (err: unknown) {
      const axiosErr = err as { response?: { data?: { detail?: string } } }
      error.value =
        axiosErr.response?.data?.detail ?? 'Failed to create conversation'
      return null
    }
  }

  // --- Provider selection ----------------------------------------------------
  //
  // The catalog is what this installation offers right now; a profile is the
  // only thing a browser may name. Availability is stated with a safe reason,
  // never with a credential value or an endpoint.

  async function loadModelProfiles(): Promise<void> {
    profileError.value = null
    try {
      const res = await modelProfilesApi.list()
      modelProfiles.value = res.data as unknown as ModelProfileCatalog
    } catch (err: unknown) {
      const axiosErr = err as { response?: { data?: { detail?: string } } }
      // The catalog is gone, so nothing may be claimed about a provider. The
      // selection stays: an earlier choice is still what the next turn asks
      // for, and the selector says it can no longer be confirmed.
      profileError.value =
        axiosErr.response?.data?.detail ?? 'Failed to load model profiles'
      modelProfiles.value = null
    }
  }

  async function loadCapabilities(): Promise<void> {
    capabilityError.value = null
    try {
      const res = await capabilitiesApi.list()
      searchCapabilities.value = res.data
    } catch (err: unknown) {
      const axiosErr = err as { response?: { data?: { detail?: string } } }
      capabilityError.value = axiosErr.response?.data?.detail ?? 'Failed to load search tools'
      searchCapabilities.value = []
    }
  }

  function selectProfile(profileId: string | null, fallbackIds: string[] = []): void {
    // A submission already in flight has its payload, and therefore its
    // provider, fixed. Changing selection here would be a lie about the turn
    // that is being sent, so it is ignored rather than queued.
    if (isSubmitting.value) return

    // A fallback is only offered when the profile that answers allows it;
    // anything else the caller asks for is not this profile's to serve. The
    // profile that answers is the chosen one, or the default when nothing is
    // chosen — which is the same rule the selector applies when it decides
    // whether to offer the opt-in at all. Refusing it here would leave the
    // browser offering a control the store then ignores.
    const answering = profileId ?? modelProfiles.value?.default_profile_id
    const chosen = answering
      ? (modelProfiles.value?.profiles ?? []).find(
          (profile) => profile.profile_id === answering,
        )
      : null
    const allowed = new Set(chosen ? chosen.allowed_fallback_profile_ids : [])

    selectedProfileId.value = profileId
    selectedFallbackIds.value = fallbackIds.filter((id) => allowed.has(id))
  }

  async function loadConversation(conversationId: string) {
    const loadGeneration = ++conversationLoadGeneration
    const priorMetadataReady = conversationMetadataReady.value
    conversationMetadataReady.value = false
    let snapshotProjectId: string | undefined
    let loadedMetadata: Conversation | undefined
    try {
      const metadataResponse = await conversationsApi.get(conversationId)
      if (loadGeneration !== conversationLoadGeneration) return
      loadedMetadata = metadataResponse.data
      conversationMetadataReady.value = true
      applyConversationMetadata(loadedMetadata)
    } catch (metadataError: unknown) {
      if (loadGeneration !== conversationLoadGeneration) return
      error.value = safeMessage(metadataError, 'Conversation status could not be verified. History is read-only.')
    }
    try {
      // Load snapshot first to rebuild durable state
      // 19H (19D residual B): the snapshot read's START is a reconciliation
      // boundary too — an envelope that folds DURING this attested read's
      // flight is compared against the snapshot's own cursor below.
      const operationsReadStart = seenV6Sequence.value.get(conversationId) ?? -1
      try {
        const snapRes = await runsApi.getSnapshot(conversationId)
        if (loadGeneration !== conversationLoadGeneration) return
        const snapshot = snapRes.data as unknown as Snapshot
        snapshotProjectId = snapshot.project_id
        // Replay retained events for message and title reconstruction.
        for (const event of snapshot.events) {
          processDurableEvent(event)
        }
        // Run summaries are authoritative even when every event was pruned.
        // Apply them after historical events so an older submission cannot
        // replace the conversation's latest run card.
        for (const run of snapshot.runs ?? []) {
          runCards.value.set(conversationId, runSummaryCard(run))
          // 19D fix 3: lanes landing from the INITIAL snapshot attest the
          // snapshot's OWN sequence — even a pruned/no-events snapshot attests
          // it (no global watermark race: these lanes merged BEFORE
          // foldSnapshotV2Surfaces recorded the snapshot's moment).
          // 19H (19D residual B): the read's own start boundary is threaded in,
          // so an envelope folded during this attested fold's flight is
          // reconciled against the snapshot's cursor, never silently passed.
          mergeToolOperations(conversationId, run.operations ?? [], snapshot.sequence, operationsReadStart)
          if (run.operations_next_cursor) {
            void hydrateOperationContinuation(
              conversationId,
              run.id,
              run.operations_next_cursor,
            )
          }
        }
        // A reload shows the same plan and progress the events already showed,
        // so the snapshot's own task view is folded over the event fold.
        for (const task of snapshot.tasks ?? []) {
          useTaskProgressStore().handleSnapshot(task, snapshot.sequence)
        }
        // Planning v2 surfaces fold right after the schema-1 task fold: the
        // snapshot's own session and v6 task reads are authoritative over
        // the events replayed above (reload lands without old SSE history,
        // P7), and the linkage stays metadata — constituent run audit cards
        // above keep their own entries and run identity.
        foldSnapshotV2Surfaces(conversationId, snapshot)
        // The snapshot's inbox is authoritative over the admission events
        // replayed above: it states what is queued now, not what was queued.
        applySnapshotInbox(conversationId, snapshot.inbox, snapshot.sequence)
        // Set the cursor to the snapshot's sequence (or the highest event sequence)
        const maxSeq = snapshot.events.reduce(
          (max, e) => Math.max(max, e.sequence),
          -1,
        )
        cursors.value.set(conversationId, Math.max(snapshot.sequence, maxSeq))
        // A snapshot may be pruned, so its events alone never say what a run
        // was pinned to or what it reported. The run read does, and it is the
        // only place that states it — so the card is hydrated from there.
        const rebuilt = runCards.value.get(conversationId)
        if (
          rebuilt?.run_id &&
          (rebuilt.status === 'waiting_connector' ||
            !(snapshot.runs ?? []).some((run) => run.id === rebuilt.run_id))
        ) {
          await hydrateRunCard(conversationId, rebuilt.run_id)
        }
      } catch (snapErr) {
        if (loadGeneration !== conversationLoadGeneration) return
        // Snapshot may not be available yet; fall through to messages
        console.warn('Snapshot unavailable, falling back to messages', snapErr)
      }

      // Fetch messages (authoritative for message content)
      const res = await api.get(`/conversations/${encodeURIComponent(conversationId)}/messages`)
      if (loadGeneration !== conversationLoadGeneration) return
      const known = loadedMetadata ?? conversations.value.find((c) => c.id === conversationId)
        ?? archivedConversations.value.find((c) => c.id === conversationId)
      currentConversation.value = {
        ...known,
        id: conversationId,
        project_id: known?.project_id ?? snapshotProjectId,
        project_name: known?.project_name ?? '',
        project_archived_at: known?.project_archived_at ?? null,
        title: known?.title || 'Conversation',
        created_at: known?.created_at ?? '',
        updated_at: known?.updated_at ?? '',
        archived_at: known?.archived_at ?? null,
      }
      conversationMetadataReady.value = Boolean(loadedMetadata)
      messages.value = res.data as unknown as ChatMessage[]

      // If there's an active run for this conversation, subscribe to events.
      // A queued message with no active run also needs the stream: promotion
      // may happen after the read, and its own terminal event ends the wait.
      const card = runCards.value.get(conversationId)
      // A durable WAIT holds the conversation's slot too: the API's ACTIVE_RUN_STATUSES
      // (apps/api/src/openship/runs/models.py:29-37) name waiting_connector,
      // waiting_plan, waiting_input and waiting_config, and a card showing one
      // of those is still executing — its next event ends the wait, so the
      // stream must resume. 'paused' is this store's own word for run.paused.
      if ((card && ['queued', 'running', 'paused', 'waiting_connector', 'waiting_plan', 'waiting_input', 'waiting_config'].includes(card.status)) || hasQueuedInbox(conversationId)) {
        const cursor = cursors.value.get(conversationId) ?? -1
        // Subscribe in background (don't block loadConversation)
        subscribeToEvents(conversationId, cursor, (event) => {
          handleConversationEvent(conversationId, event)
        }).catch((e) => console.warn('Event subscription failed', e))
      }
    } catch (err: unknown) {
      if (loadGeneration !== conversationLoadGeneration) return
      if (currentConversation.value?.id !== conversationId) {
        conversationMetadataReady.value = priorMetadataReady
      }
      const axiosErr = err as { response?: { data?: { detail?: string } } }
      error.value =
        axiosErr.response?.data?.detail ?? 'Failed to load conversation'
    }
  }

  function handleConversationEvent(
    conversationId: string,
    event: DurableEvent,
    fallbackRunId = '',
  ): void {
    processDurableEvent(event)
    const currentCursor = cursors.value.get(conversationId) ?? -1
    if (event.sequence > currentCursor) {
      cursors.value.set(conversationId, event.sequence)
    }
    if (
      event.type === 'run.succeeded' ||
      event.type === 'run.failed' ||
      event.type === 'run_cancelled'
    ) {
      void hydrateRunCard(conversationId, event.run_id ?? fallbackRunId)
      void api
        .get(`/conversations/${conversationId}/messages`)
        .then((res) => {
          if (currentConversation.value?.id === conversationId) {
            messages.value = res.data as unknown as ChatMessage[]
          }
        })
        .catch((e) => console.error('Failed to reload messages', e))
    }
  }

  function resumeConversationStream(conversationId: string, runId?: string | null): void {
    const card = runCards.value.get(conversationId)
    if (card && (!runId || card.run_id === runId)) {
      card.status = 'queued'
      card.ended_at = null
      runCards.value.set(conversationId, card)
    }
    if (inboxStreams.has(conversationId)) return
    inboxStreams.add(conversationId)
    isStreaming.value = true
    const cursor = cursors.value.get(conversationId) ?? -1
    void subscribeToEvents(conversationId, cursor, (event) => {
      handleConversationEvent(conversationId, event, runId ?? '')
    })
      .catch((e) => console.warn('Event subscription failed', e))
      .finally(() => {
        inboxStreams.delete(conversationId)
        if (currentConversation.value?.id === conversationId) {
          isStreaming.value = false
        }
      })
  }

  // 19D fix 2 (Important 1): freshness AUTHORITY is the authenticated READ,
  // not the operation's persisted timestamp. `verified` on a report is projected
  // from the TASK record (`TaskRecord.verified_steps_json`, projections.py:364-368)
  // and verification bumps the TASK timestamp (v6_state.py:108-116) — the
  // operation's `updated_at` can stay unchanged while verification advances.
  // So the fold tracks (a) the highest durable sequence it has SEEN (events,
  // snapshot folds) and (b) per operation, an ATTESTED cursor: the sequence
  // the authenticated READ itself stated it covered (19D fix 3 — never a
  // merge-time "highest seen so far"). An outcome envelope whose sequence is
  // at or below that READ marker is older than the read's evidence and never
  // overwrites it — even when the operation timestamp never moved.
  const seenV6Sequence = ref<Map<string, number>>(new Map())
  const outcomeReadSequence = ref<Map<string, Map<string, number>>>(new Map())
  // 19D fix 4 (Important 2): durable sequences of outcome envelopes folded into
  // a lane WHILE an authenticated read for that lane was in flight — per
  // conversation and lane. When the read lands, an envelope NEWER than the
  // read's start boundary outranks it: the older response is never installed
  // over the fresher envelope authority.
  const reconciledLaneEnvelopes = ref<Map<string, Map<string, number>>>(new Map())
  // 19D fix 4 (Important 1): lanes whose CURRENT report came from a read that
  // states NO coverage cursor (operation-page/run/submission reads state none —
  // only snapshot responses attest their own sequence). An outcome envelope is
  // NEVER allowed to overwrite such a report by sequence inference: "above the
  // read-start lower bound" is not server evidence that the read excluded the
  // envelope (its commit may precede the read while delivery lags). Ambiguous
  // envelopes resolve AT THE SERVER: one bounded authenticated re-read per lane
  // per burst (R1); if no re-read runs, the read's report is PRESERVED.
  const unattestedReadReports = ref<Set<string>>(new Set())
  // Bounded re-reads already scheduled: at most ONE per lane while in flight
  // (per burst), so a hostile envelope stream can never storm the door.
  const laneRefreshPending = ref<Set<string>>(new Set())
  // 19D fix 5 (Important 2): ambiguous lane work COUNTED per lane (every
  // envelope that needed a settling server read — even while one is pending)
  // and the lanes whose settling read never REACHED the lane, failed, or
  // received another ambiguous envelope DURING its flight. RETAINED, never
  // discarded: a later burst retries the work.
  const laneRefreshDebt = ref<Map<string, number>>(new Map())
  const laneWorkUnresolved = ref<Set<string>>(new Set())
  // 19H (19D residual A): where the NEXT bounded settling burst continues —
  // the cursor of the first page the current burst never re-fetched. Retained
  // only while the lane's work is unresolved, so pagination never restarts
  // a settled read at page one and page four+ stays reachable across bursts.
  const laneRefreshCursor = ref<Map<string, string>>(new Map())
  // 19D fix 5 (Important 4): the AFFECTED task ids per conversation — rehydration
  // coalesces per CONVERSATION, but pending-refresh/coverage state is PER TASK:
  // every task whose qualifying event joined the burst gets its own indicator
  // on exhaustion, not just the burst's first caller.
  const v6AffectedTasks = ref<Map<string, Set<string>>>(new Map())
  // Retry identity: the retry CONTROL names a task; the door needs its
  // conversation (recorded where the task events fold).
  const v6TaskConversation = ref<Map<string, string>>(new Map())
  // 19D fix 4 (Important 3): conversations whose bounded coalescing burst ended
  // with the highest REQUESTED moment still beyond the attested cursor. Those
  // moments are NEVER marked covered: a pending retry re-arms the authenticated
  // read on the NEXT qualifying event, even when its sequence is <= the last
  // attested cursor. Bounded per conversation (one retry pending at a time).
  const v6RetryPending = ref<Set<string>>(new Set())

  function noteDurableSequence(conversationId: string, sequence: number): void {
    const current = seenV6Sequence.value.get(conversationId) ?? -1
    if (sequence <= current) return
    const next = new Map(seenV6Sequence.value)
    next.set(conversationId, sequence)
    seenV6Sequence.value = next
  }

  function noteOperationReadLane(
    conversationId: string,
    operationId: string,
    attestedCursor: number,
  ): void {
    // 19D fix 3+4: the marker is a SERVER-ATTESTED cursor — the sequence the
    // reading RESPONSE itself states it covered: a snapshot response's own
    // `sequence` (a PRUNED, event-free snapshot still attests its moment).
    // 19D fix 4 (Important 1): reads that state NO coverage cursor (operation-
    // page, run, submission) pass null and stamp NOTHING — their reports are
    // then protected by PRESERVING read authority (or resolved at the server
    // with a bounded re-read), never by sequence inference. Markers only
    // raise: a read attesting less than a prior read never un-protects a lane.
    if (attestedCursor < 0) return
    const byLane = outcomeReadSequence.value.get(conversationId) ?? new Map()
    if (attestedCursor <= (byLane.get(operationId) ?? -1)) return
    const bySequence = new Map(byLane)
    bySequence.set(operationId, attestedCursor)
    outcomeReadSequence.value = new Map(outcomeReadSequence.value).set(conversationId, bySequence)
  }

  // `attestedCursor` is the SERVER-ATTESTED coverage cursor this response
  // states (a snapshot's own `sequence`; fix 4: reads stating NO cursor pass
  // null and stamp no lane marker). `readStartBoundary` is the durable
  // watermark at the read's START — used ONLY as the reconciliation boundary
  // for envelopes folded DURING this read's flight (never as a coverage
  // claim).
  // Returns the operation ids THIS call actually installed (the settling
  // refresh uses that to prove it reached the affected lane; other callers
  // ignore it).
  function mergeToolOperations(
    conversationId: string,
    operations: ToolOperationSummary[],
    attestedCursor: number | null = null,
    readStartBoundary: number | null = null,
  ): string[] {
    const installed: string[] = []
    if (!operations.length) return installed
    const nextById = toolOperationsByConversation.value.get(conversationId) ?? new Map()
    for (const operation of operations) {
      const current = nextById.get(operation.id)
      const incomingTime = operation.updated_at ? Date.parse(operation.updated_at) : Number.NaN
      const currentTime = current?.updated_at ? Date.parse(current.updated_at) : Number.NaN
      // An older response can finish after a live event-triggered read. Keep
      // the most recently persisted projection for the same operation ID.
      if (
        current &&
        Number.isFinite(currentTime) &&
        (!Number.isFinite(incomingTime) || incomingTime < currentTime)
      ) continue
      // 19D fix 5 (Important 3): the read-start boundary is only what the
      // BROWSER had seen — an envelope ABOVE it does NOT prove the envelope
      // outranks the response (its commit may precede the server executing
      // the read while its delivery lagged): it is AMBIGUOUS, not authority.
      // Install the read when it is SERVER-ATTESTED (a snapshot fold, whose
      // own sequence states coverage) or when nothing folded during its
      // flight sits above the boundary. An UNATTESTED page read colliding
      // with such an envelope RESOLVES AT THE SERVER: neither side wins
      // silently — the bounded settling re-read (starting at/after BOTH)
      // decides, and the current lane authority stays until it lands.
      const foldedDuringFlight = reconciledLaneEnvelopes.value.get(conversationId)?.get(operation.id)
      const ambiguousCollision =
        readStartBoundary !== null &&
        foldedDuringFlight !== undefined &&
        foldedDuringFlight > readStartBoundary
      // 19H (19D residual B): an ATTESTED snapshot fold attests THROUGH its own
      // cursor only — an envelope above that coverage is not outranked by the
      // read. The ambiguity is therefore decided against the envelope for BOTH
      // unattested and ATTESTED folds: unattested collisions settle at the
      // server as before, ATTESTED ones whose cursor does not reach the
      // envelope PRESERVE the newer folded outcome and leave OBSERVABLE,
      // retryable debt; an attested fold whose cursor DOES cover the envelope
      // installs (its coverage includes the envelope's moment).
      if (ambiguousCollision) {
        const attestedCoversEnvelope =
          attestedCursor !== null && foldedDuringFlight !== undefined && foldedDuringFlight <= attestedCursor
        if (!attestedCoversEnvelope) {
          const ambiguousLaneKey = `${conversationId}|${operation.id}`
          laneRefreshDebt.value.set(
            ambiguousLaneKey,
            (laneRefreshDebt.value.get(ambiguousLaneKey) ?? 0) + 1,
          )
          if (attestedCursor === null) {
            scheduleLaneRefresh(conversationId, operation.id, operation.run_id)
          } else {
            laneWorkUnresolved.value.add(ambiguousLaneKey)
          }
          continue
        }
      }
      nextById.set(operation.id, operation)
      const laneKey = `${conversationId}|${operation.id}`
      if (operation.python_report) {
        // Read authority: a report landing from a read that states NO coverage
        // must never be overwritten by sequence inference later (fix 4,
        // Important 1). An ATTESTED snapshot fold keeps the marker authority
        // instead.
        if (attestedCursor === null) unattestedReadReports.value.add(laneKey)
        else unattestedReadReports.value.delete(laneKey)
      }
      // 19D fix 3: lanes landing from THIS response attest the cursor the
      // caller threaded in — the snapshot's own `sequence` only, post fix 4.
      if (operation.python_report && attestedCursor !== null) {
        noteOperationReadLane(conversationId, operation.id, attestedCursor)
      }
      installed.push(operation.id)
    }
    toolOperationsByConversation.value.set(conversationId, nextById)
    return installed
  }

  // 19D fix 4 (Important 1): an outcome envelope that would overwrite a report
  // from a NON-ATTESTED read resolves AT THE SERVER, not by local arithmetic:
  // the envelope's commit precedes its delivery, and this re-read STARTS at or
  // after the delivery, so the response the maintained operation-projection
  // door lands settles the winner. BOUNDED: at most one re-read per lane while
  // one is in flight (per burst); if no re-read happens, the read is preserved.
  function scheduleLaneRefresh(
    conversationId: string,
    operationId: string,
    runId: string,
  ): void {
    if (!runId) return
    const laneKey = `${conversationId}|${operationId}`
    // A second ambiguous event while a settling read is IN FLIGHT: its work is
    // RETAINED by the caller's debt count (never discarded) — this read will
    // not be asked to settle it, a later one will.
    if (laneRefreshPending.value.has(laneKey)) return
    laneRefreshPending.value.add(laneKey)
    const boundary = seenV6Sequence.value.get(conversationId) ?? -1
    const debtAtStart = laneRefreshDebt.value.get(laneKey) ?? 0
    // 19H (19D residual A): a RETAINED burst resumes where the previous burst
    // left off — the bounded pagination continues from the retained cursor
    // instead of restarting every burst at page one.
    const startCursor = laneRefreshCursor.value.get(laneKey)
    void (async () => {
      let settled = false
      // 19H fix 1 (N4): a RESUMED burst keeps its retained cursor while a
      // request fails — only a settled or exhausted read retires it, so a
      // second retry still resumes at the retained page, never page one.
      let pendingNextCursor: string | null = startCursor === undefined ? null : startCursor
      try {
        // 19D fix 5 (Important 2): follow the MAINTAINED pagination path
        // (`getOperations(runId)` + `data.next_cursor`, then `{ cursor }`)
        // so the settling read actually REACHES a lane on a later page.
        // BOUNDED: at most 3 pages per settling read (stated in test evidence).
        let response = startCursor === undefined
          ? await runsApi.getOperations(runId)
          : await runsApi.getOperations(runId, { cursor: startCursor })
        if (mergeToolOperations(conversationId, response.data.items, null, boundary).includes(operationId)) {
          settled = true
        }
        let pages = 1
        let nextCursor = response.data.next_cursor
        pendingNextCursor = nextCursor
        while (nextCursor && pages < 3) {
          response = await runsApi.getOperations(runId, { cursor: nextCursor })
          if (mergeToolOperations(conversationId, response.data.items, null, boundary).includes(operationId)) {
            settled = true
          }
          nextCursor = response.data.next_cursor
          pendingNextCursor = nextCursor
          pages += 1
        }
      } catch (err: unknown) {
        console.warn('Bounded lane refresh read failed', err)
      } finally {
        laneRefreshPending.value.delete(laneKey)
        // 19H: the unresolved burst keeps the cursor of the FIRST page it never
        // fetched, so the next bounded burst resumes there (page four+ reachable
        // across bursts); a settled or exhausted read holds no cursor.
        if (settled) laneRefreshCursor.value.delete(laneKey)
        else if (pendingNextCursor) laneRefreshCursor.value.set(laneKey, pendingNextCursor)
        else laneRefreshCursor.value.delete(laneKey)
        // RETAIN, never discard: the lane was never reached, the read failed,
        // or ANOTHER ambiguous envelope arrived DURING this flight (its commit
        // may postdate this read's capture — only a read starting at/after
        // ITS delivery settles it). A later burst retries the retained work.
        const debtNow = laneRefreshDebt.value.get(laneKey) ?? 0
        if (!settled || debtNow > debtAtStart) laneWorkUnresolved.value.add(laneKey)
        else laneWorkUnresolved.value.delete(laneKey)
      }
    })()
  }

  // 19D (P15 parity): fold one schema-2 `python.operation_outcome` envelope
  // into the operation lane. The envelope carries the SAME PythonReportSummaryV2
  // the operation-page reload projects (execution/projections.py:230, whose
  // validator keeps the exit WORD and its completion CERTAINTY in agreement),
  // so the event fold lands the lane field-for-field equal to a reload. The
  // envelope names its OWN operation and the lane lands ONLY on an operation
  // the read already hydrated — an event never mints one, and an envelope
  // naming nothing claims nothing.
  // 19D fix 1 (finding 2): the fold is FRESHNESS-BOUNDED. A delayed or replayed
  // outcome emitted BEFORE a later verification must not revert a newer read —
  // so the lane lands only (a) after the last event that set it (strict
  // sequence order, the same fold rule every other lane uses), (b) never over
  // a lane an authenticated read populated at or after the envelope's sequence
  // — only SERVER-ATTESTED read markers (snapshot `sequence`, fix 4) refuse,
  // reads stating no coverage PRESERVE by authority, not arithmetic (19D fix 2:
  // operation `updated_at` does NOT track verification, projected from the task
  // record) — and (c) as a belt beyond the marker, never over a lane whose own
  // persisted timestamp is at or after the event's moment (no invented
  // freshness field).
  const outcomeLaneSequence = ref<Map<string, Map<string, number>>>(new Map())

  function foldPythonOutcomeLane(
    conversationId: string,
    event: DurableEvent,
    lane: PythonReportSummaryV2 | null,
  ): void {
    if (!lane || !lane.operation_id) return
    const byId = toolOperationsByConversation.value.get(conversationId)
    if (!byId) return
    const known = byId.get(lane.operation_id)
    if (!known) return
    const bySequence = outcomeLaneSequence.value.get(conversationId) ?? new Map()
    const appliedAt = bySequence.get(lane.operation_id) ?? -1
    if (event.sequence <= appliedAt) return
    // (b) SERVER-ATTESTED READ authority ONLY (fix 4: only snapshot folds
    // stamp — a read that states no coverage cursor protects nothing by
    // inference). An envelope at or below the attested moment is older
    // evidence — it never downgrades a verified report, EVEN when the
    // operation timestamp stayed unchanged while the TASK verification grew.
    const readMarker = outcomeReadSequence.value.get(conversationId)?.get(lane.operation_id) ?? -1
    if (event.sequence <= readMarker) return
    // (c) 19D fix 5 (Important 1): reconciliation runs BEFORE the operation-
    // `updated_at` belt. An operation timestamp NEVER attests task-derived
    // state (verification projects from the TASK record, projections.py:364-
    // 368), so it must not decide an ambiguous case: an envelope that could
    // settle a NON-ATTESTED read (or one whose settling read never finished)
    // always reaches the bounded server re-read / RETAINED work — never a
    // silent return. PRESERVE the read, resolve AT THE SERVER; the settling
    // read pages to the lane (R2) and its debt count retains mid-flight work.
    const laneKey = `${conversationId}|${lane.operation_id}`
    if (known.python_report && (
      unattestedReadReports.value.has(laneKey) || laneWorkUnresolved.value.has(laneKey)
    )) {
      laneRefreshDebt.value.set(laneKey, (laneRefreshDebt.value.get(laneKey) ?? 0) + 1)
      scheduleLaneRefresh(conversationId, lane.operation_id, known.run_id)
      return
    }
    const eventAt = Date.parse(event.created_at)
    const readAt = known.updated_at ? Date.parse(known.updated_at) : Number.NaN
    if (known.python_report && Number.isFinite(eventAt) && Number.isFinite(readAt) && readAt >= eventAt) return
    byId.set(lane.operation_id, { ...known, python_report: lane })
    unattestedReadReports.value.delete(laneKey)
    bySequence.set(lane.operation_id, event.sequence)
    outcomeLaneSequence.value = new Map(outcomeLaneSequence.value).set(conversationId, bySequence)
    // 19D fix 4 (Important 2): record the applied envelope's durable moment so
    // an authenticated read that lands LATER can reconcile against it.
    const byEnvelope = reconciledLaneEnvelopes.value.get(conversationId) ?? new Map()
    byEnvelope.set(lane.operation_id, event.sequence)
    reconciledLaneEnvelopes.value = new Map(reconciledLaneEnvelopes.value).set(conversationId, byEnvelope)
  }

  async function hydrateOperationContinuation(
    conversationId: string,
    runId: string,
    cursor: string | null,
  ): Promise<void> {
    let nextCursor = cursor
    // 19D fix 4 (Important 1): operation-page reads state NO coverage cursor,
    // so they stamp NO read marker (null). The watermark at the read's START
    // (captured synchronously before the await) is kept ONLY as the
    // reconciliation boundary: envelopes folded DURING this read's flight
    // outrank the delayed response when it lands (fix 4, Important 2).
    const readStart = seenV6Sequence.value.get(conversationId) ?? -1
    try {
      while (nextCursor) {
        const response = await runsApi.getOperations(runId, { cursor: nextCursor })
        mergeToolOperations(conversationId, response.data.items, null, readStart)
        const card = runCards.value.get(conversationId)
        if (card?.run_id === runId) {
          card.operations = [...(card.operations ?? []), ...response.data.items]
          card.operations_next_cursor = response.data.next_cursor
          runCards.value.set(conversationId, card)
        }
        nextCursor = response.data.next_cursor
      }
    } catch (err) {
      console.warn('Failed to continue tool operation history', err)
    }
  }

  // --- Durable inbox fold ----------------------------------------------------
  //
  // One message becomes one entry keyed by its server message ID. The status
  // is whatever the server last said; a queued message stays visible until it
  // is promoted behind the active run or fails to be admitted.

  function inboxStatus(value: unknown): InboxMessageSummary['status'] {
    return value === 'attached' || value === 'promoted' || value === 'failed' || value === 'awaiting' || value === 'queued'
      ? value
      : 'awaiting'
  }

  function inboxDisposition(
    value: unknown,
    previous?: InboxMessageSummary,
  ): InboxMessageSummary['disposition'] {
    if (value === 'clarification') return 'clarification'
    if (value === 'queued') return 'queued'
    if (value === null) return null
    return previous?.disposition ?? null
  }

  function writeInbox(
    conversationId: string,
    entries: Map<string, InboxMessageSummary>,
    sequences: Map<string, number>,
  ): void {
    const inbox = new Map(inboxMessages.value)
    inbox.set(conversationId, entries)
    inboxMessages.value = inbox
    const seen = new Map(inboxEventSequences.value)
    seen.set(conversationId, sequences)
    inboxEventSequences.value = seen
  }

  function applyInboxEvent(event: DurableEvent): void {
    const payload = event.payload
    const messageId = String(payload.message_id ?? '')
    if (!messageId) return
    const conversationId = event.conversation_id
    const entries = new Map(inboxMessages.value.get(conversationId) ?? [])
    const sequences = new Map(inboxEventSequences.value.get(conversationId) ?? [])
    // Older or duplicate sequences never rewind a message's state.
    if (event.sequence <= (sequences.get(messageId) ?? -1)) return
    const previous = entries.get(messageId)
    const status = inboxStatus(payload.status)
    const runId =
      payload.run_id === undefined || payload.run_id === null
        ? previous?.run_id ?? null
        : String(payload.run_id)
    const requestId =
      payload.request_id === undefined || payload.request_id === null
        ? previous?.request_id ?? null
        : String(payload.request_id)
    const errorCode =
      status === 'failed'
        ? String(payload.reason ?? payload.error_code ?? previous?.error_code ?? 'admission_failed')
        : null
    entries.set(messageId, {
      message_id: messageId,
      disposition: inboxDisposition(payload.disposition, previous),
      status,
      run_id: runId,
      request_id: requestId,
      // The admission sequence is stable; a status change moves only the
      // event watermark, not where the message sits in the queue.
      sequence: previous?.sequence ?? event.sequence,
      error_code: errorCode,
    })
    sequences.set(messageId, event.sequence)
    writeInbox(conversationId, entries, sequences)
  }

  function applySnapshotInbox(
    conversationId: string,
    inbox: InboxMessageSummary[] | undefined,
    sequence: number,
  ): void {
    if (inbox === undefined) return
    const entries = new Map<string, InboxMessageSummary>()
    const sequences = new Map<string, number>()
    for (const entry of inbox) {
      entries.set(entry.message_id, { ...entry })
      // The snapshot is authoritative through its own committed sequence, so
      // an older replayed event cannot overwrite it.
      sequences.set(entry.message_id, sequence)
    }
    writeInbox(conversationId, entries, sequences)
  }

  function inboxFor(conversationId: string): InboxMessageSummary[] {
    return [...(inboxMessages.value.get(conversationId)?.values() ?? [])].sort(
      (left, right) => left.sequence - right.sequence,
    )
  }

  // --- Planning v2 surfaces (store-level fold, 17B2) -----------------------
  //
  // The conversation snapshot response carries the session card and the v6
  // task summaries keyed by TASK id (the two nullable keys
  // events/schemas.py:334-335 gained — no new HTTP surface). They fold into
  // store state the task-grouped timeline can order and label, and NEVER
  // into the audit-card pipeline: constituent run cards (runSummaryCard
  // sites) stay their own entries with their own run identity; the task-
  // lane linkage is metadata 17B3 renders grouping from.

  function sessionCardFor(conversationId: string): SessionSummaryV1 | null {
    return sessionCards.value.get(conversationId)?.session ?? null
  }

  function writeLaneLinkage(conversationId: string, runId: string, taskId: string): void {
    // Linkage only when both durable ids are NAMED — an absent id claims
    // nothing, and nothing here guesses an association.
    if (!runId || !taskId) return
    const lanes = new Map(laneTaskIds.value)
    const next = new Map(lanes.get(conversationId) ?? [])
    next.set(runId, taskId)
    lanes.set(conversationId, next)
    laneTaskIds.value = lanes
  }

  function taskLaneFor(conversationId: string, runId: string | null): string | null {
    if (!runId) return null
    return laneTaskIds.value.get(conversationId)?.get(runId) ?? null
  }

  // The snapshot's own v6 reads, folded AFTER the events replayed above —
  // exactly how the schema-1 task fold lands after the events (chat.ts
  // :336-340), so a pruned history still reconstructs the cards (P7) and
  // the snapshot stays authoritative over the fold.
  function foldSnapshotV2Surfaces(conversationId: string, snapshot: Snapshot): void {
    // The snapshot's own moment joins the durable watermark (19D fix 2).
    noteDurableSequence(conversationId, snapshot.sequence)
    for (const [taskId, summary] of Object.entries(snapshot.task_summaries ?? {})) {
      // 19D fix 2 (Important 4): the run→task linkage is written ONLY for a
      // summary the SAME accepted-cursor boundary accepted (taskProgress
      // rejects an older cursor BEFORE mutating the card): a rejected older
      // async response must not change grouping or RunCard association.
      if (!useTaskProgressStore().handleSnapshotTaskV2(summary, snapshot.sequence)) continue
      // Summary-key derivation: the read names its task; the summary names
      // its own run lineage — durable ids, never run-guesswork.
      writeLaneLinkage(conversationId, summary.current_run_id, taskId)
      writeLaneLinkage(conversationId, summary.origin_run_id, taskId)
    }
    // 19D: the decision bindings hydrate ONLY from THIS authenticated read —
    // an event that names a pending id claims no binding, so nothing here
    // guesses a session identity. The bindings are keyed by the SAME task ids
    // the read above authorized: a binding for a task this snapshot does not
    // name lands on no card and claims nothing.
    for (const binding of Object.values(snapshot.task_decisions ?? {})) {
      useTaskProgressStore().handleSnapshotTaskDecisionV2(binding, snapshot.sequence)
    }
    // session: null ⇒ NO session card: the entry stays absent (a legacy
    // conversation reads both new keys NULL/empty, P5).
    applySessionCard(conversationId, snapshot.session ?? null, snapshot.sequence)
  }

  function applySessionCard(conversationId: string, session: SessionSummaryV1 | null, sequence: number): void {
    const next = new Map(sessionCards.value)
    const current = next.get(conversationId)
    // Older or duplicate sequences never rewind the card (same fold rule
    // as the rest of the lane): a reconnect replaying an old session row
    // must not roll the status WORD back.
    if (current && sequence <= current.sequence) return
    next.set(conversationId, { session, sequence })
    sessionCards.value = next
    // The session names the run and task it holds — the timeline entry for
    // that run gets the task linkage from those NAMED ids.
    if (session) writeLaneLinkage(conversationId, session.run_id ?? '', session.task_id ?? '')
  }

  function linkTaskLaneFromPayload(conversationId: string, event: DurableEvent): void {
    // Derivation from the payload's NAMED ids only: the envelope's
    // projection and the event row carry the durable identities.
    const task = event.payload.task as TaskSummaryV2 | undefined
    if (!task || !task.task_id) return
    writeLaneLinkage(conversationId, event.run_id ?? '', task.task_id)
    writeLaneLinkage(conversationId, task.current_run_id, task.task_id)
    writeLaneLinkage(conversationId, task.origin_run_id, task.task_id)
  }

  function hasQueuedInbox(conversationId: string): boolean {
    return inboxFor(conversationId).some(
      (entry) => entry.status === 'awaiting' || entry.status === 'queued',
    )
  }

  function hasOpenClarification(conversationId: string): boolean {
    return inboxFor(conversationId).some(
      (entry) => entry.disposition === 'clarification' && entry.status === 'attached',
    )
  }

  // 19D fix 1 (finding 1): the event fold alone can strand the UI. A schema-2
  // task envelope states WHAT waits (`task.pending_decision_id` in the
  // maintained payload) but carries no session identity, so the binding — the
  // fields a command must name — only crosses the boundary through the
  // MAINTAINED authenticated snapshot read (`runsApi.getSnapshot`, the same
  // door the initial load and the stream-recovery path already use). This
  // rehydration fabricates nothing: no parallel fetch, no invented authority,
  // and the fold stays exactly the shared `foldSnapshotV2Surfaces` (P7/P8: the
  // authenticated read over the event fold, never the reverse). Bounded per
  // conversation by the sequence we last rehydrated at, so a replayed history
  // never storms the door; a failed read leaves the fold as it was (the card
  // keeps its durable word and simply stays unbound until a later read).
  const v6RehydratedAt = ref<Map<string, number>>(new Map())
  // 19D fix 2 (Important 3): a SYNCHRONOUS in-flight marker, set BEFORE the
  // fetch starts and cleared when the response folds — so a burst of
  // qualifying events (including the retained events replayed during initial
  // load, which all land before any response resolves) starts exactly ONE
  // snapshot fetch per conversation, not one per event.
  const v6RehydrateInFlight = ref<Set<string>>(new Set())
  // 19D fix 3 (Important 2): coalescing must NOT drop the refresh a later
  // event needs: the highest REQUESTED sequence per conversation is tracked
  // even while siblings coalesce, and after a fold the rehydration follows
  // up (bounded) while its attested cursor trails the requested moment.
  const v6RequestedThrough = ref<Map<string, number>>(new Map())

  function noteV6RequestedThrough(conversationId: string, sequence: number): void {
    const current = v6RequestedThrough.value.get(conversationId) ?? -1
    if (sequence <= current) return
    const next = new Map(v6RequestedThrough.value)
    next.set(conversationId, sequence)
    v6RequestedThrough.value = next
  }

  async function rehydrateV6FromSnapshot(
    conversationId: string,
    eventSequence: number,
    taskId: string,
  ): Promise<void> {
    // The REQUEST is recorded before the coalescing guard: a coalesced
    // sibling still states what the eventual fold must cover. 19D fix 5
    // (Important 4): so does its TASK — rehydration coalesces per conversation
    // but pending-refresh/coverage state is PER AFFECTED TASK, so every task
    // whose qualifying event joined the burst gets its own indicator, not
    // just the burst's first caller.
    noteV6RequestedThrough(conversationId, eventSequence)
    if (taskId) {
      const affectedById = new Map(v6AffectedTasks.value)
      const affected = new Set(affectedById.get(conversationId) ?? new Set<string>())
      affected.add(taskId)
      affectedById.set(conversationId, affected)
      v6AffectedTasks.value = affectedById
    }
    // Coalescing guard (runs synchronously up to the fetch await): while a
    // rehydration for this conversation is in flight, qualifying siblings
    // start no further fetch — the ONE in-flight read plus the bounded
    // follow-up below will carry their state.
    if (v6RehydrateInFlight.value.has(conversationId)) return
    v6RehydrateInFlight.value.add(conversationId)
    try {
      let attested = -1
      let snapRes = await runsApi.getSnapshot(conversationId)
      let snap = snapRes.data as unknown as Snapshot
      // 19D fix 3: the watermark advances by the ATTESTED cursor the
      // response states (its own sequence), not the event that requested it.
      attested = snap.sequence
      foldSnapshotV2Surfaces(conversationId, snap)
      // 19D fix 3 (Important 2): a coalesced burst may need MORE than the
      // first response covers — the server may have captured sequence 20
      // while event 21 arrived mid-flight. While the attested cursor trails
      // the highest requested moment, refetch — BOUNDED: at most 2 follow-
      // ups per in-flight owner, so a hostile stream can never storm.
      for (let followUps = 0; followUps < 2; followUps++) {
        const requested = v6RequestedThrough.value.get(conversationId) ?? -1
        if (attested >= requested) break
        snapRes = await runsApi.getSnapshot(conversationId)
        snap = snapRes.data as unknown as Snapshot
        if (snap.sequence > attested) attested = snap.sequence
        foldSnapshotV2Surfaces(conversationId, snap)
      }
      if (attested >= 0) v6RehydratedAt.value.set(conversationId, attested)
      // 19D fix 4 (Important 3): BOUND EXHAUSTION. If the highest requested
      // moment STILL trails the attested cursor, the covered range says
      // nothing about it — those moments are NEVER marked covered. Record a
      // PENDING RETRY so the next qualifying event re-arms the read (even at
      // a sequence <= the last attested), and surface a retryable UI state on
      // the v6 card (card-state display ONLY — no new authority field, no
      // payload) so the UI is never silently stuck. Fetches stay bounded.
      const requested = v6RequestedThrough.value.get(conversationId) ?? -1
      // 19D fix 5 (Important 4): PER AFFECTED TASK. Exhaustion marks EVERY
      // task whose event joined this burst (each gets its own retryable
      // indicator), and coverage clears every one of them.
      const affectedTasks = v6AffectedTasks.value.get(conversationId) ?? new Set<string>()
      if (attested < requested) {
        v6RetryPending.value.add(conversationId)
        for (const affectedTask of affectedTasks) {
          useTaskProgressStore().markV6PendingRefresh(affectedTask, true)
        }
      } else {
        v6RetryPending.value.delete(conversationId)
        for (const affectedTask of affectedTasks) {
          useTaskProgressStore().markV6PendingRefresh(affectedTask, false)
        }
        // 19H (19D residual C): COVERAGE RETIRES the affected ids — they were
        // just cleared, and keeping them would let a LATER unrelated exhausted
        // burst re-mark already-covered tasks decisionPendingRefresh. The map
        // identity refresh follows the same pattern the marking side uses.
        const retiredById = new Map(v6AffectedTasks.value)
        retiredById.set(conversationId, new Set<string>())
        v6AffectedTasks.value = retiredById
      }
    } catch (err: unknown) {
      // A failed read advances NO watermark (the fold stays as it was); a
      // later qualifying event gets its own shot. 19D fix 4: the failed burst
      // ALSO leaves its requested moment uncovered — re-arm a pending retry
      // (bounded: still one attempt per burst) and surface the retry state
      // for EVERY affected task (fix 5).
      v6RetryPending.value.add(conversationId)
      for (const affectedTask of (v6AffectedTasks.value.get(conversationId) ?? new Set<string>())) {
        useTaskProgressStore().markV6PendingRefresh(affectedTask, true)
      }
      console.warn(`Authenticated v6 rehydration for ${conversationId} failed`, err)
    }
    // The marker clears once the response(s) are consumed (folded or failed):
    // a later burst may try again; only attested folds advance the bounded
    // watermark.
    v6RehydrateInFlight.value.delete(conversationId)
  }

  // 19D fix 5 (Important 4): the bounded retry CONTROL's door. Enabled ONLY
  // while the named task carries the pending-refresh card state (display state,
  // not authority) — a user waiting on an uncovered request has a reliable
  // re-arm that does NOT depend on another durable event arriving. BOUNDED: at
  // most ONE authenticated re-fetch burst per click (the flag is cleared on
  // coverage; while a burst is in flight the coalescing guard no-ops further
  // clicks), through the MAINTAINED authenticated snapshot door.
  // 19H (19D residual A): retained outcome-lane settling debt is OBSERVABLE —
  // the unresolved lane keys (conversation|operation), a copy the UI, retries
  // and test evidence can all read. Display/evidence only: no new authority.
  function unresolvedLaneRefresh(): Set<string> {
    return new Set(laneWorkUnresolved.value)
  }

  // 19H fix 4 (F2): DISPLAY/EVIDENCE copies of the bounded settling machinery's
  // OWN state — which lanes have a settling read IN FLIGHT (`laneRefreshPending`,
  // the state that makes a second ambiguous read REFUSE a second settling read)
  // and the per-lane debt counts `mergeToolOperations` records while reads
  // collide. Copies only: never consulted by any fold, door or retry decision —
  // no new authority, no payload field, no consent semantics.
  function laneSettlingPending(): Set<string> {
    return new Set(laneRefreshPending.value)
  }

  function laneSettlingDebtCounts(): Map<string, number> {
    return new Map(laneRefreshDebt.value)
  }

  // 19H fix 3 (R8, R9): DISPLAY-ONLY debt count ATTRIBUTED TO THE TASK. A
  // retained lane `convId|operationId` belongs to this task ONLY when the
  // MAINTAINED linkage (`laneTaskIds`: conversation → run → task, written from
  // task-event payloads and from snapshot folds via `writeLaneLinkage`) names
  // the lane's operation `run_id` for this task — an unlinked or differently-
  // linked lane is not this task's debt (R8). The task's conversations come
  // from that same linkage (plus the live-event map), so the display survives
  // a snapshot reload that carries no live task event (R9). Copy for the UI
  // and test evidence only: never consulted by any fold or door — no new
  // authority, no consent semantics, no payload field.
  function laneDebtForTask(taskId: string): number {
    const conversations = new Set<string>()
    for (const [conversationId, lanesByRun] of laneTaskIds.value) {
      for (const linkedTask of lanesByRun.values()) {
        if (linkedTask === taskId) {
          conversations.add(conversationId)
          break
        }
      }
    }
    const liveConversation = v6TaskConversation.value.get(taskId)
    if (liveConversation) conversations.add(liveConversation)
    let unresolvedCount = 0
    for (const conversationId of conversations) {
      const operationsById = toolOperationsByConversation.value.get(conversationId)
      for (const retainedKey of laneWorkUnresolved.value) {
        const separator = retainedKey.lastIndexOf('|')
        if (separator <= 0 || retainedKey.slice(0, separator) !== conversationId) continue
        const retainedOperation = retainedKey.slice(separator + 1)
        const runId = operationsById?.get(retainedOperation)?.run_id ?? null
        // Attribution ONLY through the maintained linkage: a retained lane
        // counts for this task when its operation's run is the task's run.
        if (taskLaneFor(conversationId, runId) === taskId) unresolvedCount += 1
      }
    }
    return unresolvedCount
  }

  // 19H (19D residual A): the retained work is also RETRYABLE — retrying an
  // operation lane re-arms the bounded settling read (resuming from any
  // retained cursor) ONLY for lanes actually recorded unresolved. A later
  // burst retries the retained work; nothing here fabricates a second outcome.
  async function retryLaneRefresh(operationId: string): Promise<void> {
    for (const retainedKey of laneWorkUnresolved.value) {
      const separator = retainedKey.lastIndexOf('|')
      if (separator <= 0) continue
      const retainedConversation = retainedKey.slice(0, separator)
      const retainedOperation = retainedKey.slice(separator + 1)
      if (retainedOperation !== operationId) continue
      const known = toolOperationsByConversation.value.get(retainedConversation)?.get(operationId)
      if (known) {
        scheduleLaneRefresh(retainedConversation, operationId, known.run_id)
      } else {
        // The operation is gone from the lane map: the retained debt has no
        // subject left to settle — retire it instead of looping on it.
        laneWorkUnresolved.value.delete(retainedKey)
      }
    }
  }

  async function retryV6Refresh(taskId: string): Promise<void> {
    const convId = v6TaskConversation.value.get(taskId)
    if (!convId) return
    const card = useTaskProgressStore().cardsV2.get(taskId)
    if (!card || card.decisionPendingRefresh !== true) return
    // RE-ARM: the task's latest durable moment is part of what the retry must
    // cover; then the maintained rehydration (fetches stay bounded per burst).
    noteV6RequestedThrough(convId, card.sequence)
    void rehydrateV6FromSnapshot(convId, card.sequence, taskId)
    // 19H fix 2 (R2): the same click also re-arms RETAINED outcome-lane
    // work for this conversation THROUGH the maintained lane door
    // (retryLaneRefresh) — one authority for "re-arm the lane", so the
    // mounted card control and the store-level retry cannot drift apart.
    for (const retainedKey of laneWorkUnresolved.value) {
      const separator = retainedKey.lastIndexOf('|')
      if (separator <= 0) continue
      if (retainedKey.slice(0, separator) !== convId) continue
      void retryLaneRefresh(retainedKey.slice(separator + 1))
    }
  }

  // Which schema-2 task events are "card-affecting": the two maintained names
  // the v6 fold acts on (19C's `V6_FOLDED_TASK_EVENTS` siblings) plus any
  // envelope that NAMES an open decision — that is the moment the UI would
  // otherwise strand, and the moment 19D must rehydrate.
  function v6EventNeedsRehydration(event: DurableEvent): boolean {
    const task = event.payload.task as TaskSummaryV2 | undefined
    if (!task) return false
    return Boolean(task.pending_decision_id) || event.type === 'task.continuation_requested'
  }

  function processDurableEvent(event: DurableEvent): void {
    // Deduplicate by event ID
    if (appliedEventIds.value.has(event.id)) {
      return
    }
    appliedEventIds.value.add(event.id)

    const convId = event.conversation_id
    // 19D fix 2 (Important 1): every durable event joins the watermark the
    // authenticated READ stamps — the read marker for a lane is "what the
    // fold had seen when the read populated it", the authority for refusing
    // an older outcome envelope.
    noteDurableSequence(convId, event.sequence)
    // Admission and queue transitions rebuild the durable inbox state. They
    // are not chat messages and never start, resume, or approve work.
    if (event.type === 'message.admitted' || event.type === 'message.assigned' || event.type === 'message.status_changed') {
      applyInboxEvent(event)
      return
    }
    // Task events fold into the task card, which owns plan, progress and the
    // open decision. They never become messages, and the card is a fold of
    // the same records the snapshot reports - not a second authority.
    // Schema-2 envelopes (payload discriminant ONLY, the legacy schema-1
    // branch below stays byte-untouched): session.updated folds into the
    // session card entry, task.* envelopes fold through the taskProgress
    // store's v6 sibling, and both gain their task_id LINKAGE from the ids
    // the payloads name.
    if (event.payload.schema_version === 2) {
      if (event.type === 'session.updated') {
        applySessionCard(convId, event.payload.session as SessionSummaryV1 | undefined ?? null, event.sequence)
        return
      }
      if (event.type === 'python.operation_outcome') {
        // 19D: the schema-2 outcome envelope lands the operation lane exactly
        // as the operation-page reload does (P15) — see foldPythonOutcomeLane.
        foldPythonOutcomeLane(convId, event, event.payload.operation as PythonReportSummaryV2 | null)
        return
      }
      if (event.type.startsWith('task.')) {
        linkTaskLaneFromPayload(convId, event)
        useTaskProgressStore().handleEvent(event)
        // 19D fix 1: an event that NAMES an open decision (or is one of the
        // maintained card-affecting v6 names) triggers the authenticated
        // rehydration above — never a binding invented from the envelope.
        // Retry identity: name the task's conversation where its events fold,
        // so the bounded retry CONTROL (which names a task) can reach the
        // conversation-keyed authenticated door.
        const v6TaskEvent = event.payload.task as TaskSummaryV2 | undefined
        if (v6TaskEvent?.task_id) v6TaskConversation.value.set(v6TaskEvent.task_id, convId)
        const last = v6RehydratedAt.value.get(convId)
        // 19D fix 4 (Important 3): a PENDING RETRY re-arms the authenticated
        // read for ANY qualifying event — even one at or below the last
        // attested cursor — so bounded exhaustion never strands the request.
        const retrying = v6RetryPending.value.has(convId)
        if (v6EventNeedsRehydration(event) && (retrying || last === undefined || event.sequence > last)) {
          void rehydrateV6FromSnapshot(convId, event.sequence, v6TaskEvent?.task_id ?? '')
        }
        return
      }
      // Any other schema-2 envelope is a claim-nothing no-op: the fold never
      // invents semantics for a name it does not maintain.
      return
    }
    if (event.type.startsWith('task.')) {
      useTaskProgressStore().handleEvent(event)
      return
    }
    // If no current conversation set, still process for run cards
    // but only add messages if the event is for the current conversation
    const isCurrent = currentConversation.value?.id === convId

    switch (event.type) {
      case 'turn_submitted': {
        // User message was submitted
        const payload = event.payload
        let content = (payload.content as string) || ''
        const clientId = payload.client_request_id as string | undefined

        // If content not in event, look up pending request by client_request_id
        if (!content && clientId) {
          const pending = pendingRequests.value.get(clientId)
          if (pending) {
            content = pending.payload.content
          }
        }

        // Try to find the optimistic temp message and update it
        if (clientId) {
          const tempMsg = messages.value.find(
            (m) => m.role === 'user' && m.id === `temp-${clientId}`,
          )
          if (tempMsg) {
            // Replace temp ID with server-derived ID
            tempMsg.id = `user-${event.id}`
            tempMsg.run_id = event.run_id
            // Use server's created_at if available
            if (event.created_at) {
              tempMsg.created_at = event.created_at
            }
          } else {
            // No temp message (reconnect scenario) — create user message
            const existing = messages.value.find(
              (m) => m.role === 'user' && m.content === content,
            )
            if (!existing && content) {
              const userMsg: ChatMessage = {
                id: `user-${event.id}`,
                run_id: event.run_id,
                role: 'user',
                content,
                conversation_id: convId,
                created_at: event.created_at,
              }
              if (isCurrent) {
                messages.value.push(userMsg)
              }
            }
          }
        } else if (isCurrent && content) {
          // No client_request_id — check for duplicates
          const existing = messages.value.find(
            (m) => m.role === 'user' && m.content === content,
          )
          if (!existing) {
            const userMsg: ChatMessage = {
              id: `user-${event.id}`,
              run_id: event.run_id,
              role: 'user',
              content,
              conversation_id: convId,
              created_at: event.created_at,
            }
            messages.value.push(userMsg)
          }
        }

        // Create or update run card (for all conversations, not just current)
        if (event.run_id) {
          const card = runCards.value.get(convId)
          if (card) {
            card.run_id = event.run_id
            runCards.value.set(convId, card)
          } else {
            const runCard: RunCard = {
              run_id: event.run_id,
              status: 'queued',
              started_at: null,
              ended_at: null,
              usage: null,
              error_code: null,
              error_message: null,
              // Nothing is known yet: the run read states the provider, and
              // guessing one here would be a claim about a model nobody was
              // necessarily asked.
              model: null,
              attempts: [],
              kind: 'chat',
              graph_version: 1,
              operations: [],
              operations_next_cursor: null,
            }
            runCards.value.set(convId, runCard)
          }
        }
        break
      }

      case 'run.queued': {
        updateRunStatus(convId, event.run_id || '', 'queued', event.created_at)
        break
      }

      case 'run.started': {
        updateRunStatus(convId, event.run_id || '', 'running', event.created_at)
        break
      }

      case 'run.paused': {
        updateRunStatus(convId, event.run_id || '', 'paused', event.created_at)
        break
      }

      case 'connector.blocked': {
        updateRunStatus(convId, event.run_id || '', 'waiting_connector', event.created_at)
        if (event.run_id) void hydrateRunCard(convId, event.run_id)
        break
      }

      case 'run.succeeded': {
        updateRunStatus(convId, event.run_id || '', 'succeeded', event.created_at)
        // The assistant message should be loaded from the messages endpoint
        // after the run completes. For now, just update the run card.
        break
      }

      case 'run.failed': {
        updateRunStatus(convId, event.run_id || '', 'failed', event.created_at)
        break
      }

      case 'run_cancelled': {
        updateRunStatus(convId, event.run_id || '', 'cancelled', event.created_at)
        break
      }

      case 'tool.submitted': {
        if (event.run_id && !runCards.value.has(convId)) {
          runCards.value.set(convId, {
            run_id: event.run_id,
            kind: 'tool',
            graph_version: 1,
            status: 'queued',
            started_at: null,
            ended_at: null,
            usage: null,
            error_code: null,
            error_message: null,
            model: null,
            attempts: [],
            operations: [],
            operations_next_cursor: null,
          })
        }
        break
      }

      case 'tool.requested':
      case 'tool.started':
      case 'tool.completed':
      case 'tool.failed':
      case 'tool.cancelled': {
        // Event payloads announce a transition; only the operation read owns
        // its public status and result, so events trigger a fresh projection.
        if (event.run_id) void hydrateRunOperations(convId, event.run_id)
        break
      }

      case 'title_updated': {
        const payload = event.payload
        const title = (payload.title as string) || ''
        const payloadConvId = payload.conversation_id as string

        // Update conversation title in conversations list
        const convIndex = conversations.value.findIndex(
          (c) => c.id === payloadConvId,
        )
        if (convIndex >= 0) {
          conversations.value[convIndex].title = title
        }

        // Update current conversation title
        if (currentConversation.value?.id === payloadConvId) {
          currentConversation.value.title = title
        }
        break
      }
    }
  }

  function updateRunStatus(
    convId: string,
    runId: string,
    status: string,
    timestamp?: string,
  ): void {
    const card = runCards.value.get(convId)
    if (card) {
      if (runId) card.run_id = runId
      card.status = status
      const ts = timestamp ?? new Date().toISOString()
      if (['succeeded', 'failed', 'cancelled'].includes(status)) {
        card.ended_at = ts
      } else {
        // A run that is not over has no end: a re-queued extending run must
        // not keep the timestamp of a turn that already finished.
        card.ended_at = null
        if (status === 'running') card.started_at = ts
      }
      runCards.value.set(convId, card)
    }
  }

  async function hydrateRunCard(convId: string, runId: string): Promise<void> {
    if (!runId) return
    // 19D fix 4: a run read states NO coverage cursor — no marker; the START
    // watermark is the reconciliation boundary ONLY (synchronous, before the
    // await).
    const readStart = seenV6Sequence.value.get(convId) ?? -1
    try {
      const res = await runsApi.getRun(runId)
      const run = res.data as unknown as Run
      const card = runCards.value.get(convId)
      // A slow read for the previous run must never overwrite the next card.
      if (!card || card.run_id !== runId) return
      card.status = cardStatus(run.status)
      card.connector_blocker = run.connector_blocker ?? null
      card.analysis = run.analysis ?? null
      // A run read is authoritative for what it was pinned to and what it
      // asked. Null stays null: a run from before profiles exists, and
      // nothing here guesses a provider, a model, or a count for it.
      card.model = run.model ?? null
      card.attempts = run.provider_attempts ?? []
      card.kind = run.kind ?? card.kind
      card.graph_version = run.graph_version ?? card.graph_version
      if (run.operations) {
        mergeToolOperations(convId, run.operations, null, readStart)
        card.operations = run.operations
        card.operations_next_cursor = run.operations_next_cursor ?? null
      }
      // The run read carries the same task view the events showed, so a card
      // hydrated from it lands the same plan and progress. The read names no
      // sequence, so the bound this conversation had reached is what the fold
      // may keep; anything the stream has not replayed yet still folds.
      if (run.task) useTaskProgressStore().handleSnapshot(run.task, cursors.value.get(convId))
      card.usage = run.usage ?? null
      const failure: ErrorSummary | null = run.error ?? null
      card.error_code = failure?.code ?? null
      // The safe copy the API settled on, never a provider's own body.
      card.error_message = failure?.message ?? null
      runCards.value.set(convId, card)
      if (run.operations_next_cursor) {
        void hydrateOperationContinuation(convId, runId, run.operations_next_cursor)
      }
    } catch (err) {
      console.warn('Failed to hydrate run card from run read', err)
    }
  }

  function cardStatus(status: Run['status']): string {
    if (status === 'completed') return 'succeeded'
    if (status === 'timed_out' || status === 'stale') return 'failed'
    if (status === 'created') return 'queued'
    return status
  }

  function runSummaryCard(run: SnapshotRun): RunCard {
    return {
      analysis: run.analysis ?? null,
      run_id: run.id,
      kind: run.kind ?? 'chat',
      graph_version: run.graph_version ?? 1,
      status: cardStatus(run.status),
      started_at: run.started_at,
      ended_at: run.ended_at,
      usage: run.usage ?? null,
      error_code: run.error?.code ?? run.error_code ?? null,
      error_message: run.error?.message ?? null,
      model: run.model ?? null,
      attempts: run.provider_attempts ?? [],
      operations: run.operations ?? [],
      operations_next_cursor: run.operations_next_cursor ?? null,
      connector_blocker: run.connector_blocker ?? null,
    }
  }

  async function hydrateRunOperations(convId: string, runId: string): Promise<void> {
    if (!runId) return
    // 19D fix 4: read stating no coverage cursor — no marker; the START
    // watermark is the reconciliation boundary ONLY (synchronous, before the
    // fetch await: an envelope folded while this read is in flight outranks
    // the delayed response).
    const readStart = seenV6Sequence.value.get(convId) ?? -1
    try {
      const response = await runsApi.getOperations(runId)
      mergeToolOperations(convId, response.data.items, null, readStart)
      const card = runCards.value.get(convId)
      // Historical operation reads remain useful to the conversation
      // timeline even after a newer run has replaced the pinned card — a
      // replacement only happens in legacy multi-run conversations; one v6
      // conversation extends ONE run_id, so its card is never replaced.
      if (card?.run_id === runId) {
        card.operations = response.data.items
        card.operations_next_cursor = response.data.next_cursor
        runCards.value.set(convId, card)
      }
      if (response.data.next_cursor) {
        void hydrateOperationContinuation(convId, runId, response.data.next_cursor)
      }
    } catch (err) {
      console.warn('Failed to hydrate tool operations', err)
    }
  }

  function streamShouldStop(conversationId: string, type: string): boolean {
    if (!['run.succeeded', 'run.failed', 'run_cancelled'].includes(type)) return false
    // A queued message is the next turn, already admitted and waiting for the
    // execution slot. The stream must stay open through this run's terminal
    // event so its promotion and own outcome arrive without a refetch.
    return !hasQueuedInbox(conversationId)
  }

  async function subscribeToEvents(
    conversationId: string,
    afterSequence: number,
    onEvent: (event: DurableEvent) => void,
  ): Promise<void> {
    const token = localStorage.getItem('access_token')
    let lastSeenSequence = afterSequence
    let shouldStop = false
    let reconnectDelayMs = 250

    while (!shouldStop) {
      let response: Response
      try {
        response = await fetch(
          `/api/conversations/${conversationId}/events/stream?after_sequence=${lastSeenSequence}`,
          {
            method: 'GET',
            headers: {
              Authorization: `Bearer ${token}`,
              Accept: 'text/event-stream',
            },
          },
        )
      } catch (err) {
        console.warn('Event stream connection failed; retrying', err)
        await new Promise((resolve) => setTimeout(resolve, reconnectDelayMs))
        reconnectDelayMs = Math.min(reconnectDelayMs * 2, 5_000)
        continue
      }

      if (!response.ok) {
        if (response.status >= 500 || response.status === 429) {
          console.warn(`Event stream returned HTTP ${response.status}; retrying`)
          await new Promise((resolve) => setTimeout(resolve, reconnectDelayMs))
          reconnectDelayMs = Math.min(reconnectDelayMs * 2, 5_000)
          continue
        }
        throw new Error(`HTTP ${response.status}: Failed to subscribe to events`)
      }

      if (!response.body) {
        throw new Error('No response body received')
      }

      const reader = response.body.getReader()
      const decoder = new TextDecoder()
      let buffer = ''
      let recoveryRequested = false
      while (!shouldStop && !recoveryRequested) {
        let chunk: ReadableStreamReadResult<Uint8Array>
        try {
          chunk = await reader.read()
        } catch (err) {
          console.warn('Event stream ended with a read error; recovering', err)
          break
        }
        const { done, value } = chunk
        if (done) break

        buffer += decoder.decode(value, { stream: true })

        // Process complete SSE frames
        const frames = buffer.split('\n\n')
        buffer = frames.pop() ?? ''

        for (const frame of frames) {
          if (!frame.trim()) continue

          // Parse SSE fields
          let eventId = ''
          let eventType = ''
          let dataStr = ''

          for (const line of frame.split('\n')) {
            if (line.startsWith('id: ')) {
              eventId = line.slice(4)
            } else if (line.startsWith('event: ')) {
              eventType = line.slice(7)
            } else if (line.startsWith('data: ')) {
              dataStr = line.slice(6)
            }
          }

          if (!dataStr) continue
          if (eventType === 'snapshot.required') {
            recoveryRequested = true
            break
          }

          try {
            const data = JSON.parse(dataStr)
            const sequence = data.sequence || 0
            const type = eventType || data.type || ''

            // Emit the parsed event
            onEvent({
              id: eventId || data.id || '',
              conversation_id: conversationId,
              run_id: data.run_id || null,
              sequence,
              type,
              payload: data.payload || data,
              // The durable event's timestamp comes from the server clock and
              // must stay aligned with persisted messages. Using the browser
              // clock can temporarily sort a new turn before older history.
              created_at:
                typeof data.created_at === 'string' && data.created_at
                  ? data.created_at
                  : new Date().toISOString(),
            })

            if (sequence > lastSeenSequence) {
              lastSeenSequence = sequence
            }
            if (streamShouldStop(conversationId, type)) {
              shouldStop = true
            }
          } catch {
            // Skip malformed events
          }
        }
      }

      if (shouldStop || recoveryRequested) {
        await reader.cancel().catch(() => undefined)
      }
      reader.releaseLock()
      if (shouldStop) break

      // Rebuild the authoritative cursor after a broker disconnect, pruning
      // response, or normally closed nonterminal stream before reconnecting.
      try {
        console.warn(
          `SSE stream for ${conversationId} closed without terminal event at sequence ${lastSeenSequence}. Refetching snapshot.`,
        )
        const snapRes = await runsApi.getSnapshot(conversationId)
        const snapshot = snapRes.data as unknown as Snapshot
        for (const event of snapshot.events) {
          if (event.sequence <= lastSeenSequence) continue
          onEvent(event)
          lastSeenSequence = event.sequence
          if (streamShouldStop(conversationId, event.type)) {
            shouldStop = true
          }
        }
        applySnapshotInbox(conversationId, snapshot.inbox, snapshot.sequence)
        // 19D fix 1: the recovery snapshot carries the same shared v6 reads the
        // initial load folded (session card, task summaries, decision bindings) —
        // a reconnect that replayed a pending-decision event but never reloaded
        // must still land the binding the authenticated read states, so the
        // decision stays submittable instead of stranded.
        foldSnapshotV2Surfaces(conversationId, snapshot)
        for (const run of snapshot.runs ?? []) {
          const existing = runCards.value.get(conversationId)
          if (existing && existing.run_id === run.id) {
            runCards.value.set(conversationId, {
              ...existing,
              status: cardStatus(run.status),
              started_at: run.started_at,
              ended_at: run.ended_at,
            })
          } else {
            runCards.value.set(conversationId, runSummaryCard(run))
          }
        }
        lastSeenSequence = Math.max(lastSeenSequence, snapshot.sequence)
        cursors.value.set(conversationId, lastSeenSequence)
        const activeRunStatuses = [
          'created',
          'queued',
          'running',
          'waiting_connector',
          'waiting_plan',
          'waiting_input',
          'waiting_config',
        ]
        const hasActiveRun = snapshot.runs?.some((run) =>
          activeRunStatuses.includes(run.status),
        ) ?? false
        if (!hasActiveRun && !hasQueuedInbox(conversationId) && !shouldStop) {
          shouldStop = true
        }
      } catch (err) {
        console.warn('Failed to refetch snapshot after stream close', err)
      }

      if (!shouldStop) {
        await new Promise((resolve) => setTimeout(resolve, reconnectDelayMs))
        reconnectDelayMs = Math.min(reconnectDelayMs * 2, 5_000)
      }
    }
  }

  async function sendMessage(
    content: string,
    conversationId: string | null = null,
    options: {
      enableTools?: boolean
      connectorSelections?: TurnSubmitRequest['connector_selections']
      artifactIds?: string[]
    } = {},
  ) {
    error.value = null
    isStreaming.value = true

    try {
      // The execution mode a task send runs under belongs to the account, so a
      // send may name it only while that selection is settled. While the
      // preference is loading, saving, stale or failed to read, the turn stays
      // where it is: the browser never picks a mode so a send can proceed.
      const agentModes = useAgentModeStore()
      const modeSelection = agentModes.submissionSelection()
      if (options.enableTools && agentModes.submissionBlocked) {
        error.value = 'Confirm the agent execution mode before sending a task.'
        return
      }

      // Generate stable client request UUID
      const requestId = generateRequestId()

      // The payload is captured once, before anything is sent: a retry of a
      // lost request replays exactly this turn — same words, same provider.
      const payload: TurnSubmitRequest = {
        content,
        client_request_id: requestId,
        provider_profile_id: selectedProfileId.value,
        fallback_profile_ids: [...selectedFallbackIds.value],
        enable_tools: options.enableTools ?? false,
        // The mode is captured once, with this turn: a retry replays it rather
        // than re-reading an account preference that may have changed since.
        ...(modeSelection
          ? {
              agent_mode: modeSelection.agent_mode,
              agent_mode_revision: modeSelection.agent_mode_revision,
            }
          : {}),
        ...(options.connectorSelections
          ? { connector_selections: { ...options.connectorSelections } }
          : {}),
        ...(options.artifactIds?.length
          ? { artifact_ids: [...options.artifactIds] }
          : {}),
      }

      // Store pending request (local draft)
      pendingRequests.value.set(requestId, {
        conversation_id: conversationId || '',
        payload,
      })

      // Create optimistic user message for immediate UI feedback
      const userMsg: ChatMessage = {
        id: `temp-${requestId}`,
        role: 'user',
        content,
        conversation_id: conversationId,
        created_at: new Date().toISOString(),
      }
      messages.value.push(userMsg)

      // Create run card for this conversation. The run this turn belongs to is
      // unknown until the server admits it, so the card stays a placeholder
      // while the admission is in flight and the card this turn may EXTEND is
      // stashed under the request — the admission names which one lands.
      if (conversationId) {
        const prior = runCards.value.get(conversationId)
        if (prior) priorCardsByRequest.set(requestId, prior)
        const runCard: RunCard = {
          run_id: '',
          status: 'queued',
          started_at: null,
          ended_at: null,
          usage: null,
          error_code: null,
          error_message: null,
          // What the run was pinned to is stated by the run read, not here:
          // the request names a profile, and the server decides what runs.
          model: null,
          attempts: [],
          kind: 'chat',
          graph_version: 1,
          operations: [],
          operations_next_cursor: null,
        }
        runCards.value.set(conversationId, runCard)
      }

      // Submit durable command
      // If no conversation ID, create a new conversation first
      let effectiveConvId = conversationId
      if (!effectiveConvId) {
        const newConv = await createConversation('New Conversation')
        if (!newConv) {
          error.value = 'Failed to create conversation.'
          isStreaming.value = false
          return
        }
        effectiveConvId = newConv.id
        // Update current conversation
        currentConversation.value = newConv
      }

      const pending = pendingRequests.value.get(requestId)
      if (pending) pending.conversation_id = effectiveConvId
      await submitPendingRequest(requestId)
    } catch (err: unknown) {
      const message = err instanceof Error ? err.message : 'Unknown error'
      error.value = `Failed to send message: ${message}`
    } finally {
      isStreaming.value = false
    }
  }

  // One message through the durable inbox: it joins an open clarification or
  // queues behind the active run. The server assigns the message ID and
  // disposition; the browser repeats what it states rather than guessing.
  async function submitMessage(
    content: string,
    conversationId: string,
    options: {
      enableTools?: boolean
      connectorSelections?: TurnSubmitRequest['connector_selections']
      artifactIds?: string[]
      attachments?: MessageAttachment[]
    } = {},
    retryId?: string,
  ): Promise<void> {
    error.value = null
    const requestId = retryId ?? generateRequestId()
    const existingPending = pendingRequests.value.get(requestId)
    const attachments = existingPending?.attachments ?? options.attachments
    const payload: TurnSubmitRequest = existingPending?.payload ?? {
      content,
      client_request_id: requestId,
      provider_profile_id: selectedProfileId.value,
      fallback_profile_ids: [...selectedFallbackIds.value],
      enable_tools: options.enableTools ?? false,
      ...(options.connectorSelections
        ? { connector_selections: { ...options.connectorSelections } }
        : {}),
      ...(options.artifactIds?.length
        ? { artifact_ids: [...options.artifactIds] }
        : {}),
    }
    pendingRequests.value.set(requestId, {
      conversation_id: conversationId,
      payload,
      ...(attachments?.length ? { attachments } : {}),
    })
    inboxPending.add(requestId)
    if (currentConversation.value?.id === conversationId) {
      messages.value.push({
        id: `temp-${requestId}`,
        role: 'user',
        content,
        conversation_id: conversationId,
        created_at: new Date().toISOString(),
        ...(attachments?.length ? { attachments } : {}),
      })
    }
    try {
      const response = await runsApi.submitMessage(conversationId, payload)
      const admission = response.data as unknown as MessageAdmissionResponse
      // The server admitted the message and assigned its ID. Add it to the
      // message timeline so the reply is visible; the admission event updates
      // the inbox fold through the stream.
      const optimistic = messages.value.find((m) => m.id === `temp-${requestId}`)
      if (optimistic) {
        optimistic.id = String(admission.message_id)
        optimistic.run_id = admission.run_id ?? null
      } else if (currentConversation.value?.id === conversationId && !messages.value.some((m) => m.id === String(admission.message_id))) {
        messages.value.push({
          id: String(admission.message_id),
          role: 'user',
          content,
          conversation_id: conversationId,
          run_id: admission.run_id ?? null,
          created_at: new Date().toISOString(),
          ...(attachments?.length ? { attachments } : {}),
        })
      }
      pendingRequests.value.delete(requestId)
      inboxPending.delete(requestId)
      if (!inboxStreams.has(conversationId)) {
        inboxStreams.add(conversationId)
        isStreaming.value = true
        void subscribeToEvents(conversationId, cursors.value.get(conversationId) ?? -1, (event) => {
          handleConversationEvent(conversationId, event)
        }).catch((e) => console.warn('Event subscription failed', e)).finally(() => {
          inboxStreams.delete(conversationId)
          if (currentConversation.value?.id === conversationId) isStreaming.value = false
        })
      }
    } catch (err: unknown) {
      messages.value = messages.value.filter((m) => m.id !== `temp-${requestId}`)
      // Keep the pending request so the draft can be retried; ChatInput
      // restores it from pendingDraft when submissionError is set.
      error.value = safeMessage(err, 'Failed to send message. Please try again.')
      if (lifecycleConflictCode(err)) await refreshLifecycleAfterConflict(conversationId)
    }
  }

  async function submitPendingRequest(requestId: string): Promise<void> {
    const pending = pendingRequests.value.get(requestId)
    if (!pending?.conversation_id) return
    const convId = pending.conversation_id
    isSubmitting.value = true
    try {
      const runRes = await runsApi.submitTurn(convId, pending.payload)
      const runId = runRes.data.id
      const optimistic = messages.value.find((m) => m.id === `temp-${requestId}`)
      if (optimistic && !optimistic.run_id) optimistic.run_id = runId
      const prior = priorCardsByRequest.get(requestId)
      if (prior) priorCardsByRequest.delete(requestId)
      const card = runCards.value.get(convId)
      if (prior && prior.run_id && prior.run_id === runId) {
        // ONE extending run: the admission named the run this conversation's
        // card already describes, so the card keeps the operations, attempts
        // and usage that run accumulated and only advances turn state.
        runCards.value.set(convId, { ...prior, status: 'queued', ended_at: null })
      } else if (card) {
        card.run_id = runId
        runCards.value.set(convId, card)
      }
      const cursor = cursors.value.get(convId) ?? -1
      try {
        await subscribeToEvents(convId, cursor, (event) => {
          handleConversationEvent(convId, event, runId)
        })
      } catch (err) {
        console.error('Event stream error', err)
      }
      await hydrateRunCard(convId, runId)
      pendingRequests.value.delete(requestId)
    } catch (err) {
      console.error('STORE: Failed to submit durable run', err)
      error.value = safeMessage(err, 'Failed to submit message. Please try again.')
      if (lifecycleConflictCode(err)) await refreshLifecycleAfterConflict(convId)
    } finally {
      isSubmitting.value = false
    }
  }

  async function retrySubmission(requestId: string): Promise<void> {
    if (isSubmitting.value) return
    error.value = null
    if (inboxPending.has(requestId)) {
      const pending = pendingRequests.value.get(requestId)
      if (pending) await submitMessage(pending.payload.content, pending.conversation_id, {}, requestId)
      return
    }
    isStreaming.value = true
    try {
      await submitPendingRequest(requestId)
    } finally {
      isStreaming.value = false
    }
  }

  async function submitToolSearch(
    conversationId: string,
    command: Omit<ToolCommandRequest, 'client_request_id'>,
  ): Promise<boolean> {
    const requestId = generateRequestId()
    const payload: ToolCommandRequest = { client_request_id: requestId, ...command }
    pendingToolRequests.value.set(requestId, { conversation_id: conversationId, payload })
    error.value = null
    isStreaming.value = true
    try {
      return await submitPendingToolRequest(requestId)
    } finally {
      isStreaming.value = false
    }
  }

  async function submitPendingToolRequest(requestId: string): Promise<boolean> {
    const pending = pendingToolRequests.value.get(requestId)
    if (!pending?.conversation_id) return false
    const convId = pending.conversation_id
    isSubmitting.value = true
    // 19D fix 4: a submission response states NO coverage cursor — its
    // operation lanes stamp no marker; the START watermark is the
    // reconciliation boundary ONLY (captured before the await).
    const readStart = seenV6Sequence.value.get(convId) ?? -1
    try {
      const response = await runsApi.submitTool(convId, pending.payload)
      const run = response.data
      runCards.value.set(convId, {
        run_id: run.id,
        kind: 'tool',
        graph_version: run.graph_version ?? 1,
        status: cardStatus(run.status),
        started_at: null,
        ended_at: null,
        usage: null,
        error_code: run.error?.code ?? null,
        error_message: run.error?.message ?? null,
        model: null,
        attempts: [],
        operations: run.operations ?? [],
        operations_next_cursor: run.operations_next_cursor ?? null,
      connector_blocker: run.connector_blocker ?? null,
      })
      mergeToolOperations(convId, run.operations ?? [], null, readStart)
      pendingToolRequests.value.delete(requestId)
      void hydrateRunOperations(convId, run.id)
      const cursor = cursors.value.get(convId) ?? -1
      void subscribeToEvents(convId, cursor, (event) => {
        processDurableEvent(event)
        const lastCursor = cursors.value.get(convId) ?? -1
        if (event.sequence > lastCursor) cursors.value.set(convId, event.sequence)
        if (['run.succeeded', 'run.failed', 'run_cancelled'].includes(event.type)) {
          void hydrateRunCard(convId, event.run_id ?? run.id)
        }
      }).catch((streamError) => console.warn('Tool event stream failed', streamError))
      return true
    } catch (err) {
      console.error('Failed to submit search command', err)
      error.value = safeMessage(err, 'Failed to submit search. Please retry the same command.')
      if (lifecycleConflictCode(err)) await refreshLifecycleAfterConflict(convId)
      return false
    } finally {
      isSubmitting.value = false
    }
  }

  async function retryToolSubmission(requestId: string): Promise<void> {
    if (isSubmitting.value) return
    error.value = null
    isStreaming.value = true
    try {
      await submitPendingToolRequest(requestId)
    } finally {
      isStreaming.value = false
    }
  }

  async function cancelRun(runId: string): Promise<void> {
    try {
      await runsApi.cancelRun(runId)
      // Wait for durable state update by polling the run status
      let attempts = 0
      const maxAttempts = 10
      while (attempts < maxAttempts) {
        try {
          const res = await runsApi.getRun(runId)
          const status = res.data.status
          if (['cancelled', 'failed', 'completed'].includes(status)) {
            // Update the run card to reflect the durable state
            const card = [...runCards.value.entries()].find(
              ([, c]) => c.run_id === runId,
            )
            if (card) {
              card[1].status = status
              card[1].ended_at = new Date().toISOString()
              runCards.value.set(card[0], card[1])
            }
            // A cancelled run still says what it was pinned to and what it
            // asked for, so the card keeps that honest view.
            await hydrateRunCard(card?.[0] ?? '', runId)
            break
          }
        } catch (err) {
          console.warn('Failed to fetch run status after cancel', err)
        }
        attempts++
        // Wait 500ms between polls
        await new Promise((resolve) => setTimeout(resolve, 500))
      }
    } catch (err) {
      console.error('Failed to cancel run', err)
    }
  }

  function appendMessage(msg: ChatMessage) {
    messages.value.push(msg)
  }

  function deselectConversation() {
    // Leaving the selected page also invalidates any outstanding history load.
    // Runs and pending submissions stay available when the user returns.
    conversationLoadGeneration += 1
    messages.value = []
    currentConversation.value = null
    conversationMetadataReady.value = false
    error.value = null
  }

  function clearMessages() {
    lifecycleIdentityGeneration += 1
    activeListGeneration += 1
    archivedListGeneration += 1
    conversationOperationGenerations.clear()
    conversations.value = []
    archivedConversations.value = []
    deselectConversation()
    runCards.value.clear()
    toolOperationsByConversation.value.clear()
    pendingRequests.value.clear()
    pendingToolRequests.value.clear()
    cursors.value.clear()
    inboxMessages.value.clear()
    inboxEventSequences.value.clear()
    sessionCards.value.clear()
    laneTaskIds.value.clear()
    outcomeLaneSequence.value.clear()
    outcomeReadSequence.value.clear()
    seenV6Sequence.value.clear()
    v6RehydratedAt.value.clear()
    v6RehydrateInFlight.value.clear()
    v6RequestedThrough.value.clear()
    reconciledLaneEnvelopes.value.clear()
    unattestedReadReports.value.clear()
    laneRefreshPending.value.clear()
    laneRefreshDebt.value.clear()
    laneWorkUnresolved.value.clear()
    laneRefreshCursor.value.clear()
    v6AffectedTasks.value.clear()
    v6TaskConversation.value.clear()
    v6RetryPending.value.clear()
  }

  return {
    conversations,
    archivedConversations,
    currentConversation,
    conversationMetadataReady,
    currentConversationReadOnly,
    messages,
    isStreaming,
    isSubmitting,
    error,
    runCards,
    toolOperationsByConversation,
    cursors,
    inboxMessages,
    inboxFor,
    hasQueuedInbox,
    hasOpenClarification,
    applySnapshotInbox,
    // Planning v2 store state for the task-grouped timeline: the folded
    // session card (with the sequence the timeline can order it at) and the
    // run→task linkage 17B3's TaskTimelineEntry/RunCard render as groups —
    // constituent run audit cards stay separate entries inside the group.
    sessionCards,
    sessionCardFor,
    laneTaskIds,
    taskLaneFor,
    applySessionCard,
    foldSnapshotV2Surfaces,
    sendMessage,
    submitMessage,
    modelProfiles,
    profileError,
    searchCapabilities,
    capabilityError,
    selectedProfileId,
    selectedFallbackIds,
    getConversations,
    loadArchivedConversations,
    archiveConversation,
    restoreConversation,
    refreshLifecycleAfterConflict,
    createConversation,
    loadModelProfiles,
    loadCapabilities,
    selectProfile,
    loadConversation,
    resumeConversationStream,
    retrySubmission,
    submitToolSearch,
    retryToolSubmission,
    pendingRequests,
    pendingToolRequests,
    hydrateRunOperations,
    // 19D fix 5 (Important 4): the bounded retry-control door for a task whose
    // authenticated refresh ended uncovered (one re-fetch burst per click,
    // MAINTAINED snapshot door only — no new authority, no new payload).
    retryV6Refresh,
    // 19H (19D residual A): retained outcome-lane settling debt — observable
    // (display/evidence copy only) and re-armed through the SAME bounded door.
    unresolvedLaneRefresh,
    laneDebtForTask,
    retryLaneRefresh,
    // 19H fix 4 (F2): evidence copies of the settling machinery's in-flight and
    // debt state (see the accessors above) — display/evidence only.
    laneSettlingPending,
    laneSettlingDebtCounts,
    cancelRun,
    subscribeToEvents,
    processDurableEvent,
    appendMessage,
    deselectConversation,
    clearMessages,
  }
})

function statusCode(err: unknown): number | undefined {
  return (err as { response?: { status?: number } }).response?.status
}

function safeMessage(err: unknown, fallback: string): string {
  const response = err as {
    response?: {
      data?: {
        error?: { message?: string }
        detail?: string | { error?: { message?: string } }
      }
    }
  }
  const data = response.response?.data
  const detail = data?.detail
  if (typeof detail === 'string') return detail
  return data?.error?.message ?? (detail ? detail.error?.message : undefined) ?? fallback
}
