import { readFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

import { describe, it, expect, beforeEach, vi } from 'vitest'
import { nextTick } from 'vue'
import { mountWithRouter } from './helpers/mountWithRouter'
import ChatView from '@/views/ChatView.vue'
import ProfileView from '@/views/ProfileView.vue'
import { useAuthStore } from '@/stores/auth'
import { useAgentModeStore } from '@/stores/agentMode'
import { useChatStore } from '@/stores/chat'
import { useTaskProgressStore } from '@/stores/taskProgress'
import { useConnectorsStore } from '@/stores/connectors'
import api, { artifactsApi, connectorsApi, conversationsApi, projectsApi, runsApi, taskDecisionApi, workspaceApi } from '@/services/api'
import type { ArtifactSummary, Conversation, RunCard as RunCardType, ToolOperationSummary } from '@/types'
import { useProjectsStore } from '@/stores/projects'
import {
  apiError,
  fixtureConversations,
  fixtureUser,
  healthyChatApiGet,
} from './helpers/chatFixtures'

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
  // The view reaches the durable endpoints only through a run's card:
  // cancelling asks, and the read answers with what the cancellation left.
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
  },
  taskDecisionApi: { submit: vi.fn() },
  artifactsApi: { upload: vi.fn(), list: vi.fn(), download: vi.fn(), delete: vi.fn() },
  workspaceApi: {
    get: vi.fn().mockResolvedValue({
      data: {
        workspace: {
          id: 'workspace-c1', conversation_id: 'c1', project_id: 'project-1',
          schema_version: 1,
          storage_id: 'storage-1', status: 'available', created_at: '',
          quota: { committed_bytes: 0, committed_count: 0, reserved_bytes: 0, reserved_count: 0, max_bytes: 1000, max_count: 10 },
        },
        files: { items: [], next_cursor: null },
      },
    }),
    readFile: vi.fn(),
    getTree: vi.fn(),
    readSlice: vi.fn(),
    downloadPath: vi.fn(),
    registerArtifact: vi.fn(),
  },
}))

const mockApi = vi.mocked(api)
const mockProjectsApi = vi.mocked(projectsApi)
const mockConversationsApi = vi.mocked(conversationsApi)
const mockConnectorsApi = vi.mocked(connectorsApi)
const mockRunsApi = vi.mocked(runsApi)
const mockWorkspaceApi = vi.mocked(workspaceApi)
const mockArtifactsApi = vi.mocked(artifactsApi)
const mockDecisionApi = vi.mocked(taskDecisionApi)

const wait = 3000

function findByText(
  wrapper: { findAll(selector: string): Array<{ text(): string }> },
  text: string,
) {
  return wrapper.findAll('button').find((b) => b.text().includes(text))
}

const panelArtifactSummary = {
  id: 'artifact-run-1',
  sha256: 'e'.repeat(64),
  size_bytes: 64,
  media_type: 'text/markdown',
  conversation_id: 'c1',
  project_id: 'project-1',
  name: 'report.md',
  source: 'workspace_register',
  status: 'ready' as const,
  created_at: '2026-10-20T12:00:00Z',
  mutability: 'immutable' as const,
}

// The operation record is the durable source: the API persists the tool's
// result (`WorkspaceRegisterArtifactResult` / `WorkspaceMoveResult`), and the
// operation read projects it back to this view.
function registerOperation(
  id: string,
  runId: string,
  createdAt: string,
  path: string,
  artifactId: string,
  artifacts: ToolOperationSummary['artifacts'] = [panelArtifactSummary],
): ToolOperationSummary {
  return {
    id,
    run_id: runId,
    conversation_id: 'c1',
    logical_call_id: id,
    capability_id: 'workspace_register_artifact',
    capability_version: '1.0.0',
    manifest_digest: 'a'.repeat(64),
    status: 'succeeded',
    error_code: null,
    error: null,
    result: {
      path,
      artifact_id: artifactId,
      name: 'report.md',
      media_type: 'text/markdown',
      size_bytes: 64,
      sha256: 'e'.repeat(64),
      kind: 'analysis_output',
      source: 'workspace_register',
      status: 'ready',
    },
    artifacts,
    attempts: [],
    created_at: createdAt,
    updated_at: createdAt,
    finished_at: createdAt,
  }
}

function moveOperation(
  id: string,
  runId: string,
  createdAt: string,
  srcPath: string,
  dstPath: string,
): ToolOperationSummary {
  return {
    id,
    run_id: runId,
    conversation_id: 'c1',
    logical_call_id: id,
    capability_id: 'workspace_fs',
    capability_version: '1.0.0',
    manifest_digest: 'a'.repeat(64),
    status: 'succeeded',
    error_code: null,
    error: null,
    result: { src_path: srcPath, dst_path: dstPath, moved: true },
    artifacts: [],
    attempts: [],
    created_at: createdAt,
    updated_at: createdAt,
    finished_at: createdAt,
  }
}

function artifactSummary(
  id: string,
  name: string,
  createdAt: string,
): ArtifactSummary {
  return {
    id,
    sha256: 'e'.repeat(64),
    size_bytes: 64,
    media_type: 'text/markdown',
    conversation_id: 'c1',
    project_id: 'project-1',
    name,
    source: 'workspace_register',
    status: 'ready',
    created_at: createdAt,
    mutability: 'immutable',
  }
}

// The delete record is the durable source for the unlink effect: the API
// persists the delete branch of the merged workspace_fs result union
// ({ path, deleted }), and a succeeded delete names the path — and everything
// under a deleted directory — whose mappings must leave the panel's artifact
// id -> path map.
function deleteOperation(
  id: string,
  runId: string,
  createdAt: string,
  path: string,
): ToolOperationSummary {
  return {
    id,
    run_id: runId,
    conversation_id: 'c1',
    logical_call_id: id,
    capability_id: 'workspace_fs',
    capability_version: '1.0.0',
    manifest_digest: 'a'.repeat(64),
    status: 'succeeded',
    error_code: null,
    error: null,
    result: { path, deleted: true },
    artifacts: [],
    attempts: [],
    created_at: createdAt,
    updated_at: createdAt,
    finished_at: createdAt,
  }
}

// The mkdir record pins the third arm of the merged workspace_fs result union
// ({ path, created}). The replay never reads it — no panel effect hangs off a
// created directory — so it lives here as the durable wire shape that proves
// the shape disjointness the shape-reading branches depend on.
function mkdirOperation(
  id: string,
  runId: string,
  createdAt: string,
  path: string,
): ToolOperationSummary {
  return {
    id,
    run_id: runId,
    conversation_id: 'c1',
    logical_call_id: id,
    capability_id: 'workspace_fs',
    capability_version: '1.0.0',
    manifest_digest: 'a'.repeat(64),
    status: 'succeeded',
    error_code: null,
    error: null,
    result: { path, created: true },
    artifacts: [],
    attempts: [],
    created_at: createdAt,
    updated_at: createdAt,
    finished_at: createdAt,
  }
}

function panelWorkspaceResponse(items: ToolOperationSummary['artifacts']) {
  return {
    data: {
      workspace: {
        id: 'workspace-c1', conversation_id: 'c1', project_id: 'project-1',
        schema_version: 1,
        storage_id: 'storage-1', status: 'available', created_at: '',
        fs_bytes: 64, fs_files: items.length,
        quota: { committed_bytes: 64, committed_count: items.length, reserved_bytes: 0, reserved_count: 0, max_bytes: 1000, max_count: 10 },
      },
      files: { items, next_cursor: null },
    },
  }
}

function searchOperation(id: string, runId: string, createdAt: string): ToolOperationSummary {
  return {
    id,
    run_id: runId,
    conversation_id: 'c1',
    logical_call_id: id,
    capability_id: 'brave_web_search',
    capability_version: '1.0.0',
    manifest_digest: 'a'.repeat(64),
    status: 'succeeded',
    error_code: null,
    error: null,
    query: id,
    result: { query: id, items: [] },
    artifacts: [],
    attempts: [],
    created_at: createdAt,
    updated_at: createdAt,
    finished_at: createdAt,
  }
}

// A files-list row that carries the durable workspace path: the registration
// door persisted the path NEXT TO the instant the registration happened, and
// that instant is the mapping's baseline — the replay may only change a mapping
// from operations that ran at or after it.
function seededArtifact(id: string, name: string, workspacePath: string, createdAt: string): ArtifactSummary {
  return { ...artifactSummary(id, name, createdAt), workspace_path: workspacePath }
}

function panelTree(entries: Array<{ path: string; name: string; size: number }>): void {
  mockWorkspaceApi.getTree.mockResolvedValue({
    data: {
      path: '.',
      entries: entries.map((entry) => ({ ...entry, type: 'file' as const })),
      truncated: false,
      next_cursor: null,
      hidden_entries: 0,
    },
  } as never)
}

// The artifact row shows its workspace path as an attribute; a row with no
// mapping shows no such element.
function mappedPath(wrapper: { element: ParentNode }, artifactId: string): string | null {
  const element = wrapper.element.querySelector(
    `[data-artifact-id="${artifactId}"] [data-testid="conversation-file-path"]`,
  )
  return element ? element.textContent : null
}

function entryBadge(wrapper: { element: ParentNode }, path: string): boolean {
  return Boolean(
    wrapper.element.querySelector(`[data-entry-path="${path}"] [data-testid="workspace-entry-artifact-badge"]`),
  )
}

function terminalRunEvent(id: string, sequence: number): void {
  useChatStore().processDurableEvent({
    id,
    conversation_id: 'c1',
    run_id: 'run-1',
    sequence,
    type: 'run.succeeded',
    payload: {},
    created_at: '',
  } as never)
}

// Operation records reach the map through Vue's nextTick queue, and a run's
// terminal event reloads the durable reads on top of that. Drain both queues
// before reading the map, so the assertion sees the replay, not a pending tick.
async function settle(): Promise<void> {
  for (let index = 0; index < 4; index += 1) {
    await nextTick()
    await new Promise((resolve) => setTimeout(resolve, 0))
  }
}

async function openAllFilesTab(
  wrapper: { element: ParentNode; find: (selector: string) => { exists: () => boolean }; get: (selector: string) => { trigger: (event: string) => Promise<void> } },
): Promise<void> {
  await vi.waitFor(() => expect(wrapper.find('[data-testid="conversation-files-trigger"]').exists()).toBe(true), { timeout: wait })
  await wrapper.get('[data-testid="conversation-files-trigger"]').trigger('click')
  wrapper.element.querySelector<HTMLButtonElement>('[data-testid="tab-all-files"]')!.click()
  await vi.waitFor(() => expect(wrapper.element.querySelector('[data-testid="workspace-tree-list"]')).toBeTruthy(), { timeout: wait })
}

describe('ChatView', () => {
  beforeEach(() => {
    document.body.innerHTML = ''
    localStorage.clear()
    vi.clearAllMocks()
    mockProjectsApi.list.mockResolvedValue({
      data: [{ id: 'project-1', name: 'Production' }],
    } as never)
    mockProjectsApi.create.mockResolvedValue({
      data: { id: 'project-new', name: 'Sandbox' },
    } as never)
    mockConnectorsApi.listProjectConnectors.mockResolvedValue({ data: [] } as never)
    mockConnectorsApi.getProjectDefault.mockImplementation(async (_projectId, service) => ({
      data: { service, connector_id: null, revision: 0 },
    } as never))
    mockConnectorsApi.getProjectCapabilities.mockResolvedValue({ data: [] } as never)
    mockConnectorsApi.getSetupContext.mockResolvedValue({
      data: { can_manage_global: false, credential_store_ready: true, unavailable_reason: null },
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
    mockConversationsApi.archive.mockImplementation(async (id: string) => ({
      data: { ...(fixtureConversations.find((item) => item.id === id) ?? fixtureConversations[0]), archived_at: '2026-10-22T00:00:00Z' },
    } as never))
    mockConversationsApi.restore.mockImplementation(async (id: string) => ({
      data: { ...(fixtureConversations.find((item) => item.id === id) ?? fixtureConversations[0]), archived_at: null },
    } as never))
    mockApi.post.mockResolvedValue({ data: null })
    mockRunsApi.getSnapshot.mockReset().mockImplementation(async (id: string) => ({
      data: { conversation_id: id, sequence: -1, events: [], runs: [] },
    }))
    mockWorkspaceApi.get.mockReset().mockResolvedValue({
      data: {
        workspace: {
          id: 'workspace-c1', conversation_id: 'c1', project_id: 'project-1',
          schema_version: 1,
          storage_id: 'storage-1', status: 'available', created_at: '',
          quota: { committed_bytes: 0, committed_count: 0, reserved_bytes: 0, reserved_count: 0, max_bytes: 1000, max_count: 10 },
        },
        files: { items: [], next_cursor: null },
      },
    } as never)
    mockWorkspaceApi.readFile.mockReset()
    mockWorkspaceApi.getTree.mockReset()
    mockWorkspaceApi.readSlice.mockReset()
    mockWorkspaceApi.downloadPath.mockReset()
    mockWorkspaceApi.registerArtifact.mockReset()
  })

  it('keeps the active decision in the timeline and the expandable run status, with one submission path', async () => {
    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    await vi.waitFor(() => expect(wrapper.text()).toContain('Staging deployed successfully.'), { timeout: wait })
    useAgentModeStore().reset()
    await nextTick()
    const chat = useChatStore()
    chat.messages = [
      { id: 'ask', role: 'user', content: 'Make a chart', conversation_id: 'c1', run_id: 'run-1', created_at: '2026-11-01T00:00:00Z' },
    ]
    chat.runCards.set('c1', {
      run_id: 'run-1', status: 'paused', started_at: null, ended_at: null, usage: null,
      model: null, attempts: [], error_code: null, error_message: null,
    } as RunCardType)
    const tasks = useTaskProgressStore()
    tasks.handleEvent({ id: 'plan', conversation_id: 'c1', run_id: 'run-1', sequence: 1,
      type: 'task.plan_proposed', payload: { revision: 1, review_digest: 'a'.repeat(64), steps: [{ id: 'chart', intent: 'Chart temperatures' }] }, created_at: '' })
    tasks.handleEvent({ id: 'decision', conversation_id: 'c1', run_id: 'run-1', sequence: 2,
      type: 'task.decision_requested', payload: { revision: 1, kind: 'plan_confirmation', request_id: 'req-1', prompt: 'Approve the chart plan?' }, created_at: '' })
    mockDecisionApi.submit.mockResolvedValue({ data: { current_revision: 1, status: 'running' } } as never)
    await nextTick()

    expect(wrapper.get('[data-testid="stream"] [data-testid="task-timeline-entry"]').text()).toContain('Chart temperatures')
    expect(wrapper.get('[data-testid="run-summary"]').text()).toContain('Action needed')
    await wrapper.get('[data-testid="run-summary"]').trigger('click')
    expect(wrapper.get('[data-testid="run-details"] [data-testid="task-decision"]').text()).toContain('Approve the chart plan?')
    await wrapper.get('[data-testid="stream"] [data-testid="task-decision-confirm"]').trigger('click')
    expect(mockDecisionApi.submit).toHaveBeenCalledTimes(1)
    expect(mockDecisionApi.submit.mock.calls[0][1]).toMatchObject({ request_id: 'req-1', action: 'confirm' })
    await nextTick()
    expect(wrapper.find('[data-testid="run-attention-dot"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="run-details"] [data-testid="task-decision-reject"]').attributes('disabled')).toBeDefined()
    await wrapper.get('[data-testid="run-details"] [data-testid="task-decision-reject"]').trigger('click')
    expect(mockDecisionApi.submit).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('renders approve and reject for a replayed decision request', async () => {
    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    const chat = useChatStore()
    const tasks = useTaskProgressStore()
    chat.messages = [
      { id: 'ask', role: 'user', content: 'Make a chart', conversation_id: 'c1', run_id: 'run-replay', created_at: '2026-11-01T00:00:00Z' },
    ]
    chat.runCards.set('c1', {
      run_id: 'run-replay', status: 'waiting_plan', started_at: null, ended_at: null, usage: null,
      model: null, attempts: [], error_code: null, error_message: null,
    } as RunCardType)
    tasks.handleSnapshot({ schema_version: 1, run_id: 'run-replay', revision: 1,
      plan: { revision: 1, review_digest: 'a'.repeat(64), steps: [{ id: 'chart', intent: 'Chart temperatures' }] },
      status: 'waiting', mode: 'copilot',
      pending_decision: { request_id: 'request-1', plan_revision: 1, kind: 'plan_confirmation', expected_digest: 'a'.repeat(64) },
    })
    tasks.handleEvent({ id: 'plan', conversation_id: 'c1', run_id: 'run-replay', sequence: 1,
      type: 'task.plan_proposed', payload: { revision: 1, review_digest: 'a'.repeat(64), steps: [{ id: 'chart', intent: 'Chart temperatures' }] }, created_at: '' })
    tasks.handleEvent({ id: 'decision', conversation_id: 'c1', run_id: 'run-replay', sequence: 5,
      type: 'task.decision_requested', payload: { revision: 1, kind: 'plan_confirmation', request_id: 'request-1', prompt: 'Approve the chart plan?' }, created_at: '' })
    await nextTick()

    expect(wrapper.find('[data-testid="task-decision"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="task-decision-confirm"]').attributes('disabled')).toBeUndefined()
    expect(wrapper.get('[data-testid="task-decision-reject"]').attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })

  it('answers a parked clarification through the composer while the run stream is still open', async () => {
    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    await vi.waitFor(() => expect(wrapper.text()).toContain('Staging deployed successfully.'), { timeout: wait })
    useAgentModeStore().reset()
    await nextTick()
    const chat = useChatStore()
    const tasks = useTaskProgressStore()
    chat.messages = [
      { id: 'ask', role: 'user', content: 'Chart the weather', conversation_id: 'c1', run_id: 'run-ask', created_at: '2026-11-01T00:00:00Z' },
    ]
    chat.runCards.set('c1', {
      run_id: 'run-ask', status: 'waiting_input', started_at: null, ended_at: null, usage: null,
      model: null, attempts: [], error_code: null, error_message: null,
    } as RunCardType)
    tasks.handleSnapshot({ schema_version: 1, run_id: 'run-ask', revision: 1,
      plan: { revision: 1, review_digest: 'a'.repeat(64), steps: [{ id: 'chart', intent: 'Chart temperatures' }] },
      status: 'waiting', mode: 'copilot',
      pending_decision: { request_id: 'request-ask', plan_revision: 1, kind: 'clarification',
        expected_digest: 'a'.repeat(64), prompt: 'Which file should I chart?' },
    })
    await nextTick()
    // The stream is still open while the run waits: nothing has ended, and the
    // answer is exactly the dependency the next event depends on.
    chat.isStreaming = true
    await nextTick()

    const composer = wrapper.get('[data-testid="composer"]')
    const textarea = wrapper.get('textarea')
    expect(textarea.attributes('disabled')).toBeUndefined()
    expect(textarea.attributes('placeholder')).toContain('Answer the waiting request')
    expect(wrapper.get('[data-testid="task-decision-prompt"]').text()).toContain('Which file should I chart?')
    await textarea.setValue('the daily readings csv')
    await composer.trigger('submit')
    expect(mockRunsApi.submitMessage).toHaveBeenCalledTimes(1)
    expect(mockRunsApi.submitMessage.mock.calls[0][0]).toBe('c1')
    expect(mockRunsApi.submitMessage.mock.calls[0][1]).toMatchObject({
      content: 'the daily readings csv',
    })
    wrapper.unmount()
  })

  it('renders conversation history with the active selection', async () => {
    const { wrapper, router } = await mountWithRouter(ChatView, '/')

    await vi.waitFor(
      () => {
        expect(wrapper.text()).toContain('Deploy pipeline')
        expect(wrapper.text()).toContain('Scale up web')
      },
      { timeout: wait },
    )

    const row = findByText(wrapper, 'Scale up web')!
    await row.trigger('click')

    await vi.waitFor(
      () => {
        expect(wrapper.text()).toContain('Scale web to 3 replicas')
      },
      { timeout: wait },
    )
    expect(row.attributes('data-active')).toBe('true')
    expect(router.currentRoute.value.path).toBe('/conversation/c2')
  })

  it('does not request registered resources or environments when opening a conversation', async () => {
    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    const resourceRequests = mockApi.get.mock.calls
      .map(([url]) => String(url))
      .filter((url) => /\/(resources|environments)(\/|\?|$)/.test(url))
    expect(resourceRequests).toEqual([])
    wrapper.unmount()
  })

  it('opens a bookmarked conversation and its files without a sidebar click', async () => {
    const { wrapper, router } = await mountWithRouter(ChatView, '/conversation/c2')

    await vi.waitFor(() => {
      expect(wrapper.find('h1').text()).toBe('Scale up web')
      expect(wrapper.text()).toContain('Scale web to 3 replicas')
      expect(mockWorkspaceApi.get).toHaveBeenCalledWith('c2', { cursor: undefined, limit: 50 })
    })
    expect(router.currentRoute.value.path).toBe('/conversation/c2')
    expect(mockApi.post).not.toHaveBeenCalled()
  })

  it('uses the selected project for new conversations and filters history after switching', async () => {
    mockProjectsApi.list.mockResolvedValue({
      data: [
        { id: 'project-1', name: 'Production' },
        { id: 'project-2', name: 'Staging' },
      ],
    } as never)
    mockConversationsApi.list.mockResolvedValue({
      data: [
        { ...fixtureConversations[0], project_id: 'project-1' },
        { ...fixtureConversations[1], project_id: 'project-2' },
      ],
    } as never)
    mockApi.post.mockResolvedValue({
      data: {
        id: 'c3', project_id: 'project-2', title: 'New Conversation',
        created_at: '', updated_at: '',
      },
    })
    const { wrapper } = await mountWithRouter(ChatView, '/')
    await vi.waitFor(() => expect(wrapper.text()).toContain('Production'), { timeout: wait })

    await wrapper.get('[data-testid="project-selector-trigger"]').trigger('click')
    await wrapper.findAll('[role="menuitemradio"]')[1].trigger('click')
    await vi.waitFor(() => expect(wrapper.text()).toContain('Scale up web'), { timeout: wait })
    expect(wrapper.text()).not.toContain('Deploy pipeline')

    await findByText(wrapper, 'New Conversation')!.trigger('click')

    await vi.waitFor(() => expect(mockApi.post).toHaveBeenCalledWith('/conversations', {
      title: 'New Conversation',
      project_id: 'project-2',
    }), { timeout: wait })
    await vi.waitFor(() => expect(useChatStore().currentConversation?.id).toBe('c3'), { timeout: wait })
  })

  it('selects the owning project when opened from a conversation deep link', async () => {
    mockProjectsApi.list.mockResolvedValue({
      data: [
        { id: 'project-1', name: 'Production' },
        { id: 'project-2', name: 'Staging' },
      ],
    } as never)
    mockConversationsApi.list.mockResolvedValue({
      data: [
        { ...fixtureConversations[0], project_id: 'project-1' },
        { ...fixtureConversations[1], project_id: 'project-2' },
      ],
    } as never)
    mockConversationsApi.get.mockImplementation(async (id: string) => ({
      data: { ...fixtureConversations.find((item) => item.id === id)!, project_id: id === 'c2' ? 'project-2' : 'project-1' },
    } as never))
    mockRunsApi.getSnapshot.mockResolvedValue({
      data: { conversation_id: 'c2', project_id: 'project-2', sequence: -1, events: [], runs: [] },
    } as never)

    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c2')
    await vi.waitFor(() => expect(wrapper.text()).toContain('Scale web to 3 replicas'), { timeout: wait })

    expect(useProjectsStore().currentProjectId).toBe('project-2')
    expect(mockConnectorsApi.listProjectConnectors).toHaveBeenLastCalledWith('project-2')
  })

  it('keeps archived conversation history readable, disables work and restores without submitting', async () => {
    const archived = { ...fixtureConversations[0], project_id: 'project-1', archived_at: '2026-10-22T12:00:00Z' }
    mockConversationsApi.list.mockResolvedValue({ data: [] } as never)
    mockConversationsApi.get.mockResolvedValue({ data: archived } as never)
    mockConversationsApi.restore.mockResolvedValue({ data: { ...archived, archived_at: null } } as never)
    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    const chat = useChatStore()
    await vi.waitFor(() => expect(wrapper.text()).toContain('Staging deployed successfully.'), { timeout: wait })

    expect(chat.currentConversationReadOnly).toBe(true)
    expect(wrapper.get('[data-testid="archived-conversation-banner"]').text()).toContain('This conversation is archived')
    expect((wrapper.get('textarea#message').element as HTMLTextAreaElement).disabled).toBe(true)
    const retainedMessages = [...chat.messages]

    await wrapper.get('[data-testid="archived-conversation-banner"] button').trigger('click')
    await vi.waitFor(() => expect(chat.currentConversationReadOnly).toBe(false), { timeout: wait })

    expect((wrapper.get('textarea#message').element as HTMLTextAreaElement).disabled).toBe(false)
    expect(chat.messages).toEqual(retainedMessages)
    expect(mockRunsApi.submitTurn).not.toHaveBeenCalled()
    expect(mockApi.post).not.toHaveBeenCalled()
  })

  it('does not switch to or load tools from an archived parent project on a deep link', async () => {
    mockProjectsApi.list.mockResolvedValue({
      data: [{ id: 'project-1', name: 'Production', archived_at: null }],
    } as never)
    mockConversationsApi.list.mockResolvedValue({ data: [] } as never)
    mockConversationsApi.get.mockResolvedValue({
      data: {
        ...fixtureConversations[1],
        project_id: 'project-2',
        project_name: 'Staging',
        project_archived_at: '2026-10-22T11:00:00Z',
      },
    } as never)
    mockRunsApi.getSnapshot.mockResolvedValue({
      data: { conversation_id: 'c2', project_id: 'project-2', sequence: -1, events: [], runs: [] },
    } as never)

    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c2')
    const chat = useChatStore()
    const projects = useProjectsStore()
    await vi.waitFor(() => expect(wrapper.text()).toContain('Scale web to 3 replicas'), { timeout: wait })

    expect(chat.currentConversationReadOnly).toBe(true)
    expect(chat.currentConversation?.project_archived_at).toBeTruthy()
    expect(projects.currentProjectId).toBe('project-1')
    expect(mockConnectorsApi.listProjectConnectors).not.toHaveBeenCalledWith('project-2')
    expect((wrapper.get('textarea#message').element as HTMLTextAreaElement).disabled).toBe(true)
  })

  it('switches projects without cancelling a run in the previous project', async () => {
    mockProjectsApi.list.mockResolvedValue({
      data: [
        { id: 'project-1', name: 'Production' },
        { id: 'project-2', name: 'Staging' },
      ],
    } as never)
    mockConversationsApi.list.mockResolvedValue({
      data: [
        { ...fixtureConversations[0], project_id: 'project-1' },
        { ...fixtureConversations[1], project_id: 'project-2' },
      ],
    } as never)
    const { wrapper, router } = await mountWithRouter(ChatView, '/conversation/c1')
    const chat = useChatStore()
    await vi.waitFor(() => expect(chat.currentConversation?.id).toBe('c1'), { timeout: wait })
    chat.isStreaming = true

    await wrapper.get('[data-testid="project-selector-trigger"]').trigger('click')
    await wrapper.findAll('[role="menuitemradio"]')[1].trigger('click')

    expect(useProjectsStore().currentProjectId).toBe('project-2')
    await vi.waitFor(() => expect(router.currentRoute.value.name).toBe('chat'), { timeout: wait })
    expect(mockRunsApi.cancelRun).not.toHaveBeenCalled()
  })

  it('restores conversation content with Back and Forward and clears it at home', async () => {
    const { wrapper, router } = await mountWithRouter(ChatView, '/')
    await vi.waitFor(() => expect(wrapper.text()).toContain('Deploy pipeline'))
    await findByText(wrapper, 'Deploy pipeline')!.trigger('click')
    await vi.waitFor(() => expect(wrapper.text()).toContain('Staging deployed successfully.'))
    await findByText(wrapper, 'Scale up web')!.trigger('click')
    await vi.waitFor(() => expect(wrapper.text()).toContain('Scaled web to 3 replicas.'))

    router.back()
    await vi.waitFor(() => {
      expect(router.currentRoute.value.path).toBe('/conversation/c1')
      expect(wrapper.text()).toContain('Staging deployed successfully.')
      expect(wrapper.text()).not.toContain('Scaled web to 3 replicas.')
    })
    router.forward()
    await vi.waitFor(() => expect(wrapper.text()).toContain('Scaled web to 3 replicas.'))

    await wrapper.get('a[href="/"]').trigger('click')
    await vi.waitFor(() => {
      expect(router.currentRoute.value.path).toBe('/')
      expect(wrapper.find('[data-testid="home-prompt-input"]').exists()).toBe(true)
      expect(wrapper.find('[data-testid="composer"]').exists()).toBe(false)
      expect(useChatStore().currentConversation).toBeNull()
      expect(wrapper.text()).not.toContain('Scaled web to 3 replicas.')
    })
  })

  it('keeps home empty without composer until the first conversation is created', async () => {
    mockApi.post.mockResolvedValue({ data: {
      id: 'unexpected', title: 'New Conversation', created_at: '', updated_at: '',
    } })
    mockConversationsApi.list.mockResolvedValue({ data: [] } as never)
    const { wrapper, router } = await mountWithRouter(ChatView, '/')
    await vi.waitFor(() => expect(mockConversationsApi.list).toHaveBeenCalledWith('active'))
    await nextTick()

    expect(router.currentRoute.value.path).toBe('/')
    expect(wrapper.find('[data-testid="home-ship-art"]').exists()).toBe(true)
    expect(wrapper.find('input[placeholder="What are you doing today?"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="composer"]').exists()).toBe(false)
    expect(mockApi.post).not.toHaveBeenCalled()
  })

  it('clicking or focusing the homepage prompt creates a New Conversation and focuses the chat input', async () => {
    const createdConversation = {
      id: 'conv-home-1',
      title: 'New Conversation',
      project_id: 'project-1',
      project_name: 'Production',
      project_archived_at: null,
      created_at: '2026-10-20T12:00:00Z',
      updated_at: '2026-10-20T12:00:00Z',
      archived_at: null,
    }
    mockConversationsApi.list.mockResolvedValue({ data: [] } as never)
    mockConversationsApi.get.mockResolvedValue({ data: createdConversation } as never)
    mockRunsApi.getSnapshot.mockResolvedValue({
      data: { conversation_id: 'conv-home-1', sequence: 0, events: [], runs: [] },
    } as never)
    mockApi.get.mockImplementation((async (url: string) => {
      if (url === '/conversations/conv-home-1/messages') return { data: [] }
      return healthyChatApiGet(url)
    }) as never)
    mockApi.post.mockResolvedValue({ data: createdConversation } as never)
    const { wrapper, router } = await mountWithRouter(ChatView, '/')
    await vi.waitFor(() => expect(mockConversationsApi.list).toHaveBeenCalledWith('active'))
    await nextTick()

    document.body.appendChild(wrapper.element)
    expect(wrapper.find('[data-testid="composer"]').exists()).toBe(false)

    const homePrompt = wrapper.get('[data-testid="home-prompt-input"]')
    await homePrompt.trigger('click')

    await vi.waitFor(() => {
      expect(router.currentRoute.value.path).toBe('/conversation/conv-home-1')
      expect(wrapper.find('[data-testid="composer"]').exists()).toBe(true)
      expect(document.activeElement?.id).toBe('message')
    }, { timeout: wait })
    expect(mockApi.post).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('No messages yet. Start a conversation!')
    wrapper.element.remove()
  })

  it('shows a conversation link error without retaining the previous conversation content', async () => {
    const { wrapper, router } = await mountWithRouter(ChatView, '/conversation/c1')
    await vi.waitFor(() => expect(wrapper.text()).toContain('Staging deployed successfully.'))
    mockApi.get.mockImplementation((async (url: string) => {
      if (url === '/conversations/missing/messages') throw apiError('Conversation not found')
      return healthyChatApiGet(url)
    }) as never)

    await router.push('/conversation/missing')

    await vi.waitFor(() => expect(wrapper.find('[role="alert"]').text()).toContain('Conversation not found'))
    expect(router.currentRoute.value.path).toBe('/conversation/missing')
    expect(wrapper.text()).not.toContain('Staging deployed successfully.')
    expect(useChatStore().currentConversation).toBeNull()
  })

  it.each(['c1%2F..%2Fc2', 'c1%5C..%5Cc2', '..'])('rejects a malformed conversation link %s', async (id) => {
    const { wrapper } = await mountWithRouter(ChatView, `/conversation/${id}`)

    await vi.waitFor(() => expect(wrapper.find('[role="alert"]').text()).toContain('Invalid conversation link'))
    expect(mockRunsApi.getSnapshot).not.toHaveBeenCalled()
    expect(useChatStore().currentConversation).toBeNull()
  })

  it('does not restore a delayed conversation after navigating home', async () => {
    const { wrapper, router } = await mountWithRouter(ChatView, '/')
    await vi.waitFor(() => expect(wrapper.text()).toContain('Deploy pipeline'))
    let release: ((response: { data: unknown }) => void) | undefined
    mockApi.get.mockImplementation((async (url: string) => {
      if (url === '/conversations/c1/messages') {
        return new Promise((resolve) => { release = resolve })
      }
      return healthyChatApiGet(url)
    }) as never)
    await router.push('/conversation/c1')
    await vi.waitFor(() => expect(release).toBeTypeOf('function'))

    await router.push('/')
    release?.({ data: [{ id: 'late', role: 'assistant', content: 'Old content', conversation_id: 'c1', created_at: '' }] })
    await nextTick()
    await nextTick()

    expect(useChatStore().currentConversation).toBeNull()
    expect(wrapper.text()).not.toContain('Old content')
    expect(wrapper.find('[data-testid="home-prompt-input"]').exists()).toBe(true)
  })

  it('shows a generated conversation title in the active chat header', async () => {
    const { wrapper } = await mountWithRouter(ChatView, '/')
    await vi.waitFor(
      () => expect(wrapper.text()).toContain('Deploy pipeline'),
      { timeout: wait },
    )
    mockRunsApi.getSnapshot.mockResolvedValue({
      data: { conversation_id: 'c1', sequence: 0, events: [], runs: [] },
    })
    await findByText(wrapper, 'Deploy pipeline')!.trigger('click')
    await vi.waitFor(
      () => expect(wrapper.find('h1').text()).toBe('Deploy pipeline'),
      { timeout: wait },
    )

    const chat = useChatStore()
    chat.processDurableEvent({
      id: 'evt-title-1',
      conversation_id: 'c1',
      run_id: 'run-title-1',
      sequence: 1,
      type: 'title_updated',
      payload: { conversation_id: 'c1', title: 'Deploy with the staging profile' },
      created_at: '',
    } as never)
    await nextTick()

    expect(wrapper.find('h1').text()).toBe('Deploy with the staging profile')
  })

  it('places compact search operations in chronological conversation history', async () => {
    const { wrapper } = await mountWithRouter(ChatView, '/')
    const chat = useChatStore()
    await vi.waitFor(() => expect(wrapper.text()).toContain('Deploy pipeline'), { timeout: wait })
    chat.currentConversation = { id: 'c1', title: 'Search and chat', created_at: '', updated_at: '' }
    chat.messages = [
      { id: 'user-before', role: 'user', content: 'Find Terraform modules', conversation_id: 'c1', created_at: '2026-10-20T12:00:00Z' },
      { id: 'assistant-after', role: 'assistant', content: 'I found useful modules.', conversation_id: 'c1', created_at: '2026-10-20T12:00:02Z' },
    ]
    const operation: ToolOperationSummary = {
      id: 'search-middle', run_id: 'run-search', conversation_id: 'c1',
      logical_call_id: 'manual-search', capability_id: 'brave_web_search',
      capability_version: '1.0.0', manifest_digest: 'a'.repeat(64),
      status: 'succeeded', error_code: null, error: null, query: 'terraform modules',
      result: { query: 'terraform modules', items: [{ title: 'Modules', url: 'https://docs.example.test/modules', snippet: 'Browse modules.', rank: 1 }] },
      artifacts: [], attempts: [], created_at: '2026-10-20T12:00:01Z',
      updated_at: '2026-10-20T12:00:01Z', finished_at: '2026-10-20T12:00:01Z',
    }
    chat.toolOperationsByConversation.set('c1', new Map([[operation.id, operation]]))
    await nextTick()

    const stream = wrapper.get('[data-testid="stream"]')
    const content = stream.text()
    expect(content.indexOf('Find Terraform modules')).toBeLessThan(content.indexOf('Brave Search'))
    expect(content.indexOf('Brave Search')).toBeLessThan(content.indexOf('I found useful modules.'))
    expect(stream.findAll('[data-testid="tool-operation-card"]')).toHaveLength(1)
    expect(stream.find('a[href="https://docs.example.test/modules"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="search-tool-form"]').exists()).toBe(false)
  })

  it('orders search operations by the user and assistant messages for their run', async () => {
    const { wrapper } = await mountWithRouter(ChatView, '/')
    const chat = useChatStore()
    await vi.waitFor(() => expect(wrapper.text()).toContain('Deploy pipeline'), { timeout: wait })
    chat.currentConversation = { id: 'c1', title: 'Search timeline', created_at: '', updated_at: '' }
    chat.messages = [
      { id: 'user-run-1', role: 'user', run_id: 'run-1', content: 'First search', conversation_id: 'c1', created_at: '2026-10-20T12:00:00Z' },
      { id: 'assistant-run-1', role: 'assistant', run_id: 'run-1', content: 'First answer', conversation_id: 'c1', created_at: '2026-10-20T12:00:10Z' },
      { id: 'user-run-2', role: 'user', run_id: 'run-2', content: 'Second search', conversation_id: 'c1', created_at: '2026-10-20T12:01:00Z' },
      { id: 'assistant-run-2', role: 'assistant', run_id: 'run-2', content: 'Second answer', conversation_id: 'c1', created_at: '2026-10-20T12:01:10Z' },
    ]
    const first = searchOperation('search-run-1', 'run-1', '2026-10-20T11:00:00Z')
    const second = searchOperation('search-run-2', 'run-2', '2026-10-20T11:00:01Z')
    chat.toolOperationsByConversation.set('c1', new Map([[first.id, first], [second.id, second]]))
    await nextTick()

    const content = wrapper.get('[data-testid="stream"]').text()
    expect(content.indexOf('First search')).toBeLessThan(content.indexOf('Brave Search'))
    expect(content.indexOf('Brave Search')).toBeLessThan(content.indexOf('First answer'))
    expect(content.indexOf('First answer')).toBeLessThan(content.indexOf('Second search'))
    expect(content.indexOf('Second search')).toBeLessThan(content.lastIndexOf('Brave Search'))
    expect(content.lastIndexOf('Brave Search')).toBeLessThan(content.indexOf('Second answer'))
  })

  it('opens conversation files from the header in a side-by-side right pane without closing on chat interaction', async () => {
    const { wrapper } = await mountWithRouter(ChatView, '/')
    await vi.waitFor(() => expect(wrapper.text()).toContain('Deploy pipeline'), { timeout: wait })
    await findByText(wrapper, 'Deploy pipeline')!.trigger('click')
    await vi.waitFor(() => expect(wrapper.find('[data-testid="conversation-files-trigger"]').exists()).toBe(true), { timeout: wait })
    await wrapper.get('[data-testid="conversation-files-trigger"]').trigger('click')

    const panel = wrapper.find('[data-testid="conversation-files-panel"]')
    expect(panel.exists()).toBe(true)
    expect(panel.element.tagName).toBe('ASIDE')
    expect(panel.attributes('role')).not.toBe('dialog')
    expect(panel.text()).toContain('No saved files')
    expect(wrapper.find('[data-testid="chat-main"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="conversation-files-toggle"]').exists()).toBe(false)

    // Interacting with the chat area keeps the side pane open.
    await wrapper.get('[data-testid="chat-main"]').trigger('click')
    const composer = wrapper.get('textarea')
    await composer.setValue('Working alongside files')
    expect(wrapper.find('[data-testid="conversation-files-panel"]').exists()).toBe(true)
    expect((composer.element as HTMLTextAreaElement).value).toBe('Working alongside files')

    // The panel's own Close button closes it.
    await panel.get('[aria-label="Close"]').trigger('click')
    expect(wrapper.find('[data-testid="conversation-files-panel"]').exists()).toBe(false)
  })

  it('loads and reads retained conversation files by exact snapshot ID', async () => {
    const savedFile = {
      id: 'snapshot-1', sha256: 'a'.repeat(64), size_bytes: 18,
      media_type: 'text/plain', conversation_id: 'c1', project_id: 'project-1',
      name: 'search-results.json', source: 'brave_web_search', status: 'ready',
      created_at: '2026-10-20T12:00:00Z', mutability: 'immutable',
    }
    mockWorkspaceApi.get.mockResolvedValue({
      data: {
        workspace: {
          id: 'workspace-c1', conversation_id: 'c1', project_id: 'project-1',
          schema_version: 1,
          storage_id: 'storage-1', status: 'available', created_at: '',
          quota: { committed_bytes: 18, committed_count: 1, reserved_bytes: 0, reserved_count: 0, max_bytes: 1000, max_count: 10 },
        },
        files: { items: [savedFile], next_cursor: null },
      },
    } as never)
    mockWorkspaceApi.readFile.mockResolvedValue({
      data: {
        workspace_id: 'workspace-c1', artifact_id: 'snapshot-1', version_id: 'snapshot-1',
        sha256: 'a'.repeat(64), media_type: 'text/plain', size_bytes: 18,
        offset: 0, content: '<script>kept as text</script>', next_offset: null,
      },
    } as never)
    const { wrapper } = await mountWithRouter(ChatView, '/')
    await vi.waitFor(() => expect(wrapper.text()).toContain('Deploy pipeline'), { timeout: wait })
    await findByText(wrapper, 'Deploy pipeline')!.trigger('click')
    await vi.waitFor(() => expect(mockWorkspaceApi.get).toHaveBeenCalledWith('c1', { limit: 50, cursor: undefined }), { timeout: wait })

    await wrapper.get('[data-testid="conversation-files-trigger"]').trigger('click')
    const readFile = wrapper.element.querySelector<HTMLButtonElement>(
      '[aria-label="Preview search-results.json"]',
    )
    expect(readFile).toBeTruthy()
    readFile!.click()
    await nextTick()
    await vi.waitFor(() => expect(wrapper.text()).toContain('<script>kept as text</script>'), { timeout: wait })
    expect(wrapper.element.querySelector('[data-testid="selected-file-content"] script')).toBeNull()
    expect(mockWorkspaceApi.readFile).toHaveBeenCalledWith('c1', 'snapshot-1', { max_bytes: 16 * 1024 })
    expect(wrapper.text()).not.toContain('/home/')
  })

  it('refreshes conversation files when a completed search publishes an artifact', async () => {
    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    await vi.waitFor(() => expect(mockWorkspaceApi.get).toHaveBeenCalledTimes(1), { timeout: wait })
    await wrapper.get('[data-testid="conversation-files-trigger"]').trigger('click')

    const savedFile: ToolOperationSummary['artifacts'][number] = {
      id: 'search-artifact-1',
      sha256: 'a'.repeat(64),
      size_bytes: 128,
      media_type: 'application/json',
      conversation_id: 'c1',
      project_id: 'project-1',
      name: 'search-results.json',
      source: 'brave_web_search',
      status: 'ready',
      created_at: '2026-10-20T12:00:00Z',
      mutability: 'immutable',
    }
    mockWorkspaceApi.get.mockResolvedValueOnce({
      data: {
        workspace: {
          id: 'workspace-c1', conversation_id: 'c1', project_id: 'project-1',
          schema_version: 1,
          storage_id: 'storage-1', status: 'available', created_at: '',
          quota: { committed_bytes: 128, committed_count: 1, reserved_bytes: 0, reserved_count: 0, max_bytes: 1000, max_count: 10 },
        },
        files: { items: [savedFile], next_cursor: null },
      },
    } as never)
    const operation = {
      ...searchOperation('search-with-artifact', 'run-search', '2026-10-20T12:00:00Z'),
      artifacts: [savedFile],
    }
    useChatStore().toolOperationsByConversation.set('c1', new Map([[operation.id, operation]]))

    await vi.waitFor(() => expect(mockWorkspaceApi.get).toHaveBeenCalledTimes(2), { timeout: wait })
    await vi.waitFor(() => {
      expect(wrapper.element.querySelector('[data-artifact-id="search-artifact-1"]')).toBeTruthy()
    }, { timeout: wait })
  })

  it('shows the persisted operation failure even when the assistant claims the search succeeded', async () => {
    const { wrapper } = await mountWithRouter(ChatView, '/')
    const chat = useChatStore()
    await vi.waitFor(() => expect(wrapper.text()).toContain('Deploy pipeline'), { timeout: wait })
    chat.currentConversation = { id: 'c1', title: 'Search status', created_at: '', updated_at: '' }
    chat.messages = [
      { id: 'user-query', role: 'user', content: 'Search for current guidance', conversation_id: 'c1', created_at: '2026-10-20T12:00:00Z' },
      { id: 'assistant-claim', role: 'assistant', content: 'The search completed successfully.', conversation_id: 'c1', created_at: '2026-10-20T12:00:02Z' },
    ]
    const failedOperation: ToolOperationSummary = {
      id: 'failed-search', run_id: 'run-auto-search', conversation_id: 'c1',
      logical_call_id: 'model:0:call:0', capability_id: 'brave_web_search',
      capability_version: '1.0.0', manifest_digest: 'a'.repeat(64),
      status: 'failed', error_code: 'provider_timeout',
      error: { code: 'provider_timeout', message: 'The search service did not respond within the allowed time.' },
      query: 'current guidance', result: null, artifacts: [], attempts: [],
      created_at: '2026-10-20T12:00:01Z', updated_at: '2026-10-20T12:00:01Z', finished_at: '2026-10-20T12:00:01Z',
    }
    chat.toolOperationsByConversation.set('c1', new Map([[failedOperation.id, failedOperation]]))
    await nextTick()

    const card = wrapper.get('[data-testid="tool-operation-card"]')
    expect(card.text()).toContain('Failed')
    expect(card.text()).toContain('The search service did not respond within the allowed time.')
    expect(wrapper.get('[data-testid="stream"]').text()).toContain('The search completed successfully.')
  })

  it('creates and selects a conversation immediately on click', async () => {
    const created: Conversation = {
      id: 'c3',
      title: 'New Conversation',
      created_at: '2026-01-03T00:00:00Z',
      updated_at: '2026-01-03T00:00:00Z',
    }
    mockApi.post.mockImplementation(
      (async (url: string) => {
        if (url === '/conversations') {
          return { data: created }
        }
        throw new Error(`unexpected POST ${url}`)
      }) as never,
    )

    const { wrapper, router } = await mountWithRouter(ChatView, '/')
    await vi.waitFor(
      () => {
        expect(findByText(wrapper, 'New Conversation')!.attributes('disabled')).toBeUndefined()
      },
      { timeout: wait },
    )

    await findByText(wrapper, 'New Conversation')!.trigger('click')

    expect(mockApi.post).toHaveBeenCalledTimes(1)
    expect(mockApi.post).toHaveBeenCalledWith('/conversations', {
      title: 'New Conversation',
      project_id: 'project-1',
    })

    await vi.waitFor(
      () => {
        expect(mockApi.get).toHaveBeenCalledWith('/conversations/c3/messages')
        expect(router.currentRoute.value.path).toBe('/conversation/c3')
      },
      { timeout: wait },
    )
  })

  it('shows an actionable error with Retry when history loading fails', async () => {
    let failHistory = true
    mockConversationsApi.list.mockImplementation(async () => {
      if (failHistory) {
        failHistory = false
        throw apiError('Server exploded')
      }
      return { data: fixtureConversations } as never
    })
    const { wrapper } = await mountWithRouter(ChatView, '/')

    await vi.waitFor(
      () => {
        expect(wrapper.find('[role="alert"]').exists()).toBe(true)
      },
      { timeout: wait },
    )
    expect(wrapper.find('[role="alert"]').text()).toContain('Server exploded')

    await findByText(wrapper, 'Retry')!.trigger('click')

    await vi.waitFor(
      () => {
        expect(wrapper.text()).toContain('Deploy pipeline')
        expect(wrapper.find('[role="alert"]').exists()).toBe(false)
      },
      { timeout: wait },
    )
    // Retry hit the history endpoint again, not a message resend.
    expect(mockConversationsApi.list).toHaveBeenCalledWith('active')
    expect(mockApi.post).not.toHaveBeenCalled()
  })

  it('dismisses a chat error without retrying the failed request', async () => {
    const { wrapper } = await mountWithRouter(ChatView, '/')
    await vi.waitFor(
      () => {
        expect(wrapper.text()).toContain('Deploy pipeline')
      },
      { timeout: wait },
    )

    const getBefore = mockApi.get.mock.calls.length
    mockApi.get.mockImplementation(
      (async (url: string) => {
        if (String(url).endsWith('/messages')) {
          throw apiError('Conversation unavailable')
        }
        return healthyChatApiGet(url)
      }) as never,
    )

    await findByText(wrapper, 'Deploy pipeline')!.trigger('click')

    await vi.waitFor(
      () => {
        expect(wrapper.find('[role="alert"]').text()).toContain(
          'Conversation unavailable',
        )
      },
      { timeout: wait },
    )

    await findByText(wrapper, 'Dismiss')!.trigger('click')
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    // Dismiss does not refetch anything.
    expect(mockApi.get.mock.calls.length).toBe(getBefore + 1)
  })

  it('logout from Profile page clears chat state and returns to login', async () => {
    localStorage.removeItem('openship-feature-menu-open')
    const { wrapper: chatWrapper } = await mountWithRouter(ChatView, '/')
    expect(chatWrapper.text()).not.toContain('Sign Out')
    await chatWrapper.get('[data-testid="feature-menu-toggle"]').trigger('click')
    expect(chatWrapper.get('a[aria-label="Profile"]').attributes('href')).toBe('/profile')

    const { wrapper, router } = await mountWithRouter(ProfileView, '/profile')
    const auth = useAuthStore()
    const connectorState = useConnectorsStore()
    const chat = useChatStore()
    auth.token = 'test-token'
    auth.user = fixtureUser
    chat.conversations = [...fixtureConversations]
    connectorState.connectors = [{
      id: 'global-brave', kind: 'brave', visibility: 'global', name: 'Shared Brave',
      status: 'configured', revision: 1, is_default: true,
    }]
    connectorState.defaults = {
      brave: { service: 'brave', connector_id: 'global-brave', revision: 1 },
    }

    await vi.waitFor(
      () => {
        expect(wrapper.text()).toContain('testuser')
      },
      { timeout: wait },
    )

    const signOutBtn = wrapper.findAll('button').find((b) => b.text().includes('Sign Out'))
    expect(signOutBtn).toBeTruthy()
    await signOutBtn!.trigger('click')

    expect(auth.token).toBeNull()
    expect(auth.user).toBeNull()
    expect(localStorage.getItem('access_token')).toBeNull()
    expect(chat.messages).toEqual([])
    expect(chat.conversations).toEqual([])
    expect(chat.error).toBeNull()
    expect(useProjectsStore().projects).toEqual([])
    expect(useProjectsStore().currentProjectId).toBeNull()
    expect(useConnectorsStore().connectors).toEqual([])
    expect(useConnectorsStore().defaults).toEqual({})
    await vi.waitFor(
      () => {
        expect(router.currentRoute.value.name).toBe('login')
      },
      { timeout: wait },
    )
  })

  it('keeps conversation navigation available while streaming and after archiving', async () => {
    const { wrapper, router } = await mountWithRouter(ChatView, '/')
    const chat = useChatStore()
    chat.isStreaming = true

    await vi.waitFor(
      () => {
        expect(wrapper.text()).toContain('Deploy pipeline')
      },
      { timeout: wait },
    )

    const newButton = findByText(wrapper, 'New Conversation')!
    expect((newButton.element as HTMLButtonElement).disabled).toBe(false)
    const row = findByText(wrapper, 'Deploy pipeline')!
    expect((row.element as HTMLButtonElement).disabled).toBe(false)

    await row.trigger('click')
    await vi.waitFor(
      () => expect(router.currentRoute.value.path).toBe('/conversation/c1'),
      { timeout: wait },
    )
    await vi.waitFor(() => expect(chat.currentConversation?.id).toBe('c1'), { timeout: wait })
    // During streaming the composer stays open: a plain-text send is admitted
    // and routed by the server (clarification reply or queued turn), never
    // blocked by an open stream or an in-flight submission flag.
    expect((wrapper.get('#message').element as HTMLTextAreaElement).disabled).toBe(false)

    chat.currentConversation!.archived_at = '2026-01-01T00:00:00Z'
    await nextTick()
    expect(chat.currentConversationReadOnly).toBe(true)
    const otherConversation = findByText(wrapper, 'Scale up web')!
    expect((otherConversation.element as HTMLButtonElement).disabled).toBe(false)
    await otherConversation.trigger('click')
    await vi.waitFor(
      () => expect(router.currentRoute.value.path).toBe('/conversation/c2'),
      { timeout: wait },
    )
  })

  it('offers cancel only for a run that can still be stopped', async () => {
    const { wrapper } = await mountWithRouter(ChatView, '/')
    const chat = useChatStore()
    await vi.waitFor(
      () => {
        expect(wrapper.text()).toContain('Deploy pipeline')
      },
      { timeout: wait },
    )

    chat.currentConversation = {
      id: 'c1',
      title: 'Deploy pipeline',
      created_at: '',
      updated_at: '',
    } as Conversation
    chat.conversationMetadataReady = true
    chat.runCards = new Map([
      [
        'c1',
        {
          run_id: 'run-1',
          status: 'running',
          started_at: null,
          ended_at: null,
          usage: null,
          error_code: null,
          error_message: null,
          model: null,
          attempts: [],
        } as RunCardType,
      ],
    ])

    // The control sits beside the run it names, and it is not disabled while
    // a turn streams: stopping a run is what a person does while one is
    // running, and a control that could not be pressed would be a lie.
    await nextTick()
    expect(wrapper.find('[data-testid="run-details"]').exists()).toBe(false)
    await vi.waitFor(
      () => {
        expect(wrapper.find('[aria-label="Cancel run"]').exists()).toBe(true)
      },
      { timeout: wait },
    )
    const cancel = wrapper.get('[aria-label="Cancel run"]')
    expect((cancel.element as HTMLButtonElement).disabled).toBe(false)
    expect(cancel.element.closest('[data-testid="run-card"]')).toBeTruthy()
    chat.pendingRequests.set('pending-retry', {
      conversation_id: 'c1',
      payload: {
        content: 'please retry',
        client_request_id: 'pending-retry',
        provider_profile_id: null,
        fallback_profile_ids: [],
        enable_tools: false,
      },
    })
    await nextTick()
    const retry = wrapper.get('[aria-label="Retry submission"]')
    expect(retry.element.closest('[data-testid="run-card"]')).toBeTruthy()

    mockRunsApi.cancelRun.mockResolvedValue({ data: { id: 'run-1' } })
    // The read is what the card becomes: the store waits for it rather than
    // assuming a cancellation took effect.
    mockRunsApi.getRun.mockResolvedValue({
      data: { id: 'run-1', status: 'cancelled' },
    })

    await cancel.trigger('click')

    await vi.waitFor(
      () => {
        expect(mockRunsApi.cancelRun).toHaveBeenCalledWith('run-1')
      },
      { timeout: wait },
    )

    // A run that reached an end has nothing left to stop, so the control
    // disappears with it rather than offering an action that does nothing.
    await vi.waitFor(
      () => {
        expect(wrapper.find('[aria-label="Cancel run"]').exists()).toBe(false)
      },
      { timeout: wait },
    )
  })

  it('keeps retry available for an uncertain manual search submission', async () => {
    const { wrapper } = await mountWithRouter(ChatView, '/')
    const chat = useChatStore()
    await vi.waitFor(
      () => {
        expect(wrapper.text()).toContain('Deploy pipeline')
      },
      { timeout: wait },
    )

    chat.currentConversation = {
      id: 'c1',
      title: 'Deploy pipeline',
      created_at: '',
      updated_at: '',
    } as Conversation
    chat.conversationMetadataReady = true
    chat.runCards = new Map([
      ['c1', {
        run_id: 'tool-run-1',
        kind: 'tool',
        graph_version: 1,
        status: 'succeeded',
        started_at: null,
        ended_at: null,
        usage: null,
        error_code: null,
        error_message: null,
        model: null,
        attempts: [],
        operations: [],
        operations_next_cursor: null,
      }],
    ])
    chat.pendingToolRequests.set('retry-search-1', {
      conversation_id: 'c1',
      payload: {
        client_request_id: 'retry-search-1',
        capability: { id: 'brave_web_search', version: '1.0.0', manifest_digest: 'digest' },
        arguments: { query: 'nearest star', max_results: 5 },
      },
    })

    await nextTick()
    const retryAction = vi.spyOn(chat, 'retryToolSubmission').mockResolvedValue()
    const retry = wrapper.get('[aria-label="Retry submission"]')
    expect(chat.currentConversationReadOnly).toBe(false)
    expect(retry.attributes('disabled')).toBeUndefined()
    expect(retry.element.closest('[data-testid="run-card"]')).toBeTruthy()
    await retry.trigger('click')
    expect(retryAction).toHaveBeenCalledWith('retry-search-1')
  })

  it('keeps the empty chat state when there are no messages', async () => {
    const { wrapper } = await mountWithRouter(ChatView, '/')
    await vi.waitFor(
      () => {
        expect(wrapper.text()).toContain('Deploy pipeline')
      },
      { timeout: wait },
    )
    expect(wrapper.find('[data-testid="home-ship-art"]').exists()).toBe(true)
    expect(fixtureConversations).toHaveLength(2)
  })

  // 19D: the folded v6 task-group labels mount in the REAL ChatView tree
  // from the store's NAMED linkage. Audit run cards stay their own entries;
  // the origin/successor lineage shares ONE task group without any run
  // identity being rewritten. The redundant SessionStatus box stays hidden.
  it('mounts task-group labels on a v6 reload without rendering the session-status banner', async () => {
    const taskUuid = (n: string) => `${n}1111111-1111-1111-1111-111111111111`
    const taskId = taskUuid('1')
    const originRun = taskUuid('2')
    const successorRun = taskUuid('3')
    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    const chat = useChatStore()
    chat.messages = [
      { id: 'ask', role: 'user', content: 'Chart the weather', conversation_id: 'c1', run_id: originRun, created_at: '2026-11-01T00:00:00Z' },
    ]
    chat.runCards.set('c1', {
      run_id: successorRun, status: 'waiting_input', started_at: null, ended_at: null, usage: null,
      model: null, attempts: [], error_code: null, error_message: null,
    } as never)
    chat.foldSnapshotV2Surfaces(
      'c1',
      {
        conversation_id: 'c1',
        sequence: 9,
        events: [],
        session: {
          schema_version: 1,
          session_id: taskUuid('5'),
          epoch: 3,
          status: 'idle',
          run_id: successorRun,
          task_id: taskId,
          blocker: null,
        },
        task_summaries: {
          [taskId]: {
            schema_version: 2,
            task_id: taskId,
            origin_run_id: originRun,
            current_run_id: successorRun,
            plan_revision: 1,
            disposition: 'partial',
            step_count: 1,
            attempt_count: 1,
            cycle_count: 0,
            source_links: [],
            report_links: [],
            verified_outputs: [],
            allowance_lines: [
              { dimension: 'generation_attempts', consumed: 1, reserved: 0, effective_limit: 3, hard_cap: 3 },
            ],
            pending_decision_id: null,
          },
        },
        task_decisions: {},
      },
    )
    await vi.waitFor(
      () => {
        expect(wrapper.find('[data-testid="run-lane-task"]').exists()).toBe(true)
      },
      { timeout: wait },
    )

    // The standalone session-status banner is removed; task-group labels and
    // completion state remain clean (no false Completed label).
    expect(wrapper.find('[data-testid="session-status"]').exists()).toBe(false)
    expect(wrapper.text().includes('Completed')).toBe(false)

    // One task group across the lineage: the successor's audit card names
    // the group, and the timeline entry for the lane names the same task
    // — linkage metadata only, the audit card keeps its own run identity.
    expect(wrapper.get('[data-testid="run-lane-task"]').text()).toBe(`Task group ${taskId}`)
    expect(wrapper.get('[data-testid="task-lane-v6"]').text()).toBe(`Task ${taskId} · partial`)
  })

  it('browses workspace files, previews line slices, and downloads files from the workspace tab', async () => {
    mockWorkspaceApi.getTree
      .mockResolvedValueOnce({
        data: {
          path: '.',
          entries: [{ path: 'src', name: 'src', type: 'dir', size: 0 }],
          truncated: false,
          next_cursor: null,
        },
      } as never)
      .mockResolvedValueOnce({
        data: {
          path: 'src',
          entries: [{ path: 'src/main.py', name: 'main.py', type: 'file', size: 42 }],
          truncated: false,
          next_cursor: null,
        },
      } as never)
    mockWorkspaceApi.readSlice.mockResolvedValueOnce({
      data: {
        path: 'src/main.py',
        start_line: 1,
        end_line: 1,
        total_lines: 1,
        truncated: false,
        sha256: 'a'.repeat(64),
        content: '1: print("ok")',
      },
    } as never)
    mockWorkspaceApi.downloadPath.mockResolvedValueOnce({
      data: new Blob(['print("ok")\n']),
    } as never)
    const createObjectURL = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:mock')
    const revokeObjectURL = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})

    try {
      const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
      await vi.waitFor(() => expect(wrapper.find('[data-testid="conversation-files-trigger"]').exists()).toBe(true), { timeout: wait })
      await wrapper.get('[data-testid="conversation-files-trigger"]').trigger('click')

      const workspaceTab = wrapper.element.querySelector<HTMLButtonElement>('[data-testid="tab-workspace-files"]')!
      expect(workspaceTab).toBeTruthy()
      workspaceTab.click()
      await vi.waitFor(() => expect(mockWorkspaceApi.getTree).toHaveBeenCalledWith('c1', { path: '.', depth: 1, limit: 100, cursor: undefined }), { timeout: wait })

      await vi.waitFor(() => expect(wrapper.element.querySelector('[aria-label="Open directory src"]')).toBeTruthy(), { timeout: wait })
      wrapper.element.querySelector<HTMLButtonElement>('[aria-label="Open directory src"]')!.click()
      await vi.waitFor(() => expect(mockWorkspaceApi.getTree).toHaveBeenCalledWith('c1', { path: 'src', depth: 1, limit: 100, cursor: undefined }), { timeout: wait })

      await vi.waitFor(() => expect(wrapper.element.querySelector('[aria-label="Preview main.py"]')).toBeTruthy(), { timeout: wait })
      wrapper.element.querySelector<HTMLButtonElement>('[aria-label="Preview main.py"]')!.click()
      await vi.waitFor(() => expect(wrapper.element.querySelector('[data-testid="workspace-file-preview"]')?.textContent).toContain('1: print("ok")'), { timeout: wait })

      wrapper.element.querySelector<HTMLButtonElement>('[aria-label="Download main.py"]')!.click()
      await vi.waitFor(() => expect(mockWorkspaceApi.downloadPath).toHaveBeenCalledWith('c1', 'src/main.py'), { timeout: wait })
      expect(click).toHaveBeenCalledTimes(1)
    } finally {
      createObjectURL.mockRestore()
      revokeObjectURL.mockRestore()
      click.mockRestore()
    }
  })

  it('wires register-tree-file to artifacts.registerWorkspaceFile and syncs workspace.file_synced events', async () => {
    const registeredArtifact = {
      id: 'artifact-reg-1',
      sha256: 'd'.repeat(64),
      size_bytes: 42,
      media_type: 'text/x-python',
      conversation_id: 'c1',
      project_id: 'project-1',
      name: 'main.py',
      source: 'workspace_register',
      status: 'ready',
      created_at: '2026-10-20T12:00:00Z',
      mutability: 'immutable',
    }
    mockWorkspaceApi.getTree
      .mockResolvedValueOnce({
        data: {
          path: '.',
          entries: [{ path: 'src/main.py', name: 'main.py', type: 'file', size: 42 }],
          truncated: false,
          next_cursor: null,
        },
      } as never)
      .mockResolvedValueOnce({
        data: {
          path: '.',
          entries: [
            { path: 'src/main.py', name: 'main.py', type: 'file', size: 42 },
            { path: 'uploads/data.csv', name: 'data.csv', type: 'file', size: 80 },
          ],
          truncated: false,
          next_cursor: null,
        },
      } as never)
    mockWorkspaceApi.registerArtifact.mockResolvedValueOnce({ data: registeredArtifact } as never)
    mockWorkspaceApi.get
      .mockResolvedValueOnce({
        data: {
          workspace: {
            id: 'workspace-c1', conversation_id: 'c1', project_id: 'project-1',
            schema_version: 1,
            storage_id: 'storage-1', status: 'available', created_at: '',
            quota: { committed_bytes: 0, committed_count: 0, reserved_bytes: 0, reserved_count: 0, max_bytes: 1000, max_count: 10 },
          },
          files: { items: [], next_cursor: null },
        },
      } as never)
      .mockResolvedValueOnce({
        data: {
          workspace: {
            id: 'workspace-c1', conversation_id: 'c1', project_id: 'project-1',
            schema_version: 1,
            storage_id: 'storage-1', status: 'available', created_at: '',
            quota: { committed_bytes: 42, committed_count: 1, reserved_bytes: 0, reserved_count: 0, max_bytes: 1000, max_count: 10 },
          },
          files: { items: [registeredArtifact], next_cursor: null },
        },
      } as never)

    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    await vi.waitFor(() => expect(wrapper.find('[data-testid="conversation-files-trigger"]').exists()).toBe(true), { timeout: wait })
    await wrapper.get('[data-testid="conversation-files-trigger"]').trigger('click')

    wrapper.element.querySelector<HTMLButtonElement>('[data-testid="tab-workspace-files"]')!.click()
    await vi.waitFor(() => expect(wrapper.element.querySelector('[data-testid="register-workspace-file-button"]')).toBeTruthy(), { timeout: wait })

    wrapper.element.querySelector<HTMLButtonElement>('[data-testid="register-workspace-file-button"]')!.click()
    await vi.waitFor(() => expect(mockWorkspaceApi.registerArtifact).toHaveBeenCalledWith('c1', { path: 'src/main.py' }), { timeout: wait })
    await vi.waitFor(() => expect(wrapper.element.querySelector('[data-testid="workspace-entry-artifact-badge"]')).toBeTruthy(), { timeout: wait })

    useChatStore().processDurableEvent({
      id: 'evt-file-synced-1',
      conversation_id: 'c1',
      run_id: 'run-1',
      sequence: 1,
      type: 'workspace.file_synced',
      payload: { workspace_path: 'uploads/data.csv' },
      created_at: '',
    } as never)

    await vi.waitFor(() => expect(mockWorkspaceApi.getTree).toHaveBeenCalledTimes(2), { timeout: wait })
    await vi.waitFor(() => expect(wrapper.element.querySelector('[data-testid="workspace-entry-synced-badge"]')).toBeTruthy(), { timeout: wait })
    wrapper.unmount()
  })

  it('refreshes the files panel on the run\'s terminal event, not on a mid-run event', async () => {
    mockWorkspaceApi.getTree.mockResolvedValue({
      data: { path: '.', entries: [], truncated: false, next_cursor: null, hidden_entries: 0 },
    } as never)

    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    await vi.waitFor(() => expect(wrapper.find('[data-testid="conversation-files-trigger"]').exists()).toBe(true), { timeout: wait })
    await wrapper.get('[data-testid="conversation-files-trigger"]').trigger('click')
    await vi.waitFor(() => expect(mockWorkspaceApi.get).toHaveBeenCalled(), { timeout: wait })

    const treeCalls = mockWorkspaceApi.getTree.mock.calls.length
    const pageCalls = mockWorkspaceApi.get.mock.calls.length

    // A mid-run event says nothing about where the tree ends up, so the panel
    // stays quiet: the refresh is the terminal event, not a guessed window.
    useChatStore().processDurableEvent({
      id: 'evt-plan-proposed-w12',
      conversation_id: 'c1',
      run_id: 'run-1',
      sequence: 1,
      type: 'task.plan_proposed',
      payload: {},
      created_at: '',
    } as never)
    await nextTick()
    expect(mockWorkspaceApi.getTree).toHaveBeenCalledTimes(treeCalls)

    useChatStore().processDurableEvent({
      id: 'evt-run-succeeded-w12',
      conversation_id: 'c1',
      run_id: 'run-1',
      sequence: 2,
      type: 'run.succeeded',
      payload: {},
      created_at: '',
    } as never)

    await vi.waitFor(() => expect(mockWorkspaceApi.getTree).toHaveBeenCalledTimes(treeCalls + 1), { timeout: wait })
    await vi.waitFor(() => expect(mockWorkspaceApi.get).toHaveBeenCalledTimes(pageCalls + 1), { timeout: wait })
    wrapper.unmount()
  })

  it('links a run-registered artifact to its workspace path from the durable operation result', async () => {
    mockWorkspaceApi.get.mockResolvedValue(panelWorkspaceResponse([panelArtifactSummary]) as never)
    mockWorkspaceApi.getTree.mockResolvedValue({
      data: {
        path: '.',
        entries: [
          { path: 'out/report.md', name: 'report.md', type: 'file', size: 64 },
          { path: 'notes/report.md', name: 'report.md', type: 'file', size: 12 },
        ],
        truncated: false,
        next_cursor: null,
        hidden_entries: 0,
      },
    } as never)

    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    await vi.waitFor(() => expect(wrapper.find('[data-testid="conversation-files-trigger"]').exists()).toBe(true), { timeout: wait })
    await wrapper.get('[data-testid="conversation-files-trigger"]').trigger('click')
    wrapper.element.querySelector<HTMLButtonElement>('[data-testid="tab-all-files"]')!.click()
    await vi.waitFor(() => expect(wrapper.element.querySelector('[data-testid="workspace-tree-list"]')).toBeTruthy(), { timeout: wait })

    // A run registers the file. The event it publishes names the artifact and
    // carries NO workspace path, and the artifact list carries no path either:
    // the only durable place the panel can read the path is the operation result.
    const register = registerOperation('op-register-w14', 'run-1', '2026-10-20T12:00:00Z', 'out/report.md', 'artifact-run-1')
    useChatStore().toolOperationsByConversation.set('c1', new Map([[register.id, register]]))
    useChatStore().processDurableEvent({
      id: 'evt-artifact-created-w14',
      conversation_id: 'c1',
      run_id: 'run-1',
      sequence: 1,
      type: 'artifact.created',
      payload: {
        schema_version: 1,
        artifact_id: 'artifact-run-1',
        sha256: 'e'.repeat(64),
        size_bytes: 64,
        media_type: 'text/markdown',
        name: 'report.md',
        source: 'workspace_register',
        status: 'ready',
      },
      created_at: '',
    } as never)
    useChatStore().processDurableEvent({
      id: 'evt-run-succeeded-w14a',
      conversation_id: 'c1',
      run_id: 'run-1',
      sequence: 2,
      type: 'run.succeeded',
      payload: {},
      created_at: '',
    } as never)

    await vi.waitFor(() => expect(
      wrapper.element.querySelector('[data-artifact-id="artifact-run-1"] [data-testid="conversation-file-path"]')?.textContent,
    ).toBe('out/report.md'), { timeout: wait })

    // Badge correlation is the exact path, never the basename: the sibling file
    // named report.md at an unregistered path stays unbadged.
    expect(wrapper.element.querySelector('[data-entry-path="out/report.md"] [data-testid="workspace-entry-artifact-badge"]')).toBeTruthy()
    expect(wrapper.element.querySelector('[data-entry-path="notes/report.md"] [data-testid="workspace-entry-artifact-badge"]')).toBeNull()
    wrapper.unmount()
  })

  it('moves an artifact path onto the same row after the workspace_fs move and its terminal refresh', async () => {
    mockWorkspaceApi.get.mockResolvedValue(panelWorkspaceResponse([panelArtifactSummary]) as never)
    mockWorkspaceApi.getTree
      .mockResolvedValueOnce({
        data: {
          path: '.',
          entries: [{ path: 'out/report.md', name: 'report.md', type: 'file', size: 64 }],
          truncated: false,
          next_cursor: null,
          hidden_entries: 0,
        },
      } as never)
      .mockResolvedValue({
        data: {
          path: '.',
          entries: [{ path: 'final/report.md', name: 'report.md', type: 'file', size: 64 }],
          truncated: false,
          next_cursor: null,
          hidden_entries: 0,
        },
      } as never)

    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    await vi.waitFor(() => expect(wrapper.find('[data-testid="conversation-files-trigger"]').exists()).toBe(true), { timeout: wait })
    await wrapper.get('[data-testid="conversation-files-trigger"]').trigger('click')
    wrapper.element.querySelector<HTMLButtonElement>('[data-testid="tab-all-files"]')!.click()
    await vi.waitFor(() => expect(wrapper.element.querySelector('[data-testid="workspace-tree-list"]')).toBeTruthy(), { timeout: wait })

    const register = registerOperation('op-register-w14b', 'run-1', '2026-10-20T12:00:00Z', 'out/report.md', 'artifact-run-1')
    useChatStore().toolOperationsByConversation.set('c1', new Map([[register.id, register]]))
    useChatStore().processDurableEvent({
      id: 'evt-run-succeeded-w14b',
      conversation_id: 'c1',
      run_id: 'run-1',
      sequence: 1,
      type: 'run.succeeded',
      payload: {},
      created_at: '',
    } as never)
    await vi.waitFor(() => expect(
      wrapper.element.querySelector('[data-artifact-id="artifact-run-1"] [data-testid="conversation-file-path"]')?.textContent,
    ).toBe('out/report.md'), { timeout: wait })

    // The run moves the file and reaches its terminal event: the panel reloads
    // tree and artifacts, and the SAME artifact row carries the new path alone.
    const move = moveOperation('op-move-w14b', 'run-1', '2026-10-20T12:00:05Z', 'out/report.md', 'final/report.md')
    useChatStore().toolOperationsByConversation.set(
      'c1',
      new Map([[register.id, register], [move.id, move]]),
    )
    useChatStore().processDurableEvent({
      id: 'evt-run-succeeded-w14c',
      conversation_id: 'c1',
      run_id: 'run-1',
      sequence: 2,
      type: 'run.succeeded',
      payload: {},
      created_at: '',
    } as never)

    await vi.waitFor(() => expect(
      wrapper.element.querySelector('[data-artifact-id="artifact-run-1"] [data-testid="conversation-file-path"]')?.textContent,
    ).toBe('final/report.md'), { timeout: wait })

    const rows = wrapper.element.querySelectorAll('[data-artifact-id="artifact-run-1"]')
    expect(rows).toHaveLength(1)
    const panel = wrapper.element.querySelector('[data-testid="conversation-files-panel"]')
    expect(panel?.textContent).not.toContain('out/report.md')
    expect(wrapper.element.querySelector('[data-entry-path="final/report.md"] [data-testid="workspace-entry-artifact-badge"]')).toBeTruthy()
    expect(wrapper.element.querySelector('[data-entry-path="out/report.md"]')).toBeNull()
    wrapper.unmount()
  })

  it('replays workspace operations in the order they ran, not the order they arrived', async () => {
    mockWorkspaceApi.get.mockResolvedValue(panelWorkspaceResponse([panelArtifactSummary]) as never)
    mockWorkspaceApi.getTree.mockResolvedValue({
      data: {
        path: '.',
        entries: [{ path: 'ship/report.md', name: 'report.md', type: 'file', size: 64 }],
        truncated: false,
        next_cursor: null,
        hidden_entries: 0,
      },
    } as never)

    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    await vi.waitFor(() => expect(wrapper.find('[data-testid="conversation-files-trigger"]').exists()).toBe(true), { timeout: wait })
    await wrapper.get('[data-testid="conversation-files-trigger"]').trigger('click')
    wrapper.element.querySelector<HTMLButtonElement>('[data-testid="tab-all-files"]')!.click()
    await vi.waitFor(() => expect(wrapper.element.querySelector('[data-testid="workspace-tree-list"]')).toBeTruthy(), { timeout: wait })

    // The move lands in the store first while it happened second: the map
    // replays the register at 12:00:00, then the 12:00:05 move of its directory.
    const register = registerOperation('op-register-w14d', 'run-1', '2026-10-20T12:00:00Z', 'out/report.md', 'artifact-run-1')
    const move = moveOperation('op-move-w14d', 'run-1', '2026-10-20T12:00:05Z', 'out', 'ship')
    useChatStore().toolOperationsByConversation.set(
      'c1',
      new Map([[move.id, move], [register.id, register]]),
    )
    useChatStore().processDurableEvent({
      id: 'evt-run-succeeded-w14d',
      conversation_id: 'c1',
      run_id: 'run-1',
      sequence: 1,
      type: 'run.succeeded',
      payload: {},
      created_at: '',
    } as never)

    await vi.waitFor(() => expect(
      wrapper.element.querySelector('[data-artifact-id="artifact-run-1"] [data-testid="conversation-file-path"]')?.textContent,
    ).toBe('ship/report.md'), { timeout: wait })
    expect(wrapper.element.querySelector('[data-entry-path="ship/report.md"] [data-testid="workspace-entry-artifact-badge"]')).toBeTruthy()
    wrapper.unmount()
  })

  it('drops an artifact path mapping when the run deletes the registered file', async () => {
    mockWorkspaceApi.get.mockResolvedValue(panelWorkspaceResponse([panelArtifactSummary]) as never)
    // The tree keeps listing the path (a stale read): the badge must disappear
    // because the MAPPING disappeared, not because the entry disappeared.
    mockWorkspaceApi.getTree.mockResolvedValue({
      data: {
        path: '.',
        entries: [{ path: 'out/report.md', name: 'report.md', type: 'file', size: 64 }],
        truncated: false,
        next_cursor: null,
        hidden_entries: 0,
      },
    } as never)

    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    await vi.waitFor(() => expect(wrapper.find('[data-testid="conversation-files-trigger"]').exists()).toBe(true), { timeout: wait })
    await wrapper.get('[data-testid="conversation-files-trigger"]').trigger('click')
    wrapper.element.querySelector<HTMLButtonElement>('[data-testid="tab-all-files"]')!.click()
    await vi.waitFor(() => expect(wrapper.element.querySelector('[data-testid="workspace-tree-list"]')).toBeTruthy(), { timeout: wait })

    const register = registerOperation('op-register-w12a', 'run-1', '2026-10-20T12:00:00Z', 'out/report.md', 'artifact-run-1')
    useChatStore().toolOperationsByConversation.set('c1', new Map([[register.id, register]]))
    useChatStore().processDurableEvent({
      id: 'evt-run-succeeded-w12a',
      conversation_id: 'c1',
      run_id: 'run-1',
      sequence: 1,
      type: 'run.succeeded',
      payload: {},
      created_at: '',
    } as never)
    await vi.waitFor(() => expect(
      wrapper.element.querySelector('[data-artifact-id="artifact-run-1"] [data-testid="conversation-file-path"]')?.textContent,
    ).toBe('out/report.md'), { timeout: wait })
    expect(wrapper.element.querySelector('[data-entry-path="out/report.md"] [data-testid="workspace-entry-artifact-badge"]')).toBeTruthy()

    // The run deletes the file and reaches its terminal event: the row stays
    // (the artifact survives the unlink), but the mapping to the gone path
    // leaves the map — the replay runs the delete like the register and move.
    const del = deleteOperation('op-delete-w12a', 'run-1', '2026-10-20T12:00:05Z', 'out/report.md')
    useChatStore().toolOperationsByConversation.set(
      'c1',
      new Map([[register.id, register], [del.id, del]]),
    )
    useChatStore().processDurableEvent({
      id: 'evt-run-succeeded-w12b',
      conversation_id: 'c1',
      run_id: 'run-1',
      sequence: 2,
      type: 'run.succeeded',
      payload: {},
      created_at: '',
    } as never)

    await vi.waitFor(() => expect(
      wrapper.element.querySelector('[data-artifact-id="artifact-run-1"] [data-testid="conversation-file-path"]'),
    ).toBeNull(), { timeout: wait })
    expect(wrapper.element.querySelector('[data-artifact-id="artifact-run-1"]')).toBeTruthy()
    expect(wrapper.element.querySelector('[data-entry-path="out/report.md"] [data-testid="workspace-entry-artifact-badge"]')).toBeNull()
    wrapper.unmount()
  })

  it('drops the mappings of files under a deleted directory and keeps siblings mapped', async () => {
    const report = artifactSummary('artifact-run-1', 'report.md', '2026-10-20T12:00:00Z')
    const notes = artifactSummary('artifact-run-2', 'notes.md', '2026-10-20T12:00:01Z')
    const other = artifactSummary('artifact-run-3', 'other.md', '2026-10-20T12:00:02Z')
    mockWorkspaceApi.get.mockResolvedValue(panelWorkspaceResponse([report, notes, other]) as never)
    // A stale tree read keeps every entry listed: each badge assertion below
    // tests the mapping, not the tree.
    mockWorkspaceApi.getTree.mockResolvedValue({
      data: {
        path: '.',
        entries: [
          { path: 'out/report.md', name: 'report.md', type: 'file', size: 64 },
          { path: 'out/notes.md', name: 'notes.md', type: 'file', size: 32 },
          { path: 'keep/other.md', name: 'other.md', type: 'file', size: 16 },
        ],
        truncated: false,
        next_cursor: null,
        hidden_entries: 0,
      },
    } as never)

    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    await vi.waitFor(() => expect(wrapper.find('[data-testid="conversation-files-trigger"]').exists()).toBe(true), { timeout: wait })
    await wrapper.get('[data-testid="conversation-files-trigger"]').trigger('click')
    wrapper.element.querySelector<HTMLButtonElement>('[data-testid="tab-all-files"]')!.click()
    await vi.waitFor(() => expect(wrapper.element.querySelector('[data-testid="workspace-tree-list"]')).toBeTruthy(), { timeout: wait })

    const registerReport = registerOperation('op-register-w12b1', 'run-1', '2026-10-20T12:00:00Z', 'out/report.md', 'artifact-run-1', [report])
    const registerNotes = registerOperation('op-register-w12b2', 'run-1', '2026-10-20T12:00:01Z', 'out/notes.md', 'artifact-run-2', [notes])
    const registerOther = registerOperation('op-register-w12b3', 'run-1', '2026-10-20T12:00:02Z', 'keep/other.md', 'artifact-run-3', [other])
    useChatStore().toolOperationsByConversation.set('c1', new Map([
      [registerReport.id, registerReport],
      [registerNotes.id, registerNotes],
      [registerOther.id, registerOther],
    ]))
    useChatStore().processDurableEvent({
      id: 'evt-run-succeeded-w12c',
      conversation_id: 'c1',
      run_id: 'run-1',
      sequence: 1,
      type: 'run.succeeded',
      payload: {},
      created_at: '',
    } as never)
    await vi.waitFor(() => expect(
      wrapper.element.querySelector('[data-artifact-id="artifact-run-1"] [data-testid="conversation-file-path"]')?.textContent,
    ).toBe('out/report.md'), { timeout: wait })
    await vi.waitFor(() => expect(
      wrapper.element.querySelector('[data-artifact-id="artifact-run-2"] [data-testid="conversation-file-path"]')?.textContent,
    ).toBe('out/notes.md'), { timeout: wait })
    await vi.waitFor(() => expect(
      wrapper.element.querySelector('[data-artifact-id="artifact-run-3"] [data-testid="conversation-file-path"]')?.textContent,
    ).toBe('keep/other.md'), { timeout: wait })

    // The run deletes the directory and reaches its terminal event: every
    // mapping AT or UNDER the deleted path leaves the map; the sibling outside
    // it keeps its link. All three rows stay — the artifacts outlive the files.
    const del = deleteOperation('op-delete-w12b', 'run-1', '2026-10-20T12:00:05Z', 'out')
    useChatStore().toolOperationsByConversation.set('c1', new Map([
      [registerReport.id, registerReport],
      [registerNotes.id, registerNotes],
      [registerOther.id, registerOther],
      [del.id, del],
    ]))
    useChatStore().processDurableEvent({
      id: 'evt-run-succeeded-w12d',
      conversation_id: 'c1',
      run_id: 'run-1',
      sequence: 2,
      type: 'run.succeeded',
      payload: {},
      created_at: '',
    } as never)

    await vi.waitFor(() => expect(
      wrapper.element.querySelector('[data-artifact-id="artifact-run-1"] [data-testid="conversation-file-path"]'),
    ).toBeNull(), { timeout: wait })
    await vi.waitFor(() => expect(
      wrapper.element.querySelector('[data-artifact-id="artifact-run-2"] [data-testid="conversation-file-path"]'),
    ).toBeNull(), { timeout: wait })
    expect(wrapper.element.querySelector('[data-artifact-id="artifact-run-1"]')).toBeTruthy()
    expect(wrapper.element.querySelector('[data-artifact-id="artifact-run-2"]')).toBeTruthy()
    expect(wrapper.element.querySelector('[data-artifact-id="artifact-run-3"]')).toBeTruthy()
    expect(wrapper.element.querySelector('[data-artifact-id="artifact-run-3"] [data-testid="conversation-file-path"]')?.textContent).toBe('keep/other.md')
    expect(wrapper.element.querySelector('[data-entry-path="out/report.md"] [data-testid="workspace-entry-artifact-badge"]')).toBeNull()
    expect(wrapper.element.querySelector('[data-entry-path="out/notes.md"] [data-testid="workspace-entry-artifact-badge"]')).toBeNull()
    expect(wrapper.element.querySelector('[data-entry-path="keep/other.md"] [data-testid="workspace-entry-artifact-badge"]')).toBeTruthy()
    wrapper.unmount()
  })

  it('pins the workspace_fs result-shape disjointness the shape-reading replay depends on', () => {
    // The merged workspace_fs result union carries no operation field, so the
    // replay branches on the RESULT'S SHAPE. That is only safe while no two
    // operations share a field the other branch reads. The fixtures are the
    // exact wire shapes the API persists (WorkspaceMkdirResult,
    // WorkspaceMoveResult, WorkspaceDeleteResult in workspace/schemas.py).
    const mkdir = mkdirOperation('op-mkdir-pin', 'run-1', '2026-10-20T12:00:05Z', 'inbox')
    const move = moveOperation('op-move-pin', 'run-1', '2026-10-20T12:00:06Z', 'a', 'b')
    const del = deleteOperation('op-delete-pin', 'run-1', '2026-10-20T12:00:07Z', 'a')
    expect(mkdir.result).toEqual({ path: 'inbox', created: true })
    expect(move.result).toEqual({ src_path: 'a', dst_path: 'b', moved: true })
    expect(del.result).toEqual({ path: 'a', deleted: true })

    const keys = (operation: ToolOperationSummary) =>
      new Set(Object.keys(operation.result ?? {}))
    const mkdirKeys = keys(mkdir)
    const moveKeys = keys(move)
    const deleteKeys = keys(del)

    // The move branch's discriminators (src_path, dst_path) appear in no other
    // operation's result, and the delete branch's discriminator (deleted)
    // appears in no other operation's result either.
    for (const key of moveKeys) {
      expect(mkdirKeys.has(key)).toBe(false)
      expect(deleteKeys.has(key)).toBe(false)
    }
    expect(mkdirKeys.has('deleted')).toBe(false)
    expect(moveKeys.has('deleted')).toBe(false)
    // The one shared field is mkdir's `path`, which the delete branch reads
    // only behind `deleted === true` - a mkdir result can never trip it.
    expect([...mkdirKeys].filter((key) => deleteKeys.has(key))).toEqual(['path'])
    // The markers themselves are pairwise disjoint.
    const markers = [mkdirKeys, moveKeys, deleteKeys].map(
      (fields) => new Set([...fields].filter((key) => ['created', 'moved', 'deleted'].includes(key))),
    )
    expect(markers[0]!.has('created')).toBe(true)
    expect(markers[1]!.has('moved')).toBe(true)
    expect(markers[2]!.has('deleted')).toBe(true)
    for (const [index, marker] of markers.entries()) {
      for (const other of markers.filter((_, otherIndex) => otherIndex !== index)) {
        for (const key of marker) expect(other.has(key)).toBe(false)
      }
    }

    // A mkdir result trips neither replay branch: these are the view's own
    // conditions, verbatim (ChatView.vue conversationArtifactPaths).
    const result = mkdir.result!
    const looksLikeMove =
      typeof (result as { src_path?: unknown }).src_path === 'string' &&
      typeof (result as { dst_path?: unknown }).dst_path === 'string' &&
      (result as { moved?: unknown }).moved !== false
    const looksLikeDelete =
      (result as { deleted?: unknown }).deleted === true && typeof result.path === 'string'
    expect(looksLikeMove).toBe(false)
    expect(looksLikeDelete).toBe(false)

    // The dispatch site must carry the guard in writing: any future result
    // field that collides across operations requires an `operation`
    // discriminator on WorkspaceFsResult before the replay reads shapes again.
    const here = path.dirname(fileURLToPath(import.meta.url))
    const view = readFileSync(path.resolve(here, '../src/views/ChatView.vue'), 'utf-8')
    expect(view).toContain('disjointness invariant')
  })

  it('clears the overwritten artifact mapping when a move lands on another artifact path', async () => {
    const report = artifactSummary('artifact-run-1', 'report.md', '2026-10-20T12:00:00Z')
    const draft = artifactSummary('artifact-run-2', 'draft.md', '2026-10-20T12:00:01Z')
    mockWorkspaceApi.get.mockResolvedValue(panelWorkspaceResponse([report, draft]) as never)
    mockWorkspaceApi.getTree.mockResolvedValue({
      data: {
        path: '.',
        entries: [
          { path: 'out/report.md', name: 'report.md', type: 'file', size: 64 },
          { path: 'draft/report.md', name: 'report.md', type: 'file', size: 12 },
        ],
        truncated: false,
        next_cursor: null,
        hidden_entries: 0,
      },
    } as never)

    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    await vi.waitFor(() => expect(wrapper.find('[data-testid="conversation-files-trigger"]').exists()).toBe(true), { timeout: wait })
    await wrapper.get('[data-testid="conversation-files-trigger"]').trigger('click')
    wrapper.element.querySelector<HTMLButtonElement>('[data-testid="tab-all-files"]')!.click()
    await vi.waitFor(() => expect(wrapper.element.querySelector('[data-testid="workspace-tree-list"]')).toBeTruthy(), { timeout: wait })

    const registerReport = registerOperation('op-register-w12c1', 'run-1', '2026-10-20T12:00:00Z', 'out/report.md', 'artifact-run-1', [report])
    const registerDraft = registerOperation('op-register-w12c2', 'run-1', '2026-10-20T12:00:01Z', 'draft/report.md', 'artifact-run-2', [draft])
    useChatStore().toolOperationsByConversation.set('c1', new Map([
      [registerReport.id, registerReport],
      [registerDraft.id, registerDraft],
    ]))
    useChatStore().processDurableEvent({
      id: 'evt-run-succeeded-w12e',
      conversation_id: 'c1',
      run_id: 'run-1',
      sequence: 1,
      type: 'run.succeeded',
      payload: {},
      created_at: '',
    } as never)
    await vi.waitFor(() => expect(
      wrapper.element.querySelector('[data-artifact-id="artifact-run-1"] [data-testid="conversation-file-path"]')?.textContent,
    ).toBe('out/report.md'), { timeout: wait })
    await vi.waitFor(() => expect(
      wrapper.element.querySelector('[data-artifact-id="artifact-run-2"] [data-testid="conversation-file-path"]')?.textContent,
    ).toBe('draft/report.md'), { timeout: wait })

    // An overwrite move replaces the bytes at dst_path. The moving artifact
    // (the one mapped at src_path) takes the dst path; the OTHER artifact that
    // was mapped at dst_path no longer holds its bytes there, so its mapping
    // leaves the map even though its row stays. WorkspaceMoveResult carries
    // only src_path/dst_path/moved — the collision is detected from the map.
    const move = moveOperation('op-move-w12c', 'run-1', '2026-10-20T12:00:05Z', 'draft/report.md', 'out/report.md')
    useChatStore().toolOperationsByConversation.set('c1', new Map([
      [registerReport.id, registerReport],
      [registerDraft.id, registerDraft],
      [move.id, move],
    ]))
    useChatStore().processDurableEvent({
      id: 'evt-run-succeeded-w12f',
      conversation_id: 'c1',
      run_id: 'run-1',
      sequence: 2,
      type: 'run.succeeded',
      payload: {},
      created_at: '',
    } as never)

    await vi.waitFor(() => expect(
      wrapper.element.querySelector('[data-artifact-id="artifact-run-2"] [data-testid="conversation-file-path"]')?.textContent,
    ).toBe('out/report.md'), { timeout: wait })
    await vi.waitFor(() => expect(
      wrapper.element.querySelector('[data-artifact-id="artifact-run-1"] [data-testid="conversation-file-path"]'),
    ).toBeNull(), { timeout: wait })
    expect(wrapper.element.querySelector('[data-artifact-id="artifact-run-1"]')).toBeTruthy()
    expect(wrapper.element.querySelector('[data-entry-path="out/report.md"] [data-testid="workspace-entry-artifact-badge"]')).toBeTruthy()
    expect(wrapper.element.querySelector('[data-entry-path="draft/report.md"] [data-testid="workspace-entry-artifact-badge"]')).toBeNull()
    wrapper.unmount()
  })

  it('orders the replay by the full timestamp precision, not the parsed millisecond', async () => {
    mockWorkspaceApi.get.mockResolvedValue(panelWorkspaceResponse([panelArtifactSummary]) as never)
    mockWorkspaceApi.getTree.mockResolvedValue({
      data: {
        path: '.',
        entries: [{ path: 'ship/report.md', name: 'report.md', type: 'file', size: 64 }],
        truncated: false,
        next_cursor: null,
        hidden_entries: 0,
      },
    } as never)

    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    await vi.waitFor(() => expect(wrapper.find('[data-testid="conversation-files-trigger"]').exists()).toBe(true), { timeout: wait })
    await wrapper.get('[data-testid="conversation-files-trigger"]').trigger('click')
    wrapper.element.querySelector<HTMLButtonElement>('[data-testid="tab-all-files"]')!.click()
    await vi.waitFor(() => expect(wrapper.element.querySelector('[data-testid="workspace-tree-list"]')).toBeTruthy(), { timeout: wait })

    // Two operations 0.4 ms apart: both truncate to the SAME millisecond under
    // Date.parse (.100000 and .100500 seconds -> 100 ms), and the API orders
    // the read by the exact (created_at, id). A millisecond-parsed replay
    // breaks the tie by id and runs the move ('op-a-...') BEFORE the register
    // ('op-z-...') it relocates, leaving the pre-move path. The map must
    // compare the full timestamp string and fall back to id only on equality.
    const register = registerOperation('op-z-register-w12d', 'run-1', '2026-12-12T10:00:00.100000+00:00', 'out/report.md', 'artifact-run-1')
    const move = moveOperation('op-a-move-w12d', 'run-1', '2026-12-12T10:00:00.100500+00:00', 'out', 'ship')
    // The move arrives in the store first while it happened second.
    useChatStore().toolOperationsByConversation.set(
      'c1',
      new Map([[move.id, move], [register.id, register]]),
    )
    useChatStore().processDurableEvent({
      id: 'evt-run-succeeded-w12g',
      conversation_id: 'c1',
      run_id: 'run-1',
      sequence: 1,
      type: 'run.succeeded',
      payload: {},
      created_at: '',
    } as never)

    await vi.waitFor(() => expect(
      wrapper.element.querySelector('[data-artifact-id="artifact-run-1"] [data-testid="conversation-file-path"]')?.textContent,
    ).toBe('ship/report.md'), { timeout: wait })
    expect(wrapper.element.querySelector('[data-entry-path="ship/report.md"] [data-testid="workspace-entry-artifact-badge"]')).toBeTruthy()
    wrapper.unmount()
  })

  it('keeps an explorer-registered link across a page reload because the files list carries the durable workspace path', async () => {
    const registeredArtifact = {
      id: 'artifact-reg-w12',
      sha256: 'd'.repeat(64),
      size_bytes: 42,
      media_type: 'text/x-python',
      conversation_id: 'c1',
      project_id: 'project-1',
      name: 'main.py',
      source: 'workspace_register',
      status: 'ready',
      created_at: '2026-10-20T12:00:00Z',
      mutability: 'immutable',
      // The API persists the path the registration door validated, so the
      // durable files list - not the session that made the call - is what a
      // reload rebuilds the artifact id -> path map from.
      workspace_path: 'src/main.py',
    }
    mockWorkspaceApi.get.mockResolvedValue(panelWorkspaceResponse([registeredArtifact]) as never)
    mockWorkspaceApi.getTree.mockResolvedValue({
      data: {
        path: '.',
        entries: [{ path: 'src/main.py', name: 'main.py', type: 'file', size: 42 }],
        truncated: false,
        next_cursor: null,
        hidden_entries: 0,
      },
    } as never)
    mockWorkspaceApi.registerArtifact.mockResolvedValue({ data: registeredArtifact } as never)

    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    await vi.waitFor(() => expect(wrapper.find('[data-testid="conversation-files-trigger"]').exists()).toBe(true), { timeout: wait })
    await wrapper.get('[data-testid="conversation-files-trigger"]').trigger('click')
    wrapper.element.querySelector<HTMLButtonElement>('[data-testid="tab-all-files"]')!.click()
    await vi.waitFor(() => expect(wrapper.element.querySelector('[data-testid="register-workspace-file-button"]')).toBeTruthy(), { timeout: wait })

    wrapper.element.querySelector<HTMLButtonElement>('[data-testid="register-workspace-file-button"]')!.click()
    await vi.waitFor(() => expect(mockWorkspaceApi.registerArtifact).toHaveBeenCalledWith('c1', { path: 'src/main.py' }), { timeout: wait })
    await vi.waitFor(() => expect(wrapper.element.querySelector('[data-entry-path="src/main.py"] [data-testid="workspace-entry-artifact-badge"]')).toBeTruthy(), { timeout: wait })
    await vi.waitFor(() => expect(
      wrapper.element.querySelector('[data-artifact-id="artifact-reg-w12"] [data-testid="conversation-file-path"]')?.textContent,
    ).toBe('src/main.py'), { timeout: wait })

    // A panel refresh (close and reopen): the view stays mounted, so the
    // pairing made from the register RESPONSE survives.
    await wrapper.get('[data-testid="conversation-files-trigger"]').trigger('click')
    await wrapper.get('[data-testid="conversation-files-trigger"]').trigger('click')
    await vi.waitFor(() => expect(wrapper.element.querySelector('[data-testid="tab-all-files"]')).toBeTruthy(), { timeout: wait })
    wrapper.element.querySelector<HTMLButtonElement>('[data-testid="tab-all-files"]')!.click()
    await vi.waitFor(() => expect(wrapper.element.querySelector('[data-testid="workspace-tree-list"]')).toBeTruthy(), { timeout: wait })
    expect(wrapper.element.querySelector('[data-entry-path="src/main.py"] [data-testid="workspace-entry-artifact-badge"]')).toBeTruthy()
    expect(wrapper.element.querySelector('[data-artifact-id="artifact-reg-w12"] [data-testid="conversation-file-path"]')?.textContent).toBe('src/main.py')

    wrapper.unmount()

    // A page reload: the stores rehydrate from the durable reads only. An
    // explorer register creates no operation record, but the files list now
    // carries the workspace_path the registration door persisted, so the map
    // rebuilds WITH the link - the exact-path badge included.
    const reload = await mountWithRouter(ChatView, '/conversation/c1')
    await vi.waitFor(() => expect(reload.wrapper.find('[data-testid="conversation-files-trigger"]').exists()).toBe(true), { timeout: wait })
    await reload.wrapper.get('[data-testid="conversation-files-trigger"]').trigger('click')
    reload.wrapper.element.querySelector<HTMLButtonElement>('[data-testid="tab-all-files"]')!.click()
    await vi.waitFor(() => expect(reload.wrapper.element.querySelector('[data-testid="workspace-tree-list"]')).toBeTruthy(), { timeout: wait })
    await vi.waitFor(() => expect(reload.wrapper.element.querySelector('[data-artifact-id="artifact-reg-w12"]')).toBeTruthy(), { timeout: wait })
    await vi.waitFor(() => expect(
      reload.wrapper.element.querySelector('[data-artifact-id="artifact-reg-w12"] [data-testid="conversation-file-path"]')?.textContent,
    ).toBe('src/main.py'), { timeout: wait })
    expect(reload.wrapper.element.querySelector('[data-entry-path="src/main.py"] [data-testid="workspace-entry-artifact-badge"]')).toBeTruthy()
    reload.wrapper.unmount()
  })

  it('keeps a path the files list persisted after a delete that succeeded before the registration', async () => {
    // The reviewer's window: the run deleted out/a at t0; the file was written
    // back and registered from the Files panel at t1. The re-registration is a
    // REST call, so NO operation record names it — the durable files list is
    // the only place the panel learns out/a is mapped again. On reload the
    // history replay must not let the older delete erase the newer fact.
    mockWorkspaceApi.get.mockResolvedValue(panelWorkspaceResponse([
      seededArtifact('artifact-reg-k1', 'main.py', 'out/a', '2026-10-20T12:00:10Z'),
    ]) as never)
    panelTree([{ path: 'out/a', name: 'main.py', size: 42 }])

    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    await openAllFilesTab(wrapper)
    // The reload seeds the mapping from the durable row.
    expect(mappedPath(wrapper, 'artifact-reg-k1')).toBe('out/a')

    const del = deleteOperation('op-delete-k1', 'run-1', '2026-10-20T12:00:00Z', 'out/a')
    useChatStore().toolOperationsByConversation.set('c1', new Map([[del.id, del]]))
    terminalRunEvent('evt-run-succeeded-k1', 1)
    await settle()

    expect(mappedPath(wrapper, 'artifact-reg-k1')).toBe('out/a')
    expect(entryBadge(wrapper, 'out/a')).toBe(true)
    wrapper.unmount()
  })

  it('keeps a path the files list persisted after a move of that path ran before the registration', async () => {
    // out/a -> out/b succeeded at t0. The artifact was registered AT out/a at
    // t1, so the older move describes a world this mapping is not part of: it
    // must not relocate the newer registration to out/b.
    mockWorkspaceApi.get.mockResolvedValue(panelWorkspaceResponse([
      seededArtifact('artifact-reg-k2', 'main.py', 'out/a', '2026-10-20T12:00:10Z'),
    ]) as never)
    panelTree([
      { path: 'out/a', name: 'main.py', size: 42 },
      { path: 'out/b', name: 'b.py', size: 8 },
    ])

    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    await openAllFilesTab(wrapper)
    expect(mappedPath(wrapper, 'artifact-reg-k2')).toBe('out/a')

    const move = moveOperation('op-move-k2', 'run-1', '2026-10-20T12:00:00Z', 'out/a', 'out/b')
    useChatStore().toolOperationsByConversation.set('c1', new Map([[move.id, move]]))
    terminalRunEvent('evt-run-succeeded-k2', 1)
    await settle()

    expect(mappedPath(wrapper, 'artifact-reg-k2')).toBe('out/a')
    expect(entryBadge(wrapper, 'out/a')).toBe(true)
    expect(entryBadge(wrapper, 'out/b')).toBe(false)
    wrapper.unmount()
  })

  it('keeps a path the files list persisted when an overwrite move onto it ran before the registration', async () => {
    // A move at t0 lands on out/a, where an explorer registered its own file at
    // t1. The t0 collision sweep may clear mappings that existed then; the
    // registration is newer, so it keeps out/a — and the moving artifact of the
    // t0 move owns out/a too, because its bytes are there.
    const mover = artifactSummary('artifact-run-k3', 'draft.md', '2026-10-20T11:59:50Z')
    mockWorkspaceApi.get.mockResolvedValue(panelWorkspaceResponse([
      mover,
      seededArtifact('artifact-reg-k3', 'main.py', 'out/a', '2026-10-20T12:00:10Z'),
    ]) as never)
    panelTree([
      { path: 'out/a', name: 'main.py', size: 42 },
      { path: 'draft/a', name: 'draft.md', size: 64 },
    ])

    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    await openAllFilesTab(wrapper)

    const registerMover = registerOperation('op-register-k3', 'run-1', '2026-10-20T11:59:50Z', 'draft/a', 'artifact-run-k3', [mover])
    const move = moveOperation('op-move-k3', 'run-1', '2026-10-20T12:00:00Z', 'draft/a', 'out/a')
    useChatStore().toolOperationsByConversation.set('c1', new Map([[registerMover.id, registerMover], [move.id, move]]))
    terminalRunEvent('evt-run-succeeded-k3', 1)
    await settle()

    // The moving artifact of the t0 move owns the destination; the t1
    // registration is not cleared by it.
    expect(mappedPath(wrapper, 'artifact-run-k3')).toBe('out/a')
    expect(mappedPath(wrapper, 'artifact-reg-k3')).toBe('out/a')
    expect(wrapper.element.querySelector('[data-artifact-id="artifact-reg-k3"]')).toBeTruthy()
    expect(entryBadge(wrapper, 'out/a')).toBe(true)
    wrapper.unmount()
  })

  it('drops the seeded mappings when a delete succeeds after the registrations', async () => {
    // NO REGRESSION: the cutoff is inclusive, so a delete that ran after a
    // registration still drops that mapping, including the seeded descendants
    // under a deleted directory. The rows stay — the artifacts outlive the files.
    mockWorkspaceApi.get.mockResolvedValue(panelWorkspaceResponse([
      seededArtifact('artifact-reg-k4', 'report.md', 'out/report.md', '2026-10-20T12:00:10Z'),
      seededArtifact('artifact-reg-k4b', 'deep.md', 'out/notes/deep.md', '2026-10-20T12:00:11Z'),
      seededArtifact('artifact-reg-k4c', 'other.md', 'keep/other.md', '2026-10-20T12:00:12Z'),
    ]) as never)
    panelTree([
      { path: 'out/report.md', name: 'report.md', size: 64 },
      { path: 'out/notes/deep.md', name: 'deep.md', size: 8 },
      { path: 'keep/other.md', name: 'other.md', size: 16 },
    ])

    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    await openAllFilesTab(wrapper)
    expect(mappedPath(wrapper, 'artifact-reg-k4')).toBe('out/report.md')
    expect(mappedPath(wrapper, 'artifact-reg-k4b')).toBe('out/notes/deep.md')

    const del = deleteOperation('op-delete-k4', 'run-1', '2026-10-20T12:00:20Z', 'out')
    useChatStore().toolOperationsByConversation.set('c1', new Map([[del.id, del]]))
    terminalRunEvent('evt-run-succeeded-k4', 1)
    await settle()

    expect(mappedPath(wrapper, 'artifact-reg-k4')).toBeNull()
    expect(mappedPath(wrapper, 'artifact-reg-k4b')).toBeNull()
    expect(mappedPath(wrapper, 'artifact-reg-k4c')).toBe('keep/other.md')
    expect(wrapper.element.querySelector('[data-artifact-id="artifact-reg-k4"]')).toBeTruthy()
    expect(wrapper.element.querySelector('[data-artifact-id="artifact-reg-k4b"]')).toBeTruthy()
    expect(entryBadge(wrapper, 'out/report.md')).toBe(false)
    expect(entryBadge(wrapper, 'out/notes/deep.md')).toBe(false)
    expect(entryBadge(wrapper, 'keep/other.md')).toBe(true)
    wrapper.unmount()
  })

  it('follows a move that lands on an operation-established mapping below a millisecond later', async () => {
    // A run-driven register at t0 establishes the mapping with the register's
    // own created_at as its baseline. The move 0.5 ms later is at-or-after that
    // baseline, so the mapping follows the file to the post-move path.
    mockWorkspaceApi.get.mockResolvedValue(panelWorkspaceResponse([panelArtifactSummary]) as never)
    panelTree([{ path: 'ship/report.md', name: 'report.md', size: 64 }])

    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    await openAllFilesTab(wrapper)

    const register = registerOperation('op-register-k5', 'run-1', '2026-12-12T10:00:00.100000+00:00', 'out/report.md', 'artifact-run-1')
    const move = moveOperation('op-move-k5', 'run-1', '2026-12-12T10:00:00.100500+00:00', 'out', 'ship')
    useChatStore().toolOperationsByConversation.set('c1', new Map([[move.id, move], [register.id, register]]))
    terminalRunEvent('evt-run-succeeded-k5', 1)
    await settle()

    expect(mappedPath(wrapper, 'artifact-run-1')).toBe('ship/report.md')
    expect(entryBadge(wrapper, 'ship/report.md')).toBe(true)
    wrapper.unmount()
  })

  it('applies an operation recorded at exactly the instant a seeded registration happened', async () => {
    // The baseline is INCLUSIVE: an operation at the mapping's own instant
    // describes that state, so the delete of the seeded path takes it.
    mockWorkspaceApi.get.mockResolvedValue(panelWorkspaceResponse([
      seededArtifact('artifact-reg-k6', 'main.py', 'out/a', '2026-10-20T12:00:00.000000Z'),
    ]) as never)
    panelTree([{ path: 'out/a', name: 'main.py', size: 42 }])

    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    await openAllFilesTab(wrapper)
    expect(mappedPath(wrapper, 'artifact-reg-k6')).toBe('out/a')

    const del = deleteOperation('op-delete-k6', 'run-1', '2026-10-20T12:00:00Z', 'out/a')
    useChatStore().toolOperationsByConversation.set('c1', new Map([[del.id, del]]))
    terminalRunEvent('evt-run-succeeded-k6', 1)
    await settle()

    expect(mappedPath(wrapper, 'artifact-reg-k6')).toBeNull()
    expect(wrapper.element.querySelector('[data-artifact-id="artifact-reg-k6"]')).toBeTruthy()
    expect(entryBadge(wrapper, 'out/a')).toBe(false)
    wrapper.unmount()
  })

  it('orders the replay by the instant a timestamp names, not by its text', async () => {
    // The move's created_at is written with a -08:00 offset: 05:00-08:00 IS
    // 13:00Z, one hour AFTER the register. A lexicographic string compare reads
    // '05' < '12' and runs the move first, leaving the pre-move path. The API
    // read orders by the instant, so the map must too.
    mockWorkspaceApi.get.mockResolvedValue(panelWorkspaceResponse([panelArtifactSummary]) as never)
    panelTree([{ path: 'ship/report.md', name: 'report.md', size: 64 }])

    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    await openAllFilesTab(wrapper)

    const register = registerOperation('op-z-register-k7', 'run-1', '2026-10-20T12:00:00Z', 'out/report.md', 'artifact-run-1')
    const move = moveOperation('op-a-move-k7', 'run-1', '2026-10-20T05:00:00-08:00', 'out', 'ship')
    useChatStore().toolOperationsByConversation.set('c1', new Map([[move.id, move], [register.id, register]]))
    terminalRunEvent('evt-run-succeeded-k7', 1)
    await settle()

    expect(mappedPath(wrapper, 'artifact-run-1')).toBe('ship/report.md')
    expect(entryBadge(wrapper, 'ship/report.md')).toBe(true)
    wrapper.unmount()
  })

  it('compares a mapping baseline across timestamp formats when scoping the replay', async () => {
    // Baselines arrive in mixed formats. The delete of out/a names the SAME
    // instant as that registration through a -05:00 offset, so it applies. The
    // delete of out/b is 0.000001 s BEFORE that registration (.199999 < .2), so
    // it must not touch it — a string compare reads '.199999' < '.2' as equal
    // ordering luck and an offset-blind compare misses the -05:00 instant.
    mockWorkspaceApi.get.mockResolvedValue(panelWorkspaceResponse([
      seededArtifact('artifact-reg-k8a', 'a.py', 'out/a', '2026-10-20T12:00:00.100000Z'),
      seededArtifact('artifact-reg-k8b', 'b.py', 'out/b', '2026-10-20T12:00:00.2Z'),
    ]) as never)
    panelTree([
      { path: 'out/a', name: 'a.py', size: 8 },
      { path: 'out/b', name: 'b.py', size: 8 },
    ])

    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    await openAllFilesTab(wrapper)
    expect(mappedPath(wrapper, 'artifact-reg-k8a')).toBe('out/a')
    expect(mappedPath(wrapper, 'artifact-reg-k8b')).toBe('out/b')

    const delA = deleteOperation('op-delete-k8a', 'run-1', '2026-10-20T07:00:00.100000-05:00', 'out/a')
    const delB = deleteOperation('op-delete-k8b', 'run-1', '2026-10-20T12:00:00.199999Z', 'out/b')
    useChatStore().toolOperationsByConversation.set('c1', new Map([[delA.id, delA], [delB.id, delB]]))
    terminalRunEvent('evt-run-succeeded-k8', 1)
    await settle()

    expect(mappedPath(wrapper, 'artifact-reg-k8a')).toBeNull()
    expect(mappedPath(wrapper, 'artifact-reg-k8b')).toBe('out/b')
    expect(entryBadge(wrapper, 'out/a')).toBe(false)
    expect(entryBadge(wrapper, 'out/b')).toBe(true)
    wrapper.unmount()
  })

  it('breaks a replay tie between differing fractional precisions on the id', async () => {
    // .1+00:00 and .10Z name the SAME instant. The API read orders equal
    // timestamps by id, so the move ('op-a-...') runs first and the register
    // ('op-z-...') last: the registered path is what remains. A string compare
    // reads '.1+00:00' < '.10Z' and puts the register first.
    mockWorkspaceApi.get.mockResolvedValue(panelWorkspaceResponse([panelArtifactSummary]) as never)
    panelTree([
      { path: 'out/report.md', name: 'report.md', size: 64 },
      { path: 'ship/report.md', name: 'report.md', size: 64 },
    ])

    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    await openAllFilesTab(wrapper)

    const register = registerOperation('op-z-register-k9', 'run-1', '2026-12-12T10:00:00.1+00:00', 'out/report.md', 'artifact-run-1')
    const move = moveOperation('op-a-move-k9', 'run-1', '2026-12-12T10:00:00.10Z', 'out', 'ship')
    useChatStore().toolOperationsByConversation.set('c1', new Map([[move.id, move], [register.id, register]]))
    terminalRunEvent('evt-run-succeeded-k9', 1)
    await settle()

    expect(mappedPath(wrapper, 'artifact-run-1')).toBe('out/report.md')
    expect(entryBadge(wrapper, 'out/report.md')).toBe(true)
    expect(entryBadge(wrapper, 'ship/report.md')).toBe(false)
    wrapper.unmount()
  })

  it('keeps a seeded mapping when a register operation recorded an earlier path', async () => {
    // The same cutoff on the register effect: the run's registration of out/a
    // at t0 is history, and the row the files list carries names out/b as the
    // path its artifact's bytes sit at NOW, at t1. Replaying the older register
    // must not move the row back to a path the durable read rejected.
    mockWorkspaceApi.get.mockResolvedValue(panelWorkspaceResponse([
      seededArtifact('artifact-reg-k10', 'main.py', 'out/b', '2026-10-20T12:00:10Z'),
    ]) as never)
    panelTree([
      { path: 'out/a', name: 'a.py', size: 8 },
      { path: 'out/b', name: 'main.py', size: 42 },
    ])

    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    await openAllFilesTab(wrapper)
    expect(mappedPath(wrapper, 'artifact-reg-k10')).toBe('out/b')

    const register = registerOperation('op-register-k10', 'run-1', '2026-10-20T12:00:00Z', 'out/a', 'artifact-reg-k10')
    useChatStore().toolOperationsByConversation.set('c1', new Map([[register.id, register]]))
    terminalRunEvent('evt-run-succeeded-k10', 1)
    await settle()

    expect(mappedPath(wrapper, 'artifact-reg-k10')).toBe('out/b')
    expect(entryBadge(wrapper, 'out/b')).toBe(true)
    expect(entryBadge(wrapper, 'out/a')).toBe(false)
    wrapper.unmount()
  })

  it('lands a run-driven register at the same instant a seeded mapping became true', async () => {
    // The same-instant pin: the run's register and the files-list seed name the
    // SAME instant to the microsecond. The baseline is inclusive, so the register
    // effect still lands on its own artifact key — and it writes that key only:
    // the seeded mapping for a DIFFERENT artifact on the same path is not erased.
    const instant = '2026-12-12T10:00:00.100000+00:00'
    mockWorkspaceApi.get.mockResolvedValue(panelWorkspaceResponse([
      seededArtifact('artifact-reg-k11', 'main.py', 'out/old.md', instant),
      seededArtifact('artifact-seed-k11', 'other.md', 'out/a', instant),
    ]) as never)
    panelTree([
      { path: 'out/a', name: 'other.md', size: 8 },
      { path: 'out/old.md', name: 'main.py', size: 42 },
    ])

    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    await openAllFilesTab(wrapper)
    expect(mappedPath(wrapper, 'artifact-reg-k11')).toBe('out/old.md')
    expect(mappedPath(wrapper, 'artifact-seed-k11')).toBe('out/a')

    const register = registerOperation('op-register-k11', 'run-1', instant, 'out/a', 'artifact-reg-k11', [
      artifactSummary('artifact-reg-k11', 'main.py', instant),
    ])
    useChatStore().toolOperationsByConversation.set('c1', new Map([[register.id, register]]))
    terminalRunEvent('evt-run-succeeded-k11', 1)
    await settle()

    // The register at the mapping's OWN instant applies (inclusive baseline):
    // the registered artifact carries the operation's path...
    expect(mappedPath(wrapper, 'artifact-reg-k11')).toBe('out/a')
    // ...and the seeded mapping of the different artifact on that path stands.
    expect(mappedPath(wrapper, 'artifact-seed-k11')).toBe('out/a')
    expect(entryBadge(wrapper, 'out/a')).toBe(true)
    expect(entryBadge(wrapper, 'out/old.md')).toBe(false)
    wrapper.unmount()
  })

  it('keeps the no-cutoff behavior for a mapping whose created_at is unreadable', async () => {
    // The permissive fallback, pinned through the observable outcome: a mapping
    // seeded with an unparseable created_at has no readable baseline, so the
    // replay keeps its pre-fix no-cutoff behavior — the delete still drops it
    // and the move still relocates the other. A strict reading that refused
    // unreadable baselines would leave both untouched.
    mockWorkspaceApi.get.mockResolvedValue(panelWorkspaceResponse([
      seededArtifact('artifact-reg-k12', 'main.py', 'out/a', 'not-a-timestamp'),
      seededArtifact('artifact-reg-k12b', 'deep.md', 'out/notes/deep.md', 'not-a-timestamp'),
    ]) as never)
    panelTree([
      { path: 'out/a', name: 'main.py', size: 42 },
      { path: 'out/notes/deep.md', name: 'deep.md', size: 8 },
      { path: 'ship/notes/deep.md', name: 'deep.md', size: 8 },
    ])

    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    await openAllFilesTab(wrapper)
    expect(mappedPath(wrapper, 'artifact-reg-k12')).toBe('out/a')
    expect(mappedPath(wrapper, 'artifact-reg-k12b')).toBe('out/notes/deep.md')

    const del = deleteOperation('op-delete-k12', 'run-1', '2026-10-20T12:00:00Z', 'out/a')
    const move = moveOperation('op-move-k12', 'run-1', '2026-10-20T12:00:05Z', 'out', 'ship')
    useChatStore().toolOperationsByConversation.set('c1', new Map([[del.id, del], [move.id, move]]))
    terminalRunEvent('evt-run-succeeded-k12', 1)
    await settle()

    expect(mappedPath(wrapper, 'artifact-reg-k12')).toBeNull()
    expect(mappedPath(wrapper, 'artifact-reg-k12b')).toBe('ship/notes/deep.md')
    // The artifact rows outlive the files: the dropped mapping leaves the row.
    expect(wrapper.element.querySelector('[data-artifact-id="artifact-reg-k12"]')).toBeTruthy()
    expect(entryBadge(wrapper, 'out/a')).toBe(false)
    expect(entryBadge(wrapper, 'ship/notes/deep.md')).toBe(true)
    wrapper.unmount()
  })

  it('uploads selected files, renders attachment chips, sends artifact_ids, and clears chips after send', async () => {
    mockConnectorsApi.getProjectCapabilities.mockResolvedValue({
      data: [{
        id: 'workspace_read', version: '1.0.0', manifest_digest: 'w'.repeat(64),
        input_schema: {}, output_schema: {}, effect: 'read_only_local',
        permitted: true, enabled: true, available: true, unavailable_reason: null,
        required_connector_kinds: [], connector_readiness: {},
      }],
    } as never)
    const uploadedSummary = {
      id: 'art-upload-1',
      sha256: 'a'.repeat(64),
      size_bytes: 11,
      media_type: 'text/plain',
      conversation_id: 'c1',
      project_id: 'project-1',
      name: 'readme.md',
      source: 'upload',
      status: 'ready',
      created_at: '2026-12-16T00:00:00Z',
      expires_at: null,
    }
    mockArtifactsApi.upload.mockResolvedValue({ data: uploadedSummary } as never)
    mockWorkspaceApi.get.mockResolvedValue({
      data: {
        workspace: {
          id: 'workspace-c1', conversation_id: 'c1', project_id: 'project-1',
          schema_version: 1, storage_id: 'storage-1', status: 'available', created_at: '',
          quota: { committed_bytes: 11, committed_count: 1, reserved_bytes: 0, reserved_count: 0, max_bytes: 1000, max_count: 10 },
        },
        files: { items: [uploadedSummary], next_cursor: null },
      },
    } as never)

    const { wrapper } = await mountWithRouter(ChatView, '/conversation/c1')
    await vi.waitFor(() => expect(wrapper.text()).toContain('Staging deployed successfully.'), { timeout: wait })
    useAgentModeStore().reset()
    const chat = useChatStore()
    chat.profileError = null
    chat.selectedFallbackIds = []
    chat.modelProfiles = {
      default_profile_id: 'primary-fixture',
      profiles: [{
        profile_id: 'primary-fixture',
        label: 'Fixture primary',
        adapter: 'openai',
        model: 'gpt-6-luna',
        destination_label: 'fixture.provider.test',
        capabilities: { context_tokens: 8192, tool_calling: false, tool_calls: true },
        available: true,
        reason: null,
        explanation: '',
        allowed_fallback_profile_ids: [],
      }],
    }
    await nextTick()
    const input = wrapper.get('[data-testid="file-upload-input"]').element as HTMLInputElement
    const file = new File(['hello world'], 'readme.md', { type: 'text/markdown' })
    Object.defineProperty(input, 'files', { configurable: true, value: [file] })
    await wrapper.get('[data-testid="file-upload-input"]').trigger('change')

    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="attachment-chip"]').exists()).toBe(true)
      expect(wrapper.get('[data-testid="attachment-chip"]').text()).toContain('readme.md')
    }, { timeout: wait })
    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="attachment-chip"] i.pi-check').exists()).toBe(true)
    }, { timeout: wait })

    await wrapper.get('[data-testid="composer"] textarea').setValue('summarize readme')
    expect(wrapper.find('[data-testid="composer"] span.text-destructive').exists()).toBe(false)
    expect(wrapper.get('[data-testid="composer"] button[type="submit"]').attributes('disabled')).toBeUndefined()
    await wrapper.get('[data-testid="composer"]').trigger('submit')

    await vi.waitFor(() => expect(mockRunsApi.submitMessage).toHaveBeenCalledTimes(1), { timeout: wait })
    expect(mockRunsApi.submitMessage.mock.calls[0][1]).toMatchObject({
      content: 'summarize readme',
      enable_tools: true,
      artifact_ids: ['art-upload-1'],
    })
    await vi.waitFor(() => {
      expect(wrapper.findAll('[data-testid="attachment-chip"]')).toHaveLength(0)
    }, { timeout: wait })
    const userBubble = wrapper.findAll('[data-testid="bubble-user"]').at(-1)!
    expect(userBubble.get('[data-testid="message-attachment"]').text()).toContain('readme.md')

    mockWorkspaceApi.readFile.mockResolvedValue({
      data: {
        artifact_id: 'art-upload-1',
        sha256: 'a'.repeat(64),
        content: '# Hello from readme',
        offset: 0,
        next_offset: null,
      },
    } as never)
    expect(wrapper.find('[data-testid="conversation-files-panel"]').exists()).toBe(false)
    await userBubble.get('[data-testid="message-attachment"]').trigger('click')

    await vi.waitFor(() => {
      expect(wrapper.find('[data-testid="conversation-files-panel"]').exists()).toBe(true)
      expect(wrapper.get('[data-testid="selected-file-content"]').text()).toContain('# Hello from readme')
    }, { timeout: wait })
    expect(mockWorkspaceApi.readFile).toHaveBeenCalledWith('c1', 'art-upload-1', { max_bytes: 16 * 1024 })

    // Clicking the file tag again keeps the preview open rather than toggling it closed.
    await userBubble.get('[data-testid="message-attachment"]').trigger('click')
    await nextTick()
    expect(wrapper.get('[data-testid="selected-file-content"]').text()).toContain('# Hello from readme')
    wrapper.unmount()
  })
})
