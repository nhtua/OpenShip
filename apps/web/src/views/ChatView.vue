<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useAuthStore } from '@/stores/auth'
import { useChatStore } from '@/stores/chat'
import { useArtifactsStore } from '@/stores/artifacts'
import { useAgentModeStore } from '@/stores/agentMode'
import { useTaskProgressStore } from '@/stores/taskProgress'
import { useConnectorsStore } from '@/stores/connectors'
import { useProjectsStore } from '@/stores/projects'
import { runsApi } from '@/services/api'
import { generateRequestId } from '@/lib/requestId'
import { compareTimestamps, timestampInstant } from '@/lib/timestamp'
import type { AgentMode, ComposerAttachment, ConnectorSelections, DurableEvent, MessageAttachment } from '@/types'
import AppLayout from '@/layouts/AppLayout.vue'
import ChatStream from '@/components/chat/ChatStream.vue'
import ChatInput from '@/components/chat/ChatInput.vue'
import AgentModeSelector from '@/components/chat/AgentModeSelector.vue'
import RunCard from '@/components/chat/RunCard.vue'
import ConversationFiles from '@/components/chat/ConversationFiles.vue'
import ArchivedConversationsDialog from '@/components/chat/ArchivedConversationsDialog.vue'
import Icon from '@/components/common/Icon.vue'
import {
  Alert,
  AlertDescription,
  AlertTitle,
  Button,
} from '@/components/ui'

const router = useRouter()
const route = useRoute()
const auth = useAuthStore()
const chat = useChatStore()
const artifacts = useArtifactsStore()
const connectors = useConnectorsStore()
const projects = useProjectsStore()
const agentMode = useAgentModeStore()
const taskProgress = useTaskProgressStore()

// View-local async state (plan Task 5.3): released in finally blocks.
const isLoadingConversations = ref(false)
const isCreatingConversation = ref(false)
const isLoadingConversation = ref(false)
const conversationFilesOpen = ref(false)
const archivedConversationsOpen = ref(false)
const archivedConversationsLoading = ref(false)
const restoringConversationId = ref<string | null>(null)
const archiveDialogError = ref<string | null>(null)
const connectorActionBusy = ref(false)
const composerDraft = ref<string | null>(null)
const attachmentsByConversation = ref<Map<string, ComposerAttachment[]>>(new Map())
const pendingFilesByKey = new Map<string, File>()
const homePromptText = ref('')
const chatInputRef = ref<InstanceType<typeof ChatInput> | null>(null)
const isHome = computed(() => route.name === 'chat' && !chat.currentConversation)
// Driven from the resulting store error, never inferred from an empty list.
const historyLoadFailed = ref(false)
const projectCreationError = ref<string | null>(null)
const projectCreating = ref(false)
const routeReady = ref(false)
let resolveRouteReady: (() => void) | null = null
const routeReadyPromise = new Promise<void>((resolve) => {
  resolveRouteReady = resolve
})
let pendingHomeStart = false
let disposed = false
let routeLoadGeneration = 0
let routeLoad: Promise<void> = Promise.resolve()

chat.deselectConversation()

const canResumeConnector = computed(() => {
  const conversationId = chat.currentConversation?.id
  const blocker = conversationId ? chat.runCards.get(conversationId)?.connector_blocker : null
  if (!blocker) return false
  return connectors.connectors.some((connector) =>
    connector.id === blocker.connector_id &&
    connector.kind === blocker.connector_kind &&
    connector.revision === blocker.connector_revision &&
    connector.status === 'configured',
  )
})

// Sidebar availability tracks route changes; chat work only disables the
// current conversation's composer and tool submission controls.
const navigationBusy = computed(
  () =>
    !routeReady.value ||
    isCreatingConversation.value ||
    isLoadingConversation.value ||
    (route.name === 'conversation' && !chat.conversationMetadataReady),
)

const title = computed(
  () => chat.currentConversation?.title || 'New Conversation',
)
const projectConversations = computed(() => chat.conversations.filter(
  (conversation) => !conversation.project_id || conversation.project_id === projects.currentProjectId,
))

const conversationOperations = computed(() => {
  const conversationId = chat.currentConversation?.id
  return conversationId
    ? [...(chat.toolOperationsByConversation.get(conversationId)?.values() ?? [])]
    : []
})
const completedArtifactSignature = computed(() => conversationOperations.value
  .filter((operation) => operation.status === 'succeeded')
  .flatMap((operation) => operation.artifacts.map((artifact) => `${operation.id}:${artifact.id}`))
  .sort()
  .join('|'))
const completedWorkspaceOpSignature = computed(() => conversationOperations.value
  .filter((operation) => operation.status === 'succeeded' && operation.capability_id.startsWith('workspace_'))
  .map((operation) => `${operation.id}:${operation.capability_id}`)
  .sort()
  .join('|'))

const conversationFiles = computed(() => {
  const conversationId = chat.currentConversation?.id
  return conversationId ? artifacts.byConversation.get(conversationId) ?? [] : []
})
const uploadArtifactSignature = computed(() => conversationFiles.value
  .filter((file) => file.source === 'upload' && file.status === 'ready')
  .map((file) => file.id)
  .sort()
  .join('|'))
const syncedWorkspacePaths = computed(() => {
  const conversationId = chat.currentConversation?.id
  return conversationId ? [...(artifacts.syncedPathsByConversation.get(conversationId) ?? [])] : []
})

// The panel's map is a fact about NOW plus the history that produced it, so each
// mapping carries WHEN it became true. An operation that ran before that instant
// describes a world the mapping is not part of and must not touch it.
type ArtifactPathMapping = { path: string; since: string }

// The replay cutoff, stated as two contracts. (a) The baseline is INCLUSIVE: an
// operation at exactly the instant the mapping became true applies to it.
// (b) If EITHER instant is unreadable — the operation's timestamp or the
// mapping's baseline, a null created_at included — the mapping has NO cutoff and
// the effect applies, the pre-fix behavior. An unreadable value is not an
// epoch-zero baseline; sorting it first (compareTimestamps) is a separate,
// ordering-only rule.
function ranAtOrAfter(operationCreatedAt: string | null | undefined, mapping: ArtifactPathMapping): boolean {
  const operation = timestampInstant(operationCreatedAt)
  const baseline = timestampInstant(mapping.since)
  if (!operation || !baseline) return true
  if (operation[0] !== baseline[0]) return operation[0] > baseline[0]
  return operation[1] >= baseline[1]
}

// A workspace move relocates the bytes an artifact row points at: every path at
// or under the source moves with it, so one artifact keeps one row and one path.
// A mapping established AFTER the move keeps its own path — the move predates it.
function applyWorkspaceMove(
  mappings: Record<string, ArtifactPathMapping>,
  srcPath: string,
  dstPath: string,
  operationCreatedAt: string,
): void {
  for (const artifactId of Object.keys(mappings)) {
    const known = mappings[artifactId]
    if (!ranAtOrAfter(operationCreatedAt, known)) continue
    if (known.path === srcPath) mappings[artifactId] = { path: dstPath, since: known.since }
    else if (known.path.startsWith(`${srcPath}/`)) {
      mappings[artifactId] = { path: `${dstPath}/${known.path.slice(srcPath.length + 1)}`, since: known.since }
    }
  }
}

// Registering a file from the explorer is a request this view made with the path
// in it: the artifact id the response names is paired with that exact path, and
// the summary the register door returned names when that became true.
const manualArtifactPaths = ref<Map<string, Record<string, ArtifactPathMapping>>>(new Map())

function recordRegisteredPath(
  conversationId: string,
  artifactId: string,
  workspacePath: string,
  registeredAt: string,
): void {
  if (!conversationId || !artifactId || !workspacePath) return
  const known = manualArtifactPaths.value.get(conversationId) ?? {}
  const mapping = { path: workspacePath, since: registeredAt }
  if (known[artifactId]?.path === mapping.path && known[artifactId]?.since === mapping.since) return
  manualArtifactPaths.value.set(conversationId, { ...known, [artifactId]: mapping })
}

// The panel's artifact id -> path map, rebuilt on every read from durable state:
// the files list seeds it with the workspace path the registration door
// persisted (so a page reload re-links even an explorer register, which leaves
// no operation record), and the operation records the API persists (a register's
// result names its artifact and its path; a move names both endpoints; a delete
// names the path it removed) replay ON TOP in the order they ran. A derived
// map cannot go stale — the terminal run event, the manual refresh, and a move
// all reload that state, and the map follows it.
//
// The seed is current truth and the records are the FULL history, so the replay
// is scoped per mapping: an effect reaches a mapping only when its operation ran
// at or after the moment that mapping became true (its `since`). Without that
// cutoff, the history erases the present — a delete of out/a from before a
// registration of out/a drops the mapping the files list just seeded, and an
// older move of out/a relocates a path that was never moved.
const conversationArtifactPaths = computed(() => {
  const conversationId = chat.currentConversation?.id
  if (!conversationId) return {}
  const mappings: Record<string, ArtifactPathMapping> = {}
  // The durable row is CURRENT truth: its path is what the registration door
  // persisted, and its created_at is when that became true.
  for (const file of conversationFiles.value) {
    if (file.workspace_path) mappings[file.id] = { path: file.workspace_path, since: file.created_at }
  }
  Object.assign(mappings, manualArtifactPaths.value.get(conversationId) ?? {})
  const ordered = conversationOperations.value
    .filter((operation) => operation.status === 'succeeded' && operation.capability_id.startsWith('workspace_'))
    .sort((left, right) => {
      // The map replays operations in the order they ran: a register's path is
      // what the later moves and deletes of the same run leave behind. Compare
      // normalized instants, matching the API read's exact (created_at, id)
      // order; a string compare is order-blind across offsets and precisions.
      const byTime = compareTimestamps(left.created_at ?? '', right.created_at ?? '')
      if (byTime) return byTime
      return left.id < right.id ? -1 : 1
    })
  for (const operation of ordered) {
    const result = operation.result
    if (!result) continue
    const at = operation.created_at ?? ''
    if (operation.capability_id === 'workspace_register_artifact') {
      if (typeof result.artifact_id === 'string' && typeof result.path === 'string') {
        // A run-driven registration: the mapping is true from this operation on,
        // so its own later state — the moves and deletes after it — relocates it.
        // A mapping the files list seeded from a LATER registration is a newer
        // fact, so this register leaves it alone, as every other effect does.
        const known = mappings[result.artifact_id]
        if (!known || ranAtOrAfter(at, known)) mappings[result.artifact_id] = { path: result.path, since: at }
      }
    } else if (operation.capability_id === 'workspace_fs') {
      // The merged workspace_fs capability carries mkdir, move, and delete,
      // and its result union has no operation field — so the replay reads the
      // RESULT'S SHAPE instead. That is only safe under the shape disjointness
      // invariant: mkdir { path, created }, move { src_path, dst_path, moved },
      // and delete { path, deleted } never share a field one branch reads in
      // another's result (the single overlap, `path`, is read by the delete
      // branch only behind `deleted === true`, which mkdir never carries).
      // The disjointness invariant has teeth: ANY future result field that
      // collides across operations requires an `operation` discriminator on
      // WorkspaceFsResult before this replay may read shapes again.
      // tests/ChatView.test.ts pins it against the wire fixtures.
      if (typeof result.src_path === 'string' && typeof result.dst_path === 'string' && result.moved !== false) {
        // An overwrite move replaces the bytes at the destination: any OTHER
        // artifact mapped there no longer holds them, so its mapping leaves
        // before the moving artifact takes the path. The move result carries
        // only the endpoints — the collision is read off the map, and only for
        // mappings the move can reach: one registered after the move is a newer
        // fact the move says nothing about.
        for (const artifactId of Object.keys(mappings)) {
          const known = mappings[artifactId]
          if (known.path === result.dst_path && ranAtOrAfter(at, known)) delete mappings[artifactId]
        }
        applyWorkspaceMove(mappings, result.src_path, result.dst_path, at)
      } else if (result.deleted === true && typeof result.path === 'string') {
        // A succeeded delete names the path it removed: the mapping leaves the
        // map, and so does every mapping under it when a directory was deleted.
        // The artifact ROW stays — the artifact outlives the file. A mapping
        // registered after the delete (the file written back and registered
        // again) is newer than the delete's fact, so the delete leaves it.
        for (const artifactId of Object.keys(mappings)) {
          const known = mappings[artifactId]
          if (
            (known.path === result.path || known.path.startsWith(`${result.path}/`))
            && ranAtOrAfter(at, known)
          ) delete mappings[artifactId]
        }
      }
    }
  }
  // Rows follow the artifacts list: a deleted artifact's path leaves the map with
  // it, so its badge never outlives the row.
  const paths: Record<string, string> = {}
  const listed = new Set(conversationFiles.value.filter((file) => file.status === 'ready').map((file) => file.id))
  for (const artifactId of Object.keys(mappings)) {
    if (listed.has(artifactId)) paths[artifactId] = mappings[artifactId].path
  }
  return paths
})
const conversationFileCount = computed(() =>
  conversationWorkspace.value?.quota.committed_count ?? conversationFiles.value.length,
)
const conversationWorkspace = computed(() => {
  const conversationId = chat.currentConversation?.id
  return conversationId ? artifacts.workspaceByConversation.get(conversationId) ?? null : null
})
const selectedArtifactId = computed(() => {
  const conversationId = chat.currentConversation?.id
  return conversationId ? artifacts.selectedByConversation.get(conversationId) ?? null : null
})
const selectedFileRead = computed(() =>
  selectedArtifactId.value ? artifacts.contentByArtifact.get(selectedArtifactId.value) ?? null : null,
)

watch(() => chat.currentConversation?.id, () => {
  conversationFilesOpen.value = false
})

let artifactObservationConversationId: string | null = null
let observedCompletedArtifactSignature = ''
watch(
  () => [chat.currentConversation?.id ?? null, completedArtifactSignature.value] as const,
  ([conversationId, signature]) => {
    if (!conversationId) {
      artifactObservationConversationId = null
      observedCompletedArtifactSignature = ''
      return
    }
    // The route load fetches the current workspace after hydrating history.
    // Seed the signature on conversation changes to avoid an extra request for
    // artifacts that were already present when the page opened.
    if (conversationId !== artifactObservationConversationId) {
      artifactObservationConversationId = conversationId
      observedCompletedArtifactSignature = signature
      return
    }
    if (signature === observedCompletedArtifactSignature) return
    observedCompletedArtifactSignature = signature
    if (signature) void artifacts.loadConversation(conversationId)
  },
)

function refreshActiveWorkspaceTree(conversationId: string): void {
  const activePath = artifacts.treePathByConversation.get(conversationId) ?? '.'
  void artifacts.loadTree(conversationId, activePath)
}

let workspaceOpConversationId: string | null = null
let observedWorkspaceOpSignature = ''
watch(
  () => [chat.currentConversation?.id ?? null, completedWorkspaceOpSignature.value] as const,
  ([conversationId, signature]) => {
    if (!conversationId) {
      workspaceOpConversationId = null
      observedWorkspaceOpSignature = ''
      return
    }
    if (conversationId !== workspaceOpConversationId) {
      workspaceOpConversationId = conversationId
      observedWorkspaceOpSignature = signature
      return
    }
    if (signature === observedWorkspaceOpSignature) return
    observedWorkspaceOpSignature = signature
    if (!signature) return
    if (artifacts.treeEntriesByConversation.has(conversationId) || conversationFilesOpen.value) {
      refreshActiveWorkspaceTree(conversationId)
    }
    if (signature.includes(':workspace_register_artifact')) {
      void artifacts.loadConversation(conversationId)
    }
  },
)

let uploadObservationConversationId: string | null = null
let observedUploadSignature = ''
watch(
  () => [chat.currentConversation?.id ?? null, uploadArtifactSignature.value] as const,
  ([conversationId, signature]) => {
    if (!conversationId) {
      uploadObservationConversationId = null
      observedUploadSignature = ''
      return
    }
    if (conversationId !== uploadObservationConversationId) {
      uploadObservationConversationId = conversationId
      observedUploadSignature = signature
      return
    }
    if (signature === observedUploadSignature) return
    observedUploadSignature = signature
    if (signature && artifacts.treeEntriesByConversation.has(conversationId)) {
      refreshActiveWorkspaceTree(conversationId)
    }
  },
)

// A run's terminal event is the moment its workspace writes are final: the panel
// refreshes then, on the event the view already subscribes to. Guessing a window
// from cursor movement refreshed the tree mid-run, on state the run was still
// changing, and missed the writes that landed after the guess.
const TERMINAL_RUN_EVENT_TYPES = new Set(['run.succeeded', 'run.failed', 'run_cancelled'])

const unsubscribeChatActions = chat.$onAction(({ name, args, after }) => {
  if (name !== 'processDurableEvent') return
  after(() => {
    const event = args[0] as DurableEvent | undefined
    if (!event) return
    const panelVisible =
      chat.currentConversation?.id === event.conversation_id &&
      (artifacts.treeEntriesByConversation.has(event.conversation_id) || conversationFilesOpen.value)
    if (event.type === 'workspace.file_synced') {
      const payload = event.payload as { workspace_path?: unknown } | undefined
      const workspacePath = typeof payload?.workspace_path === 'string' ? payload.workspace_path : null
      if (workspacePath) {
        artifacts.recordSyncedPath(event.conversation_id, workspacePath)
      }
      if (panelVisible) {
        refreshActiveWorkspaceTree(event.conversation_id)
      }
      return
    }
    if (TERMINAL_RUN_EVENT_TYPES.has(event.type) && panelVisible) {
      refreshActiveWorkspaceTree(event.conversation_id)
      void artifacts.loadConversation(event.conversation_id)
    }
  })
})

const pendingSubmissionId = computed(() => {
  const conversationId = chat.currentConversation?.id
  if (!conversationId) return null
  return [...chat.pendingRequests.entries()].find(
    ([, pending]) => pending.conversation_id === conversationId,
  )?.[0] ?? [...chat.pendingToolRequests.entries()].find(
    ([, pending]) => pending.conversation_id === conversationId,
  )?.[0] ?? null
})

async function loadHistory() {
  isLoadingConversations.value = true
  historyLoadFailed.value = false
  chat.error = null
  await chat.getConversations()
  historyLoadFailed.value = chat.error !== null
  isLoadingConversations.value = false
}

async function loadConversationFromRoute() {
  const generation = ++routeLoadGeneration
  chat.deselectConversation()
  conversationFilesOpen.value = false
  const id = route.name === 'conversation' && typeof route.params.conversationId === 'string'
    ? route.params.conversationId
    : null
  isLoadingConversation.value = Boolean(id)
  if (!id) return
  // Router params are decoded; separators must never become API path segments.
  if (!/^[A-Za-z0-9_-]+$/.test(id)) {
    chat.error = 'Invalid conversation link.'
    isLoadingConversation.value = false
    return
  }
  try {
    await chat.loadConversation(id)
    if (generation !== routeLoadGeneration) return
    const projectId = chat.currentConversation?.project_id
    if (projectId && projectId !== projects.currentProjectId) {
      if (projects.selectProject(projectId)) {
        await connectors.loadProjectContext(projectId)
      }
    }
    if (chat.currentConversation?.id === id) await artifacts.loadConversation(id)
  } finally {
    if (generation === routeLoadGeneration) isLoadingConversation.value = false
  }
}

watch(() => [route.name, route.params.conversationId], () => {
  if (routeReady.value) routeLoad = loadConversationFromRoute()
})

async function createAndOpenConversation(newTitle: string): Promise<string | null> {
  const origin = route.fullPath
  const generation = routeLoadGeneration
  isCreatingConversation.value = true
  chat.error = null
  try {
    const conv = await chat.createConversation(newTitle, projects.currentProjectId)
    // A pending creation must not navigate away from a newer browser location.
    if (!conv || disposed || route.fullPath !== origin || generation !== routeLoadGeneration) return null
    await router.push({ name: 'conversation', params: { conversationId: conv.id } })
    await nextTick()
    await routeLoad
    return chat.currentConversation?.id === conv.id ? conv.id : null
  } finally {
    isCreatingConversation.value = false
  }
}

async function handleCreateConversation(newTitle: string) {
  if (navigationBusy.value) return
  await createAndOpenConversation(newTitle)
}

async function handleSelectConversation(id: string) {
  if (navigationBusy.value || id === chat.currentConversation?.id) return
  const generation = routeLoadGeneration
  // Lazy route resolution can finish after another composer interaction.
  isLoadingConversation.value = true
  try {
    await router.push({ name: 'conversation', params: { conversationId: id } })
  } finally {
    if (generation === routeLoadGeneration) isLoadingConversation.value = false
  }
}

const activeAttachments = computed(() => {
  const conversationId = chat.currentConversation?.id
  return conversationId ? attachmentsByConversation.value.get(conversationId) ?? [] : []
})

function updateAttachment(
  conversationId: string,
  key: string,
  patch: Partial<ComposerAttachment>,
) {
  const list = attachmentsByConversation.value.get(conversationId)
  if (!list) return
  attachmentsByConversation.value.set(
    conversationId,
    list.map((item) => (item.key === key ? { ...item, ...patch } : item)),
  )
}

async function uploadSingleAttachment(conversationId: string, key: string, file: File) {
  try {
    const created = await artifacts.uploadFile(conversationId, file, key)
    updateAttachment(conversationId, key, {
      state: 'ready',
      artifactId: created.id,
      error: undefined,
    })
  } catch (err) {
    const message = err instanceof Error ? err.message : 'Failed to upload file.'
    updateAttachment(conversationId, key, {
      state: 'failed',
      error: message,
    })
  }
}

async function handleUploadFiles(files: File[]) {
  if (navigationBusy.value || chat.currentConversationReadOnly || !files.length) return
  const conversationId = chat.currentConversation?.id
    ?? await createAndOpenConversation('New Conversation')
  if (!conversationId) return

  const existing = attachmentsByConversation.value.get(conversationId) ?? []
  const entries: Array<{ key: string; file: File; chip: ComposerAttachment }> = files.map((file) => {
    const key = generateRequestId()
    pendingFilesByKey.set(key, file)
    return {
      key,
      file,
      chip: {
        key,
        name: file.name,
        size: file.size,
        state: 'uploading',
      },
    }
  })
  attachmentsByConversation.value.set(
    conversationId,
    [...existing, ...entries.map((entry) => entry.chip)],
  )
  for (const entry of entries) {
    void uploadSingleAttachment(conversationId, entry.key, entry.file)
  }
}

function handleRemoveAttachment(key: string) {
  const conversationId = chat.currentConversation?.id
  pendingFilesByKey.delete(key)
  if (!conversationId) return
  const list = attachmentsByConversation.value.get(conversationId)
  if (!list) return
  attachmentsByConversation.value.set(
    conversationId,
    list.filter((item) => item.key !== key),
  )
}

function handleRetryAttachment(key: string) {
  const conversationId = chat.currentConversation?.id
  const file = pendingFilesByKey.get(key)
  if (!conversationId || !file) return
  updateAttachment(conversationId, key, { state: 'uploading', error: undefined })
  void uploadSingleAttachment(conversationId, key, file)
}

async function handleSend(content: string, options?: {
  enableTools: boolean
  connectorSelections?: ConnectorSelections
  artifactIds?: string[]
}) {
  // Every composer send travels through one durable admission path. The server
  // decides whether the text answers an open clarification or queues a new
  // turn; the browser never guesses the route. Only navigation or read-only
  // scope blocks a plain-text send.
  if (navigationBusy.value || chat.currentConversationReadOnly) return
  chat.error = null

  const conversationId = chat.currentConversation?.id
    ?? await createAndOpenConversation('New Conversation')
  if (conversationId) {
    const sentIds = new Set(options?.artifactIds ?? [])
    const chipList = attachmentsByConversation.value.get(conversationId) ?? []
    const messageAttachments: MessageAttachment[] = sentIds.size > 0
      ? chipList
          .filter((item) => item.artifactId && sentIds.has(item.artifactId))
          .map((item) => ({
            id: item.artifactId as string,
            name: item.name,
            size_bytes: item.size,
            status: 'ready',
          }))
      : []
    await chat.submitMessage(content, conversationId, {
      ...options,
      ...(messageAttachments.length ? { attachments: messageAttachments } : {}),
    })
    if (!chat.error) {
      if (sentIds.size > 0) {
        const list = attachmentsByConversation.value.get(conversationId) ?? []
        const remaining = list.filter((item) => !item.artifactId || !sentIds.has(item.artifactId))
        for (const item of list) {
          if (item.artifactId && sentIds.has(item.artifactId)) {
            pendingFilesByKey.delete(item.key)
          }
        }
        attachmentsByConversation.value.set(conversationId, remaining)
        void artifacts.loadConversation(conversationId)
      }
    }
  }
}

// A run that has reached an end has nothing left to stop, and a run that has
// no id was never submitted: offering cancel for either would be a control
// that does nothing. The statuses here are the same ones the card still
// calls live, so the control and the card never disagree about a run.
const activeRunId = computed(() => {
  const conversationId = chat.currentConversation?.id
  if (!conversationId) return null
  const card = chat.runCards.get(conversationId)
  if (!card?.run_id) return null
  return ['queued', 'running', 'paused'].includes(card.status)
    ? card.run_id
    : null
})

async function handleCancelRun() {
  // Deliberately not guarded by `conversationBusy`. Stopping a run is what a
  // person does while one is streaming. The store owns what a cancellation leaves
  // behind - the fence, the card, and the reason a turn has no answer.
  const runId = activeRunId.value
  if (!runId) return
  await chat.cancelRun(runId)
}

// The task card belongs to the run this conversation is showing, however that
// run got here: from a stream, a reconnect, or a reload's snapshot. The store
// folds both into the same view, so the card never restarts the task and never
// shows a second copy of it.
const taskCard = computed(() => {
  const conversationId = chat.currentConversation?.id
  const runCard = conversationId ? chat.runCards.get(conversationId) : null
  const runId = runCard?.run_id
  return runId ? taskProgress.cards.get(runId) : null
})
// The composer's plain-text answer targets the open clarification on the
// current run; the server binds it to that request. Explicit buttons keep
// their own request-bound path.
const clarificationReplyContext = computed(
  () =>
    (Boolean(taskCard.value) && taskCard.value?.pendingDecision?.kind === 'clarification') ||
    (Boolean(laneV6Card.value?.progress?.pending_decision_id) &&
      laneV6Card.value?.decisionBinding?.request?.kind === 'clarification'),
)
const conversationTaskCards = computed(() => {
  const runIds = new Set([
    ...chat.messages.map((message) => message.run_id).filter(Boolean),
    ...conversationOperations.value.map((operation) => operation.run_id),
    taskCard.value?.runId,
  ])
  return [...taskProgress.cards.values()].filter((card) => runIds.has(card.runId))
})
// 19D: the folded v6 surfaces, read from the stores' NAMED linkage — a v6
// task card belongs to this conversation only when the chat store's lane
// linkage NAMES that run→task pair (durable ids the snapshot read and the
// event envelopes carried; nothing here guesses an association).
const laneTaskId = computed(() => {
  const conversationId = chat.currentConversation?.id
  const runCard = conversationId ? chat.runCards.get(conversationId) : null
  return conversationId ? chat.taskLaneFor(conversationId, runCard?.run_id ?? null) : null
})
const v6TaskCards = computed(() => {
  const conversationId = chat.currentConversation?.id
  if (!conversationId) return []
  return [...taskProgress.cardsV2.values()].filter(
    (card) =>
      chat.taskLaneFor(conversationId, card.origin_run_id) === card.task_id ||
      chat.taskLaneFor(conversationId, card.current_run_id) === card.task_id,
  )
})
// 19D fix 1 (finding 5): the RunCard gets the v6 card for the lane its audit
// entry is filed under — the chat store's NAMED linkage (taskLaneFor) picks
// the card whose durable task id it names; nothing guesses an association.
const laneV6Card = computed(() => {
  const taskId = laneTaskId.value
  if (!taskId) return null
  return v6TaskCards.value.find((card) => card.task_id === taskId) ?? null
})
// The composer stays open while a run streams or waits: the next event may
// depend on this answer (an open clarification), and a composer that waits
// for the stream waits for the answer. Only navigation or read-only scope
// blocks it. The server decides whether the text answers an open clarification
// or queues a new turn.
const composerBlocked = computed(
  () =>
    navigationBusy.value || chat.currentConversationReadOnly,
)
watch(
  (): [string, boolean] => [taskCard.value?.runId ?? '', chat.currentConversationReadOnly],
  ([runId, readOnly]) => {
    if (runId) taskProgress.markReadOnly(runId, readOnly)
  },
)

async function handleDecisionRespond(action: string, answer: string | null): Promise<void> {
  const card = taskCard.value
  if (!card) return
  // A click only ever sends the command bound to the card's own request,
  // revision and digest; the store refuses one it cannot bind.
  const command = taskProgress.buildCommand(card.runId, action, answer)
  if (!command) return
  await taskProgress.submitTaskDecision(card.runId, command)
}

async function handleTimelineDecisionRespond(runId: string, action: string, answer: string | null): Promise<void> {
  if (taskCard.value?.runId !== runId) return
  await handleDecisionRespond(action, answer)
}

async function handleTimelineDecisionRespondV6(taskId: string, action: string, answer: string | null): Promise<void> {
  // 19D: the v6 sibling — the SAME maintained door (taskProgress.submitTaskDecisionV2
  // → services/api.ts:200 → POST /tasks/{task_id}/decisions). The command is
  // built ONLY from the card's hydrated decision binding, so a card whose
  // binding is missing or stale builds NOTHING: no post, no invented session
  // identity, no reused request id.
  const command = taskProgress.v6CommandFor(taskId, action, answer)
  if (!command) return
  await taskProgress.submitTaskDecisionV2(taskId, command)
  const conversationId = chat.currentConversation?.id
  const updated = taskProgress.cardsV2.get(taskId)
  if (conversationId && updated?.lastResult?.resuming_run_id) {
    chat.resumeConversationStream?.(conversationId, updated.lastResult.resuming_run_id)
  }
}

async function handleResumeConnector(): Promise<void> {
  const conversationId = chat.currentConversation?.id
  const card = conversationId ? chat.runCards.get(conversationId) : null
  const blocker = card?.connector_blocker
  if (!conversationId || !card?.run_id || !blocker || !canResumeConnector.value || connectorActionBusy.value) return
  connectorActionBusy.value = true
  chat.error = null
  try {
    await runsApi.resumeConnector(card.run_id, {
      blocker_id: blocker.id,
      request_id: blocker.request_id,
      expected_configuration_digest: blocker.configuration_digest,
    })
    await chat.loadConversation(conversationId)
  } catch {
    chat.error = 'This Connector wait could not be resumed. Reload the conversation and check its setup.'
  } finally {
    connectorActionBusy.value = false
  }
}

async function handleDismissConnector(): Promise<void> {
  const conversationId = chat.currentConversation?.id
  const card = conversationId ? chat.runCards.get(conversationId) : null
  const blocker = card?.connector_blocker
  if (!conversationId || !card?.run_id || !blocker || connectorActionBusy.value) return
  connectorActionBusy.value = true
  chat.error = null
  try {
    await runsApi.dismissConnector(card.run_id, { blocker_id: blocker.id })
    await chat.loadConversation(conversationId)
  } catch {
    chat.error = 'This Connector wait could not be cancelled. Reload the conversation and try again.'
  } finally {
    connectorActionBusy.value = false
  }
}

function handleSetupConnector(): void {
  void router.push({ name: 'connectors' })
}

async function handleResubmitConnector(): Promise<void> {
  const conversationId = chat.currentConversation?.id
  const card = conversationId ? chat.runCards.get(conversationId) : null
  const blocker = card?.connector_blocker
  if (!conversationId || !card?.run_id || !blocker || connectorActionBusy.value) return
  const original = chat.messages.find((message) => message.role === 'user' && message.run_id === card.run_id)?.content
  const draft = original || (blocker.connector_kind === 'aws'
    ? 'Check storage for the selected S3 bucket.'
    : 'Please retry my request using the current connector setup.')
  connectorActionBusy.value = true
  chat.error = null
  try {
    await runsApi.dismissConnector(card.run_id, { blocker_id: blocker.id })
    await chat.loadConversation(conversationId)
    composerDraft.value = draft
  } catch {
    chat.error = 'The request could not be moved to the composer. Reload the conversation and try again.'
  } finally {
    connectorActionBusy.value = false
  }
}

async function handleHomePromptFocus(): Promise<void> {
  if (
    pendingHomeStart ||
    isCreatingConversation.value ||
    isLoadingConversation.value ||
    chat.currentConversation
  ) return
  if (!routeReady.value) {
    pendingHomeStart = true
    try {
      await routeReadyPromise
    } finally {
      pendingHomeStart = false
    }
  }
  if (disposed || navigationBusy.value || chat.currentConversation || route.name !== 'chat') return
  const conversationId = await createAndOpenConversation('New Conversation')
  const typed = homePromptText.value
  homePromptText.value = ''
  if (!conversationId) return
  if (typed) {
    composerDraft.value = typed
  }
  await nextTick()
  await chatInputRef.value?.focusInput()
}

function handleComposerDraftConsumed(): void {
  composerDraft.value = null
}

function dismissError() {
  chat.error = null
  historyLoadFailed.value = false
}

async function handleRetrySubmission() {
  if (chat.currentConversationReadOnly) return
  const requestId = pendingSubmissionId.value
  if (!requestId) return
  if (chat.pendingRequests.has(requestId)) await chat.retrySubmission(requestId)
  else await chat.retryToolSubmission(requestId)
}

function handleDownloadArtifact(artifactId: string, name: string) {
  void artifacts.download(artifactId, name)
}

function handleSelectFile(conversationId: string, artifactId: string) {
  void artifacts.selectFile(conversationId, artifactId)
}

function handleOpenAttachment(artifactId: string) {
  const conversationId = chat.currentConversation?.id
  if (!conversationId) return
  conversationFilesOpen.value = true
  void artifacts.selectFile(conversationId, artifactId, { toggle: false })
}

function handleReadMoreFile(conversationId: string, artifactId: string) {
  void artifacts.readMore(conversationId, artifactId)
}

function handleDeleteFile(conversationId: string, artifactId: string) {
  if (chat.currentConversationReadOnly) return
  const file = artifacts.byConversation.get(conversationId)?.find((item) => item.id === artifactId)
  if (!file || !window.confirm(`Delete saved file “${file.name}”?`)) return
  void artifacts.deleteArtifact(conversationId, artifactId)
}

function handleNavigateTree(conversationId: string, path: string) {
  void artifacts.loadTree(conversationId, path)
}

function handleLoadMoreTree(conversationId: string) {
  void artifacts.loadMoreTree(conversationId)
}

function handleSelectTreeFile(conversationId: string, path: string) {
  void artifacts.selectTreeFile(conversationId, path)
}

function handleReadMoreSlice(conversationId: string) {
  void artifacts.readMoreSlice(conversationId)
}

function handleDownloadTreeFile(conversationId: string, path: string, name: string) {
  void artifacts.downloadTreeFile(conversationId, path, name)
}

function registerTreeFile(conversationId: string, path: string) {
  if (chat.currentConversationReadOnly) return
  void artifacts.registerWorkspaceFile(conversationId, path).then((artifact) => {
    // The register door returns the summary it persisted: its workspace_path is
    // the normalized path, and its created_at is the proven instant the mapping
    // became true. No clock here — the same fields a reload seeds from.
    if (artifact) recordRegisteredPath(conversationId, artifact.id, artifact.workspace_path ?? path, artifact.created_at)
  })
}

function toggleConversationFiles() {
  conversationFilesOpen.value = !conversationFilesOpen.value
}

function handleCancelOperation(runId: string) {
  if (activeRunId.value === runId) void chat.cancelRun(runId)
}

async function handleArchiveConversation(conversationId: string): Promise<void> {
  archiveDialogError.value = null
  chat.error = null
  try {
    await chat.archiveConversation(conversationId)
  } catch {
    archiveDialogError.value = chat.error ?? 'The conversation could not be archived. Reload and try again.'
  }
}

async function handleShowArchivedConversations(): Promise<void> {
  archiveDialogError.value = null
  chat.error = null
  archivedConversationsOpen.value = true
  archivedConversationsLoading.value = true
  await chat.loadArchivedConversations()
  archiveDialogError.value = chat.error
  archivedConversationsLoading.value = false
}

async function handleOpenArchivedConversation(conversationId: string): Promise<void> {
  archivedConversationsOpen.value = false
  if (route.name === 'conversation' && route.params.conversationId === conversationId) {
    await chat.loadConversation(conversationId)
    if (chat.currentConversation?.id === conversationId) await artifacts.loadConversation(conversationId)
    return
  }
  await router.push({ name: 'conversation', params: { conversationId } })
}

async function handleRestoreConversation(conversationId: string): Promise<void> {
  restoringConversationId.value = conversationId
  archiveDialogError.value = null
  try {
    await chat.restoreConversation(conversationId)
  } catch {
    archiveDialogError.value = chat.error ?? 'The conversation could not be restored. Reload and try again.'
  } finally {
    restoringConversationId.value = null
  }
}

async function goToProjectRestore(projectId: string | undefined): Promise<void> {
  if (!projectId) return
  await projects.loadArchivedProjects()
  archivedConversationsOpen.value = false
  await router.push({ name: 'project-settings', params: { projectId } })
}

async function handleRestoreProject(projectId: string): Promise<void> {
  restoringConversationId.value = projectId
  try {
    await goToProjectRestore(projectId)
  } finally {
    restoringConversationId.value = null
  }
}

async function handleRestoreCurrentConversation(): Promise<void> {
  const conversation = chat.currentConversation
  if (!conversation || chat.currentConversationReadOnly === false) return
  if (conversation.project_archived_at) {
    await goToProjectRestore(conversation.project_id)
    return
  }
  if (conversation.archived_at) await handleRestoreConversation(conversation.id)
}

// The composer's selector names a profile; the store decides what the next
// turn uses. A run that already exists keeps its own provider either way.
function handleSelectProfile(profileId: string | null, fallbackIds: string[]) {
  chat.selectProfile(profileId, fallbackIds)
}

// Choosing a mode is a preference change and nothing else: it saves the
// account's choice and sends no run command, so a pending decision stays
// exactly as it was asked.
async function handleChooseMode(mode: AgentMode) {
  if (agentMode.submissionBlocked) return
  await agentMode.save(mode)
}

async function handleSelectProject(projectId: string) {
  if (
    !routeReady.value ||
    isCreatingConversation.value ||
    isLoadingConversation.value ||
    projectId === projects.currentProjectId
  ) return
  if (!projects.selectProject(projectId)) return
  const conversationProjectId = chat.currentConversation?.project_id
  projectCreationError.value = null
  chat.deselectConversation()
  await connectors.loadProjectContext(projectId)
  if (route.name === 'conversation' && conversationProjectId !== projectId) {
    await router.replace({ name: 'chat' })
  }
}

async function handleCreateProject(name: string) {
  if (projectCreating.value) return
  projectCreating.value = true
  projectCreationError.value = null
  try {
    const project = await projects.createProject(name)
    chat.deselectConversation()
    if (route.name !== 'chat') await router.replace({ name: 'chat' })
    await connectors.loadProjectContext(project.id)
  } catch {
    projectCreationError.value = projects.error ?? 'Failed to create project'
  } finally {
    projectCreating.value = false
  }
}

onMounted(async () => {
  try {
    // What this installation offers is part of being able to answer at all, so
    // it is loaded when the page is. A missing catalog is stated by the store
    // rather than guessed at here, and the next turn simply names no profile.
    await chat.loadModelProfiles()
    // The account's execution mode belongs to whoever is signed in, and a page
    // reload can carry a token without an in-memory user: the preference is read
    // again from the account rather than kept in the browser.
    if (auth.token) await agentMode.load()
    await projects.initialize()
    await connectors.initialize(projects.currentProjectId)
    await loadHistory()
    if (disposed) return
    routeReady.value = true
    if (route.name === 'conversation') {
      routeLoad = loadConversationFromRoute()
      await routeLoad
    }
  } finally {
    resolveRouteReady?.()
  }
})

onBeforeUnmount(() => {
  unsubscribeChatActions()
  pendingFilesByKey.clear()
  disposed = true
  routeReady.value = false
  resolveRouteReady?.()
  routeLoadGeneration += 1
  chat.deselectConversation()
})
</script>

<template>
  <AppLayout
    :title="title"
    :is-streaming="chat.isStreaming"
    :username="auth.user?.username ?? null"
    :conversations="projectConversations"
    :current-conversation-id="chat.currentConversation?.id ?? null"
    :show-conversation-files="Boolean(chat.currentConversation)"
    :conversation-files-open="conversationFilesOpen"
    :conversation-file-count="conversationFileCount"
    :busy="navigationBusy"
    :projects="projects.projects"
    :current-project-id="projects.currentProjectId"
    :create-project-error="projectCreationError"
    :project-creating="projectCreating"
    @create-conversation="handleCreateConversation"
    @select-conversation="handleSelectConversation"
    @archive-conversation="handleArchiveConversation"
    @show-archived-conversations="handleShowArchivedConversations"
    @select-project="handleSelectProject"
    @create-project="handleCreateProject"
    @toggle-conversation-files="toggleConversationFiles"
  >
    <div class="flex min-h-0 min-w-0 flex-1 flex-row">
      <div
        class="min-h-0 min-w-0 flex-1 flex-col"
        :class="conversationFilesOpen && chat.currentConversation ? 'hidden md:flex' : 'flex'"
      >
        <!-- Error banner lives outside the stream's scrolling content so a
             failure never disappears below the history. -->
        <div v-if="chat.error" class="shrink-0 px-4 pt-4 md:px-6">
          <Alert variant="destructive">
            <AlertTitle>Something went wrong</AlertTitle>
            <AlertDescription>{{ chat.error }}</AlertDescription>
            <div class="mt-3 flex gap-2">
              <Button
                v-if="historyLoadFailed"
                size="sm"
                @click="loadHistory"
              >
                Retry
              </Button>
              <Button size="sm" variant="outline" @click="dismissError">
                Dismiss
              </Button>
            </div>
          </Alert>
        </div>

        <div class="flex min-h-0 flex-1 flex-col" data-testid="chat-main">
      <section
        v-if="chat.currentConversation && chat.currentConversationReadOnly"
        class="mx-4 mt-4 flex shrink-0 flex-wrap items-center justify-between gap-3 rounded-lg border border-border bg-card p-3 md:mx-6"
        data-testid="archived-conversation-banner"
        aria-label="Archived conversation status"
      >
        <p class="text-sm text-muted-foreground">
          <template v-if="chat.currentConversation.project_archived_at">
            {{ chat.currentConversation.project_name || 'This project' }} is archived. Restore the project before continuing work.
          </template>
          <template v-else-if="chat.currentConversation.archived_at">
            This conversation is archived. Restore it to continue working; its saved resources are unchanged.
          </template>
          <template v-else>
            Conversation status could not be confirmed. This history is read-only until it can be checked.
          </template>
        </p>
        <Button
          v-if="chat.currentConversation.project_archived_at"
          type="button"
          variant="outline"
          @click="handleRestoreCurrentConversation"
        >
          Restore project
        </Button>
        <Button
          v-else-if="chat.currentConversation.archived_at"
          type="button"
          variant="outline"
          @click="handleRestoreCurrentConversation"
        >
          Restore conversation
        </Button>
      </section>
      <!-- Run card shows durable progress for the current conversation.
           Cancel lives beside the run it names, and only while that run can
           still be stopped - a run that reached an end has nothing left to
           stop, and offering it would be a control that does nothing. -->
      <div v-if="chat.currentConversation && chat.runCards.has(chat.currentConversation.id)" class="shrink-0 px-4 pt-4">
        <RunCard
          :card="chat.runCards.get(chat.currentConversation.id)!"
          :task="taskCard"
          :read-only="chat.currentConversationReadOnly"
          :has-actions="Boolean(pendingSubmissionId || (activeRunId && chat.runCards.get(chat.currentConversation.id)!.kind !== 'tool') || chat.runCards.get(chat.currentConversation.id)!.connector_blocker)"
          :can-resume-connector="canResumeConnector"
          :connector-action-busy="connectorActionBusy"
          :lane-task-id="laneTaskId"
          :card-v2="laneV6Card"
          @resume-connector="handleResumeConnector"
          @analysis-resumed="run => { if (chat.currentConversation?.id === run.conversation_id) void chat.loadConversation(run.conversation_id) }"
          @dismiss-connector="handleDismissConnector"
          @setup-connector="handleSetupConnector"
          @resubmit-connector="handleResubmitConnector"
          @respond="handleDecisionRespond"
        >
          <Button
            v-if="pendingSubmissionId"
            variant="ghost"
            size="icon-sm"
            :disabled="chat.currentConversationReadOnly"
            aria-label="Retry submission"
            title="Retry submission"
            @click="handleRetrySubmission"
          >
            <Icon name="refresh" />
          </Button>
          <Button
            v-if="activeRunId && chat.runCards.get(chat.currentConversation.id)!.kind !== 'tool'"
            size="icon-sm"
            variant="ghost"
            class="text-destructive hover:text-destructive"
            aria-label="Cancel run"
            title="Cancel run"
            @click="handleCancelRun"
          >
            <Icon name="times" />
          </Button>
        </RunCard>
      </div>
      <!-- The stream/composer components own their data-testid hooks. -->
      <ChatStream
        :messages="chat.messages"
        :operations="conversationOperations"
        :tasks="conversationTaskCards"
        :tasks-v2="v6TaskCards"
        :active-task-run-id="taskCard?.runId"
        :read-only="chat.currentConversationReadOnly"
        :is-streaming="chat.isStreaming"
        :can-resume="Boolean(chat.currentConversation) && !chat.isStreaming && !activeRunId && !pendingSubmissionId"
        :is-home="isHome"
        :home-prompt="homePromptText"
        @download="handleDownloadArtifact"
        @select-attachment="handleOpenAttachment"
        @cancel="handleCancelOperation"
        @resumed="run => { if (chat.currentConversation?.id === run.conversation_id) void chat.loadConversation(run.conversation_id) }"
        @respond="handleTimelineDecisionRespond"
        @respond-v6="handleTimelineDecisionRespondV6"
        @update:home-prompt="homePromptText = $event"
        @start-conversation="handleHomePromptFocus"
      />
      <ChatInput
        v-if="!isHome"
        ref="chatInputRef"
        :disabled="composerBlocked"
        :selection-disabled="chat.isSubmitting"
        :mode-submission-disabled="agentMode.submissionBlocked"
        :reply-context="clarificationReplyContext"
        :profiles="chat.modelProfiles?.profiles ?? []"
        :default-profile-id="chat.modelProfiles?.default_profile_id ?? null"
        :selected-profile-id="chat.selectedProfileId"
        :fallback-ids="chat.selectedFallbackIds"
        :catalog-error="chat.profileError"
        :capabilities="connectors.capabilities"
        :connectors="connectors.connectors"
        :draft-content="composerDraft"
        :default-connector-ids="{
          brave: connectors.defaults.brave?.connector_id ?? undefined,
          tavily: connectors.defaults.tavily?.connector_id ?? undefined,
        }"
        :submission-error="chat.error"
        :attachments="activeAttachments"
        @send="handleSend"
        @upload="handleUploadFiles"
        @remove-attachment="handleRemoveAttachment"
        @retry-attachment="handleRetryAttachment"
        @select="handleSelectProfile"
        @draft-consumed="handleComposerDraftConsumed"
      >
        <template #mode>
          <AgentModeSelector :mode="agentMode.mode" :pending-mode="agentMode.pendingMode"
            :revision="agentMode.revision" :loading="agentMode.loading" :saving="agentMode.saving"
            :conflict="agentMode.conflict" :blocked="agentMode.submissionBlocked" :message="agentMode.error"
            @choose="handleChooseMode" />
        </template>
      </ChatInput>
        </div>
      </div>

      <aside
        v-if="conversationFilesOpen && chat.currentConversation"
        id="conversation-files-panel"
        data-testid="conversation-files-panel"
        aria-label="Conversation files"
        class="flex min-h-0 w-full min-w-0 shrink-0 flex-col bg-background md:w-[min(28rem,45%)] md:border-l md:border-border"
      >
        <div class="flex shrink-0 items-start justify-between gap-3 border-b border-border px-5 py-4 text-left">
          <div class="min-w-0">
            <h2 class="font-semibold text-foreground">Conversation files</h2>
            <p class="mt-1 text-sm text-muted-foreground">
              Files saved during this conversation.
            </p>
          </div>
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            class="shrink-0 text-muted-foreground hover:text-foreground"
            aria-label="Close"
            @click="conversationFilesOpen = false"
          >
            <Icon name="times" />
          </Button>
        </div>
        <ConversationFiles
          :conversation-id="chat.currentConversation.id"
          :read-only="chat.currentConversationReadOnly"
          :workspace="conversationWorkspace"
          :files="conversationFiles"
          :loading="artifacts.loadingConversation === chat.currentConversation.id"
          :loading-more="artifacts.loadingMoreConversation === chat.currentConversation.id"
          :error="artifacts.error"
          :next-cursor="artifacts.nextCursor.get(chat.currentConversation.id) ?? null"
          :selected-artifact-id="selectedArtifactId"
          :selected-content="selectedFileRead?.content ?? null"
          :selected-next-offset="selectedFileRead?.next_offset ?? null"
          :reading-artifact-id="artifacts.readingArtifactId"
          :deleting-artifact-id="artifacts.deletingArtifactId"
          :tree-path="artifacts.treePathByConversation.get(chat.currentConversation.id) ?? '.'"
          :tree-entries="artifacts.treeEntriesByConversation.get(chat.currentConversation.id) ?? []"
          :tree-loading="artifacts.loadingTreeConversation === chat.currentConversation.id"
          :tree-loading-more="artifacts.loadingMoreTreeConversation === chat.currentConversation.id"
          :tree-error="artifacts.treeError"
          :tree-next-cursor="artifacts.treeNextCursorByConversation.get(chat.currentConversation.id) ?? null"
          :selected-tree-path="artifacts.selectedTreePathByConversation.get(chat.currentConversation.id) ?? null"
          :selected-slice="artifacts.sliceByConversation.get(chat.currentConversation.id) ?? null"
          :reading-tree-path="artifacts.readingTreePath"
          :registering-path="artifacts.registeringPath"
          :synced-paths="syncedWorkspacePaths"
          :artifact-paths="conversationArtifactPaths"
          @load-more="artifacts.loadMore"
          @select-file="handleSelectFile"
          @read-more="handleReadMoreFile"
          @download-file="handleDownloadArtifact"
          @delete-file="handleDeleteFile"
          @navigate-tree="handleNavigateTree"
          @load-more-tree="handleLoadMoreTree"
          @select-tree-file="handleSelectTreeFile"
          @read-more-slice="handleReadMoreSlice"
          @download-tree-file="handleDownloadTreeFile"
          @register-tree-file="registerTreeFile"
        />
      </aside>
    </div>

    <ArchivedConversationsDialog
      v-if="archivedConversationsOpen"
      :open="archivedConversationsOpen"
      :conversations="chat.archivedConversations"
      :loading="archivedConversationsLoading"
      :restoring-id="restoringConversationId"
      :error="archiveDialogError"
      @update:open="archivedConversationsOpen = $event"
      @open-conversation="handleOpenArchivedConversation"
      @restore-conversation="handleRestoreConversation"
      @restore-project="handleRestoreProject"
    />
  </AppLayout>
</template>
