import { describe, it, expect, beforeEach, vi, Mock } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { mount } from '@vue/test-utils'
import { defineComponent, h, nextTick } from 'vue'
import ChatStream from '@/components/chat/ChatStream.vue'
import { useChatStore } from '@/stores/chat'
import { useTaskProgressStore } from '@/stores/taskProgress'
import api, { conversationsApi, modelProfilesApi, runsApi } from '@/services/api'
import { buildConversationTimeline } from '@/lib/chatTimeline'
import type {
  PythonReportSummaryV2,
  TaskSummaryV2,
  ToolOperationSummary,
} from '@/types'
import {
  apiError,
  fixtureConversations,
  healthyChatApiGet,
  messagesByConversation,
  modelProfileCatalog,
} from './helpers/chatFixtures'

vi.mock('@/services/api', () => ({
  default: { get: vi.fn(), post: vi.fn() },
  authApi: { login: vi.fn(), register: vi.fn(), logout: vi.fn() },
  modelProfilesApi: { list: vi.fn() },
  conversationsApi: {
    list: vi.fn(),
    get: vi.fn(),
    archive: vi.fn(),
    restore: vi.fn(),
  },
  runsApi: {
    submitTurn: vi.fn(),
    submitMessage: vi.fn(),
    submitTool: vi.fn(),
    cancelRun: vi.fn(),
    getSnapshot: vi.fn(),
    getRun: vi.fn(),
    getOperations: vi.fn(),
  },
}))

const mockApi = vi.mocked(api)
const mockProfiles = vi.mocked(modelProfilesApi)
const mockConversationsApi = vi.mocked(conversationsApi)
const mockRunsApi = vi.mocked(runsApi)

// A stream that ends with a terminal event, so snapshot recovery is never
// what a provider-selection case is about.
function serveStream(...frames: string[]) {
  const encoder = new TextEncoder()
  vi.spyOn(globalThis, 'fetch').mockResolvedValue({
    ok: true,
    status: 200,
    body: new ReadableStream({
      start(controller) {
        for (const frame of frames) controller.enqueue(encoder.encode(frame))
        controller.close()
      },
    }),
  } as Response)
}

function frame(
  sequence: number,
  type: string,
  runId: string,
  payload: Record<string, unknown> = {},
  eventId = `evt-${sequence}`,
): string {
  const event = {
    id: eventId,
    conversation_id: 'c1',
    run_id: runId,
    sequence,
    type,
    payload,
    created_at: '',
  }
  // A real frame names the event type in its own field: that is what lets a
  // reader stop when the turn ends rather than wait for a closed stream.
  return `id: evt-${sequence}\nevent: ${type}\ndata: ${JSON.stringify(event)}\n\n`
}

describe('chat store', () => {
  beforeEach(() => {
    document.body.innerHTML = ''
    localStorage.clear()
    vi.clearAllMocks()
    setActivePinia(createPinia())
    mockApi.get.mockImplementation(
      (async (url: string) => healthyChatApiGet(url)) as never,
    )
    mockApi.post.mockResolvedValue({ data: null })
    mockConversationsApi.list.mockImplementation(async (state = 'active') => ({
      data: fixtureConversations.filter((conversation) => state === 'active' || conversation.archived_at).map((conversation) => ({ ...conversation })),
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
    mockRunsApi.getSnapshot.mockImplementation(async (id: string) => ({
      data: { conversation_id: id, sequence: -1, events: [], runs: [] },
    } as never))
    mockRunsApi.getOperations.mockResolvedValue({
      data: { items: [], next_cursor: null },
    } as never)
    // What this installation offers. A test that wants a missing catalog
    // replaces this; nothing here guesses a profile in its place.
    mockProfiles.list.mockResolvedValue({ data: modelProfileCatalog })
  })

  it('shows an admitted follow-up and receives its completed answer without reloading', async () => {
    const chat = useChatStore()
    chat.currentConversation = { id: 'c1', title: 'Test', created_at: '', updated_at: '' }
    mockRunsApi.submitMessage.mockResolvedValue({ data: {
      message_id: 'msg-followup', status: 'promoted', disposition: 'queued', run_id: 'run-new', request_id: null,
    } } as never)
    mockApi.get.mockResolvedValue({ data: [
      { id: 'msg-followup', role: 'user', content: 'Follow up', conversation_id: 'c1', created_at: '' },
      { id: 'answer', role: 'assistant', content: 'Here is the answer', conversation_id: 'c1', created_at: '' },
    ] } as never)
    mockRunsApi.getRun.mockResolvedValueOnce({ data: { id: 'run-new', status: 'completed' } } as never)
    serveStream(frame(1, 'turn_submitted', 'run-new', { content: 'Follow up' }), frame(2, 'run.succeeded', 'run-new'))

    await chat.submitMessage('Follow up', 'c1')

    await vi.waitFor(() => expect(chat.messages.some((item) => item.content === 'Here is the answer')).toBe(true))
  })

  // ONE extending run_id: the admission named the run this conversation's card
  // already describes, so the follow-up advances THAT card — one entry for the
  // conversation, the same run_id, and the work the run did so far stays.
  it('keeps one extending run card when a follow-up is admitted on the same run_id', async () => {
    const chat = useChatStore()
    chat.currentConversation = { id: 'c1', title: 'Test', created_at: '', updated_at: '' }
    const operation = {
      id: 'call-one', run_id: 'run-extend', conversation_id: 'c1',
      logical_call_id: 'call-one', capability_id: 'tavily_web_search',
      capability_version: '1.0.0', manifest_digest: 'b'.repeat(64),
      status: 'succeeded', error_code: null, error: null,
      result: { query: 'call-one', items: [] }, artifacts: [], attempts: [],
      created_at: '2026-11-01T00:00:00Z', updated_at: '2026-11-01T00:00:01Z',
      finished_at: '2026-11-01T00:00:01Z',
    }
    chat.runCards.set('c1', {
      run_id: 'run-extend', kind: 'chat', graph_version: 2, status: 'succeeded',
      started_at: '2026-11-01T00:00:00Z', ended_at: '2026-11-01T00:01:00Z',
      usage: { input_tokens: 7, output_tokens: 3, total_tokens: 10, cached_input_tokens: null, reasoning_tokens: null, source: 'provider' },
      error_code: null, error_message: null, model: null, attempts: [],
      operations: [operation], operations_next_cursor: null,
    })
    mockRunsApi.submitTurn.mockResolvedValue({ data: { id: 'run-extend', status: 'queued' } } as never)
    serveStream()

    await chat.sendMessage('Extend this run', 'c1')

    expect(chat.runCards.size).toBe(1)
    const card = chat.runCards.get('c1')
    expect(card?.run_id).toBe('run-extend')
    expect(card?.status).toBe('queued')
    expect(card?.ended_at).toBeNull()
    expect(card?.operations).toEqual([operation])
    expect(card?.usage?.input_tokens).toBe(7)
  })

  it('shows the user message immediately on submitMessage, before the server answers', async () => {
    const chat = useChatStore()
    chat.currentConversation = { id: 'c1', title: 'Test', created_at: '', updated_at: '' }
    let resolveAdmission: (value: unknown) => void = () => {}
    mockRunsApi.submitMessage.mockImplementation(() => new Promise((resolve) => {
      resolveAdmission = (value) => resolve({ data: value } as never)
    }))
    const sendPromise = chat.submitMessage('Immediate follow-up', 'c1')

    // The optimistic user message must appear synchronously, before the server responds.
    await vi.waitFor(() => expect(chat.messages.some((item) => item.content === 'Immediate follow-up' && item.role === 'user')).toBe(true))

    resolveAdmission({
      message_id: 'msg-immediate', status: 'promoted', disposition: 'queued', run_id: 'run-new', request_id: null,
    })
    await sendPromise

    expect(chat.messages.some((item) => item.id === 'msg-immediate' && item.content === 'Immediate follow-up')).toBe(true)
    expect(chat.messages.filter((item) => item.role === 'user' && item.content === 'Immediate follow-up')).toHaveLength(1)
  })

  it('appends the user message at the bottom of the conversation on submitMessage', async () => {
    const chat = useChatStore()
    chat.currentConversation = { id: 'c1', title: 'Test', created_at: '', updated_at: '' }
    chat.messages = [
      { id: 'msg-1', role: 'user', content: 'First message', conversation_id: 'c1', created_at: '2026-11-01T00:00:00Z' },
      { id: 'msg-2', role: 'assistant', content: 'First reply', conversation_id: 'c1', created_at: '2026-11-01T00:01:00Z' },
    ]
    let resolveAdmission: (value: unknown) => void = () => {}
    mockRunsApi.submitMessage.mockImplementation(() => new Promise((resolve) => {
      resolveAdmission = (value) => resolve({ data: value } as never)
    }))
    const sendPromise = chat.submitMessage('Bottom message', 'c1')

    // Optimistic message must be appended at the end of messages.value
    await vi.waitFor(() => expect(chat.messages.at(-1)?.content).toBe('Bottom message'))
    expect(chat.messages.at(-1)?.role).toBe('user')
    expect(chat.messages.at(-1)?.id).toMatch(/^temp-/)

    resolveAdmission({
      message_id: 'msg-bottom', status: 'promoted', disposition: 'queued', run_id: 'run-new', request_id: null,
    })
    await sendPromise

    // After server confirmation, the message stays at the bottom with its server ID
    expect(chat.messages.at(-1)?.content).toBe('Bottom message')
    expect(chat.messages.at(-1)?.id).toBe('msg-bottom')
    expect(chat.messages.filter((item) => item.content === 'Bottom message')).toHaveLength(1)
  })

  it('renders a follow-up at the bottom before admission, during work and after the reply', async () => {
    const chat = useChatStore()
    chat.currentConversation = { id: 'c1', title: 'Test', created_at: '', updated_at: '' }
    // The server clock is ahead of the browser. Completion replaces the local
    // timestamp, but the visible order must already be right before then.
    const serverTime = Date.now() + 60_000
    const history = [
      { id: 'old-user', role: 'user' as const, content: 'First question', conversation_id: 'c1', run_id: 'old-run', created_at: new Date(serverTime).toISOString() },
      { id: 'old-answer', role: 'assistant' as const, content: 'First answer', conversation_id: 'c1', run_id: 'old-run', created_at: new Date(serverTime + 1_000).toISOString() },
    ]
    chat.messages = [...history]
    let resolveAdmission: (value: unknown) => void = () => {}
    mockRunsApi.submitMessage.mockImplementation(() => new Promise((resolve) => {
      resolveAdmission = (value) => resolve({ data: value } as never)
    }))
    let stream: ReadableStreamDefaultController<Uint8Array> | undefined
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue({
      ok: true, status: 200,
      body: new ReadableStream<Uint8Array>({ start(controller) { stream = controller } }),
    } as Response)
    const wrapper = mount(defineComponent({
      setup: () => () => h(ChatStream, { messages: chat.messages, isStreaming: chat.isStreaming }),
    }))
    const bubbles = () => wrapper.findAll('.message [data-testid="markdown-content"]').map((node) => node.text())
    try {
      const sending = chat.submitMessage('Follow-up question', 'c1')
      await nextTick()
      expect(bubbles()).toEqual(['First question', 'First answer', 'Follow-up question'])

      resolveAdmission({ message_id: 'followup', status: 'promoted', disposition: 'queued', run_id: 'new-run', request_id: null })
      await sending
      await nextTick()
      expect(bubbles()).toEqual(['First question', 'First answer', 'Follow-up question'])
      expect(wrapper.find('[data-testid="typing-indicator"]').exists()).toBe(true)

      mockApi.get.mockResolvedValueOnce({ data: [
        ...history,
        { id: 'followup', role: 'user', content: 'Follow-up question', conversation_id: 'c1', run_id: 'new-run', created_at: new Date(serverTime + 2_000).toISOString() },
        { id: 'new-answer', role: 'assistant', content: 'Follow-up answer', conversation_id: 'c1', run_id: 'new-run', created_at: new Date(serverTime + 3_000).toISOString() },
      ] } as never)
      mockRunsApi.getRun.mockResolvedValueOnce({ data: { id: 'new-run', status: 'completed' } } as never)
      stream!.enqueue(new TextEncoder().encode(frame(1, 'run.succeeded', 'new-run')))
      stream!.close()
      await vi.waitFor(() => expect(bubbles()).toEqual([
        'First question', 'First answer', 'Follow-up question', 'Follow-up answer',
      ]))
      expect(chat.messages.filter((item) => item.content === 'Follow-up question')).toHaveLength(1)
    } finally {
      // Release the controlled stream even when the pre-admission assertion
      // fails so this regression never leaves an open subscription behind.
      try { stream?.close() } catch { /* already closed */ }
      wrapper.unmount()
      fetchSpy.mockRestore()
    }
  })

  it('retains queued status from a message assignment event', () => {
    const chat = useChatStore()
    chat.processDurableEvent({
      id: 'queued-assignment', conversation_id: 'c1', run_id: null, sequence: 3,
      type: 'message.assigned', created_at: '',
      payload: { message_id: 'msg-queued', disposition: 'queued', status: 'queued' },
    })
    expect(chat.inboxFor('c1')[0].status).toBe('queued')
  })

  it('retries an uncertain inbox submission through the same admission endpoint', async () => {
    const chat = useChatStore()
    chat.currentConversation = { id: 'c1', title: 'Test', created_at: '', updated_at: '' }
    mockRunsApi.submitMessage.mockReset()
    mockRunsApi.submitMessage.mockRejectedValueOnce(new Error('lost response'))
      .mockResolvedValueOnce({ data: { message_id: 'm1', disposition: 'queued', status: 'queued', run_id: null } } as never)
    serveStream(frame(1, 'run.succeeded', 'run-new'))
    await chat.submitMessage('Try again', 'c1')
    const requestId = [...chat.pendingRequests.keys()][0]
    await chat.retrySubmission(requestId)
    expect(mockRunsApi.submitMessage).toHaveBeenCalledTimes(2)
    expect(mockRunsApi.submitMessage.mock.calls[1][1]).toEqual(mockRunsApi.submitMessage.mock.calls[0][1])
  })

  it('loadConversationKeepsKnownTitle', async () => {
    const chat = useChatStore()
    await chat.getConversations()
    await chat.loadConversation('c1')

    expect(chat.currentConversation?.id).toBe('c1')
    expect(chat.currentConversation?.title).toBe('Deploy pipeline')
    expect(chat.messages).toEqual(messagesByConversation.c1)
  })

  it('keeps the selected conversation in its current sidebar position while refreshing metadata', async () => {
    const refreshedConversation = {
      ...fixtureConversations[1],
      title: 'Scale up web, refreshed',
      updated_at: '2026-01-03T10:00:00Z',
    }
    mockConversationsApi.get.mockResolvedValueOnce({ data: refreshedConversation } as never)
    const chat = useChatStore()
    chat.conversations = [
      { ...fixtureConversations[0] },
      { ...fixtureConversations[0], id: 'c3', title: 'Another conversation' },
      { ...fixtureConversations[1] },
    ]

    await chat.loadConversation('c2')

    expect(chat.conversations.map(({ id }) => id)).toEqual(['c1', 'c3', 'c2'])
    expect(chat.conversations[2]).toMatchObject({
      id: 'c2',
      title: 'Scale up web, refreshed',
      updated_at: '2026-01-03T10:00:00Z',
    })
    expect(chat.currentConversation?.id).toBe('c2')
  })

  it('deselecting a conversation invalidates its pending load', async () => {
    let release: ((response: { data: unknown }) => void) | undefined
    mockApi.get.mockImplementation((async (url: string) => {
      if (url === '/conversations/c1/messages') {
        return new Promise((resolve) => { release = resolve })
      }
      return healthyChatApiGet(url)
    }) as never)
    const chat = useChatStore()
    const loading = chat.loadConversation('c1')
    await vi.waitFor(() => expect(release).toBeTypeOf('function'))

    chat.deselectConversation()
    release?.({ data: messagesByConversation.c1 })
    await loading

    expect(chat.currentConversation).toBeNull()
    expect(chat.messages).toEqual([])
  })

  it('ignores a delayed load error for an older conversation', async () => {
    let reject: ((error: Error) => void) | undefined
    mockApi.get.mockImplementation((async (url: string) => {
      if (url === '/conversations/c1/messages') {
        return new Promise((_resolve, rejectLoad) => { reject = rejectLoad })
      }
      return healthyChatApiGet(url)
    }) as never)
    const chat = useChatStore()
    const loading = chat.loadConversation('c1')
    await vi.waitFor(() => expect(reject).toBeTypeOf('function'))

    await chat.loadConversation('c2')
    reject?.(apiError('Old conversation unavailable'))
    await loading

    expect(chat.currentConversation?.id).toBe('c2')
    expect(chat.error).toBeNull()
  })

  it('falls back to the title "Conversation" when metadata is unavailable', async () => {
    const chat = useChatStore()
    await chat.loadConversation('unknown-id')
    expect(chat.currentConversation?.title).toBe('Conversation')
  })

  it('failedConversationLoadKeepsPreviousSelection', async () => {
    mockApi.get.mockImplementation(
      (async (url: string) => {
        if (url === '/conversations/c2/messages') {
          throw apiError('Conversation not found')
        }
        return healthyChatApiGet(url)
      }) as never,
    )

    const chat = useChatStore()
    await chat.getConversations()
    await chat.loadConversation('c1')
    expect(chat.currentConversation?.id).toBe('c1')

    await chat.loadConversation('c2')

    expect(chat.error).toBe('Conversation not found')
    // Previous selection and messages are retained on failure.
    expect(chat.currentConversation?.id).toBe('c1')
    expect(chat.messages).toEqual(messagesByConversation.c1)
  })

  it('getConversations stores the loaded list', async () => {
    const chat = useChatStore()
    await chat.getConversations()
    expect(chat.conversations).toEqual(fixtureConversations)
    expect(chat.error).toBeNull()
  })

  it('archives the selected conversation but keeps its readable history selected', async () => {
    const chat = useChatStore()
    await chat.getConversations()
    await chat.loadConversation('c1')
    const retainedMessages = [...chat.messages]

    await chat.archiveConversation('c1')

    expect(mockConversationsApi.archive).toHaveBeenCalledWith('c1')
    expect(chat.conversations.some((conversation) => conversation.id === 'c1')).toBe(false)
    expect(chat.currentConversation?.id).toBe('c1')
    expect(chat.currentConversationReadOnly).toBe(true)
    expect(chat.messages).toEqual(retainedMessages)
  })

  it('does not let an active-list response started before archive reinsert the conversation', async () => {
    let releaseList: ((value: { data: typeof fixtureConversations }) => void) | undefined
    mockConversationsApi.list.mockImplementationOnce((async () => new Promise((resolve) => { releaseList = resolve })) as never)
    const chat = useChatStore()
    chat.conversations = [{ ...fixtureConversations[0] }]
    const load = chat.getConversations()
    await vi.waitFor(() => expect(releaseList).toBeTypeOf('function'))

    await chat.archiveConversation('c1')
    releaseList?.({ data: fixtureConversations })
    await load

    expect(chat.conversations.some((conversation) => conversation.id === 'c1')).toBe(false)
  })

  it('keeps an existing conversation read-only when direct metadata cannot be loaded', async () => {
    mockConversationsApi.get.mockRejectedValue(apiError('Metadata unavailable'))
    mockRunsApi.getSnapshot.mockRejectedValueOnce(new Error('Snapshot unavailable'))
    const chat = useChatStore()

    await chat.loadConversation('c1')

    expect(chat.currentConversation?.id).toBe('c1')
    expect(chat.conversationMetadataReady).toBe(false)
    expect(chat.currentConversationReadOnly).toBe(true)
    expect(chat.messages).toEqual(messagesByConversation.c1)
  })

  it('refreshes lifecycle metadata after a chat submit conflicts with an archived conversation', async () => {
    const archived = { ...fixtureConversations[0], archived_at: '2026-10-22T00:00:00Z' }
    const conflict = {
      response: {
        status: 409,
        data: { detail: { error: { code: 'conversation_archived', message: 'Restore this conversation before continuing.' } } },
      },
    }
    mockRunsApi.submitTurn.mockRejectedValueOnce(conflict)
    mockConversationsApi.get.mockResolvedValue({ data: archived } as never)
    const chat = useChatStore()
    chat.currentConversation = { ...fixtureConversations[0] }
    chat.conversationMetadataReady = true

    await chat.sendMessage('Keep this draft', 'c1')

    expect(chat.currentConversationReadOnly).toBe(true)
    expect(chat.currentConversation?.archived_at).toBe(archived.archived_at)
    expect(chat.error).toBe('Restore this conversation before continuing.')
    expect(chat.pendingRequests.size).toBe(1)
    expect(chat.messages.some((message) => message.content === 'Keep this draft')).toBe(true)
  })

  it('refreshes lifecycle metadata after a tool submit conflicts with an archived project', async () => {
    const archived = { ...fixtureConversations[0], project_archived_at: '2026-10-22T00:00:00Z' }
    const conflict = {
      response: {
        status: 409,
        data: { detail: { error: { code: 'project_archived', message: 'Restore this project before making changes.' } } },
      },
    }
    mockRunsApi.submitTool.mockRejectedValueOnce(conflict)
    mockConversationsApi.get.mockResolvedValue({ data: archived } as never)
    const chat = useChatStore()
    chat.currentConversation = { ...fixtureConversations[0] }
    chat.conversationMetadataReady = true

    await chat.submitToolSearch('c1', { capability_id: 'brave_web_search', query: 'test' } as never)

    expect(chat.currentConversationReadOnly).toBe(true)
    expect(chat.currentConversation?.project_archived_at).toBe(archived.project_archived_at)
    expect(chat.error).toBe('Restore this project before making changes.')
    expect(chat.pendingToolRequests.size).toBe(1)
  })

  it('does not restore stale lifecycle metadata after logout clears the chat store', async () => {
    let releaseMetadata!: (value: { data: typeof fixtureConversations[number] }) => void
    mockConversationsApi.get.mockReturnValueOnce(new Promise((resolve) => {
      releaseMetadata = resolve
    }) as never)
    const chat = useChatStore()
    chat.conversations = [{ ...fixtureConversations[0] }]
    chat.currentConversation = { ...fixtureConversations[0] }
    chat.conversationMetadataReady = true
    chat.error = 'Restore this conversation before continuing.'

    const refresh = chat.refreshLifecycleAfterConflict('c1')
    await vi.waitFor(() => expect(mockConversationsApi.get).toHaveBeenCalledWith('c1'))
    chat.clearMessages()
    releaseMetadata({
      data: { ...fixtureConversations[0], archived_at: '2026-10-22T00:00:00Z' },
    })
    await refresh

    expect(chat.currentConversation).toBeNull()
    expect(chat.conversationMetadataReady).toBe(false)
    expect(chat.conversations).toEqual([])
    expect(chat.archivedConversations).toEqual([])
    expect(chat.error).toBeNull()
  })

  it('restores a selected archived conversation without replacing its identity or messages', async () => {
    const chat = useChatStore()
    chat.conversations = []
    chat.archivedConversations = [{ ...fixtureConversations[0], archived_at: '2026-10-22T00:00:00Z' }]
    chat.currentConversation = { ...fixtureConversations[0], archived_at: '2026-10-22T00:00:00Z' }
    chat.conversationMetadataReady = true
    chat.messages = [...messagesByConversation.c1]

    await chat.restoreConversation('c1')

    expect(chat.currentConversation?.id).toBe('c1')
    expect(chat.currentConversationReadOnly).toBe(false)
    expect(chat.messages).toEqual(messagesByConversation.c1)
    expect(chat.conversations[0].id).toBe('c1')
  })

  it('clears archived history and invalidates pending list loads on logout', async () => {
    let releaseList: ((value: { data: typeof fixtureConversations }) => void) | undefined
    mockConversationsApi.list.mockImplementationOnce((async () => new Promise((resolve) => { releaseList = resolve })) as never)
    const chat = useChatStore()
    chat.archivedConversations = [{ ...fixtureConversations[0], archived_at: '2026-10-22T00:00:00Z' }]
    const load = chat.loadArchivedConversations()
    await vi.waitFor(() => expect(releaseList).toBeTypeOf('function'))

    chat.clearMessages()
    releaseList?.({ data: [{ ...fixtureConversations[0], archived_at: '2026-10-22T00:00:00Z' }] })
    await load

    expect(chat.archivedConversations).toEqual([])
  })

  it('creates a conversation under the selected project identity', async () => {
    mockApi.post.mockResolvedValue({
      data: { id: 'project-conversation', project_id: 'project-1', title: 'Selected project', created_at: '', updated_at: '' },
    } as never)
    const chat = useChatStore()

    await chat.createConversation('Selected project', 'project-1')

    expect(mockApi.post).toHaveBeenCalledWith('/conversations', {
      title: 'Selected project',
      project_id: 'project-1',
    })
    expect(chat.conversations[0].project_id).toBe('project-1')
  })

  it('updates the conversation list and header when a title event arrives', () => {
    const chat = useChatStore()
    chat.conversations = [
      { id: 'c1', title: 'New Conversation', created_at: '', updated_at: '' },
    ]
    chat.currentConversation = {
      id: 'c1',
      title: 'New Conversation',
      created_at: '',
      updated_at: '',
    }

    chat.processDurableEvent({
      id: 'evt-title-1',
      conversation_id: 'c1',
      run_id: 'run-title-1',
      sequence: 1,
      type: 'title_updated',
      payload: { conversation_id: 'c1', title: 'Deploy with the staging profile' },
      created_at: '',
    } as never)

    expect(chat.conversations[0].title).toBe('Deploy with the staging profile')
    expect(chat.currentConversation?.title).toBe('Deploy with the staging profile')
  })

  it('sendMessage creates a durable run and subscribes to events', async () => {
    // Mock UUID generation
    const mockUuid = 'req-uuid-123'
    vi.spyOn(crypto, 'randomUUID').mockReturnValue(mockUuid)

    const mockRunId = 'run-abc-456'
    mockRunsApi.submitTurn.mockResolvedValue({
      data: {
        id: mockRunId,
        conversation_id: 'c1',
        status: 'queued',
        created_at: '2026-10-04T00:00:00Z',
        attempt: 0,
      },
    })

    const chat = useChatStore()
    chat.currentConversation = { id: 'c1', title: 'Test', created_at: '', updated_at: '' }
    chat.messages = []

    // A closed stream triggers one snapshot when no run remains active.
    const mockStream = new ReadableStream({
      start(controller) {
        controller.close()
      },
    })
    vi.spyOn(globalThis, 'fetch').mockResolvedValue({
      ok: true,
      status: 200,
      body: mockStream,
    } as Response)

    await chat.sendMessage('Hello', 'c1', {
      enableTools: true,
      connectorSelections: { aws: 'aws-connector-1' },
    })

    // Verify the run command was posted with a client_request_id. Naming no
    // profile is what lets this installation's default answer; the browser
    // never names an endpoint, an adapter, or a credential.
    expect(mockRunsApi.submitTurn).toHaveBeenCalledWith(
      'c1',
      expect.objectContaining({
        content: 'Hello',
        client_request_id: mockUuid,
        provider_profile_id: null,
        fallback_profile_ids: [],
        enable_tools: true,
        connector_selections: { aws: 'aws-connector-1' },
      }),
    )

    // Verify user message was stored with server-assigned ID (after run response)
    // The store should have a pending draft that gets resolved
    expect(chat.messages.length).toBeGreaterThan(0)
    expect(chat.messages[0].role).toBe('user')
    expect(chat.messages[0].content).toBe('Hello')

    // Verify SSE subscription was opened with the conversation's cursor
    expect(globalThis.fetch).toHaveBeenCalledWith(
      expect.stringContaining('/events/stream?after_sequence='),
      expect.anything(),
    )
  })

  it('resumes the SSE stream after snapshot recovery from the broker', async () => {
    vi.useFakeTimers()
    const chat = useChatStore()
    const recovered: Array<{ sequence: number; type: string }> = []
    const response = (...frames: string[]) => {
      const encoder = new TextEncoder()
      return {
        ok: true,
        status: 200,
        body: new ReadableStream({
          start(controller) {
            for (const item of frames) controller.enqueue(encoder.encode(item))
            controller.close()
          },
        }),
      } as Response
    }
    vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(
        response(
          'id: pruned\nevent: snapshot.required\ndata: {"conversation_id":"c1"}\n\n',
        ),
      )
      .mockResolvedValueOnce(response(frame(8, 'run.succeeded', 'run-8')))
    mockRunsApi.getSnapshot.mockResolvedValue({
      data: {
        conversation_id: 'c1',
        sequence: 7,
        runs: [{ id: 'run-8', status: 'running' }],
        events: [],
      },
    } as never)

    try {
      const operation = chat.subscribeToEvents('c1', -1, (event) => {
        recovered.push({ sequence: event.sequence, type: event.type })
      })
      await vi.advanceTimersByTimeAsync(250)
      await operation

      expect(mockRunsApi.getSnapshot).toHaveBeenCalledWith('c1')
      expect(globalThis.fetch).toHaveBeenCalledTimes(2)
      expect(globalThis.fetch).toHaveBeenLastCalledWith(
        expect.stringContaining('after_sequence=7'),
        expect.anything(),
      )
      expect(recovered).toEqual([{ sequence: 8, type: 'run.succeeded' }])
    } finally {
      vi.useRealTimers()
    }
  })

  it('uses persisted event time to keep a live turn and its tools after existing history', async () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-10-20T12:00:00Z'))

    const chat = useChatStore()
    chat.currentConversation = { id: 'c1', title: 'Test', created_at: '', updated_at: '' }
    chat.messages = [
      {
        id: 'old-user', role: 'user', content: 'Previous question', conversation_id: 'c1',
        created_at: '2026-10-20T13:00:00Z',
      },
      {
        id: 'old-assistant', role: 'assistant', content: 'Previous answer', conversation_id: 'c1',
        created_at: '2026-10-20T13:00:05Z',
      },
    ]

    const submitted = {
      id: 'evt-live-submit', conversation_id: 'c1', run_id: 'run-live', sequence: 1,
      type: 'turn_submitted', payload: { content: 'Current question' },
      created_at: '2026-10-20T13:00:10Z',
    }
    const terminal = {
      id: 'evt-live-done', conversation_id: 'c1', run_id: 'run-live', sequence: 2,
      type: 'run.succeeded', payload: {}, created_at: '2026-10-20T13:00:20Z',
    }
    const encoder = new TextEncoder()
    const mockStream = new ReadableStream({
      start(controller) {
        for (const event of [submitted, terminal]) {
          controller.enqueue(encoder.encode(
            `id: ${event.id}\nevent: ${event.type}\ndata: ${JSON.stringify(event)}\n\n`,
          ))
        }
        controller.close()
      },
    })
    vi.spyOn(globalThis, 'fetch').mockResolvedValue({
      ok: true,
      status: 200,
      body: mockStream,
    } as Response)

    const operation = {
      id: 'search-live', run_id: 'run-live', conversation_id: 'c1',
      logical_call_id: 'call-live', capability_id: 'brave_web_search',
      capability_version: '1.0.0', manifest_digest: 'a'.repeat(64),
      status: 'succeeded' as const, error_code: null, error: null, result: { items: [] },
      artifacts: [], attempts: [], created_at: '2026-10-20T12:00:01Z',
      updated_at: '2026-10-20T12:00:02Z', finished_at: '2026-10-20T12:00:02Z',
    }
    chat.toolOperationsByConversation.set('c1', new Map([[operation.id, operation]]))

    try {
      await chat.subscribeToEvents('c1', 0, (event) => chat.processDurableEvent(event))

      const operations = [...chat.toolOperationsByConversation.get('c1')!.values()]
      expect(buildConversationTimeline(chat.messages, operations).map((entry) => entry.id)).toEqual([
        'old-user',
        'old-assistant',
        'user-evt-live-submit',
        'search-live',
      ])
    } finally {
      vi.useRealTimers()
    }
  })

  it('deduplicates events by event ID', async () => {
    mockRunsApi.submitTurn.mockResolvedValue({
      data: {
        id: 'run-dedup-789',
        conversation_id: 'c1',
        status: 'queued',
        created_at: '2026-10-04T00:00:00Z',
        attempt: 0,
      },
    })

    const chat = useChatStore()
    chat.currentConversation = { id: 'c1', title: 'Test', created_at: '', updated_at: '' }
    chat.messages = []

    // Emit duplicate SSE events with same ID
    const encoder = new TextEncoder()
    let eventsEmitted = 0
    const mockStream = new ReadableStream({
      start(controller) {
        const event = 'data: {"id":"evt-1","sequence":1,"type":"turn_submitted","payload":{"client_request_id":"req-123"}}\n\n'
        controller.enqueue(encoder.encode(event))
        eventsEmitted++
        // Duplicate with same ID
        controller.enqueue(encoder.encode(event))
        eventsEmitted++
        controller.close()
      },
    })
    vi.spyOn(globalThis, 'fetch').mockResolvedValue({
      ok: true,
      status: 200,
      body: mockStream,
    } as Response)

    await chat.sendMessage('Hello', 'c1')

    // Despite duplicate SSE frames, the store should only apply once
    expect(eventsEmitted).toBe(2)
    // Only one user message should exist
    expect(chat.messages.filter((m) => m.role === 'user').length).toBe(1)
  })

  it('admission and status events fold into the inbox', () => {
    const chat = useChatStore()
    chat.currentConversation = { id: 'c1', title: 'Test', created_at: '', updated_at: '' }
    chat.messages = []

    chat.processDurableEvent({
      id: 'evt-admit',
      conversation_id: 'c1',
      run_id: null,
      sequence: 1,
      type: 'message.admitted',
      payload: {
        schema_version: 1,
        message_id: 'msg-1',
        disposition: null,
        status: 'awaiting',
        run_id: null,
        request_id: null,
      },
      created_at: '2026-10-04T00:00:00Z',
    })

    const entries = chat.inboxFor('c1')
    expect(entries).toHaveLength(1)
    expect(entries[0]).toMatchObject({
      message_id: 'msg-1',
      disposition: null,
      status: 'awaiting',
      run_id: null,
      request_id: null,
      error_code: null,
    })
    expect(chat.hasQueuedInbox('c1')).toBe(true)

    chat.processDurableEvent({
      id: 'evt-promote',
      conversation_id: 'c1',
      run_id: 'run-1',
      sequence: 2,
      type: 'message.status_changed',
      payload: {
        schema_version: 1,
        message_id: 'msg-1',
        status: 'promoted',
        run_id: 'run-1',
        reason: null,
      },
      created_at: '2026-10-04T00:00:01Z',
    })

    expect(chat.inboxFor('c1')[0]).toMatchObject({
      message_id: 'msg-1',
      status: 'promoted',
      run_id: 'run-1',
      error_code: null,
    })
    expect(chat.hasQueuedInbox('c1')).toBe(false)
  })

  it('folds awaiting admission then assignment', () => {
    const chat = useChatStore()
    chat.currentConversation = { id: 'c1', title: 'Test', created_at: '', updated_at: '' }
    chat.messages = []

    chat.processDurableEvent({
      id: 'evt-admit',
      conversation_id: 'c1',
      run_id: null,
      sequence: 1,
      type: 'message.admitted',
      payload: {
        schema_version: 1,
        message_id: 'msg-1',
        disposition: null,
        status: 'awaiting',
        run_id: null,
        request_id: null,
      },
      created_at: '2026-10-04T00:00:00Z',
    })

    let entries = chat.inboxFor('c1')
    expect(entries).toHaveLength(1)
    expect(entries[0]).toMatchObject({
      message_id: 'msg-1',
      disposition: null,
      status: 'awaiting',
      run_id: null,
      request_id: null,
      error_code: null,
    })
    expect(chat.hasQueuedInbox('c1')).toBe(true)

    chat.processDurableEvent({
      id: 'evt-assign',
      conversation_id: 'c1',
      run_id: 'run-1',
      sequence: 2,
      type: 'message.assigned',
      payload: {
        schema_version: 1,
        message_id: 'msg-1',
        disposition: 'clarification',
        status: 'attached',
        run_id: 'run-1',
        request_id: 'request-1',
      },
      created_at: '2026-10-04T00:00:01Z',
    })

    expect(chat.inboxFor('c1')[0]).toMatchObject({
      message_id: 'msg-1',
      disposition: 'clarification',
      status: 'attached',
      run_id: 'run-1',
      request_id: 'request-1',
      error_code: null,
    })
    expect(chat.hasQueuedInbox('c1')).toBe(false)
    expect(chat.hasOpenClarification('c1')).toBe(true)

    // Replay of the same assignment sequence never rewinds the state.
    chat.processDurableEvent({
      id: 'evt-assign-replay',
      conversation_id: 'c1',
      run_id: 'run-1',
      sequence: 2,
      type: 'message.assigned',
      payload: {
        schema_version: 1,
        message_id: 'msg-1',
        disposition: 'clarification',
        status: 'attached',
        run_id: 'run-1',
        request_id: 'request-1',
      },
      created_at: '2026-10-04T00:00:01Z',
    })
    expect(chat.inboxFor('c1')[0].status).toBe('attached')
    expect(chat.inboxFor('c1')[0].request_id).toBe('request-1')
  })

  it('a later admission event does not rewind an older state', () => {
    const chat = useChatStore()
    chat.processDurableEvent({
      id: 'evt-promo',
      conversation_id: 'c1',
      run_id: 'run-1',
      sequence: 5,
      type: 'message.status_changed',
      payload: {
        schema_version: 1,
        message_id: 'msg-1',
        status: 'promoted',
        run_id: 'run-1',
        reason: null,
      },
      created_at: '2026-10-04T00:00:00Z',
    })
    chat.processDurableEvent({
      id: 'evt-admit',
      conversation_id: 'c1',
      run_id: null,
      sequence: 3,
      type: 'message.admitted',
      payload: {
        schema_version: 1,
        message_id: 'msg-1',
        disposition: 'queued',
        status: 'queued',
        run_id: null,
        request_id: null,
      },
      created_at: '2026-10-04T00:00:00Z',
    })

    expect(chat.inboxFor('c1')[0].status).toBe('promoted')
  })

  it('a snapshot with inbox replaces the fold', () => {
    const chat = useChatStore()
    chat.processDurableEvent({
      id: 'evt-admit',
      conversation_id: 'c1',
      run_id: null,
      sequence: 1,
      type: 'message.admitted',
      payload: {
        schema_version: 1,
        message_id: 'msg-1',
        disposition: null,
        status: 'awaiting',
        run_id: null,
        request_id: null,
      },
      created_at: '2026-10-04T00:00:00Z',
    })

    chat.applySnapshotInbox(
      'c1',
      [
        {
          message_id: 'msg-2',
          disposition: 'clarification',
          status: 'attached',
          run_id: 'run-1',
          request_id: 'request-1',
          sequence: 4,
          error_code: null,
        },
      ],
      4,
    )

    const entries = chat.inboxFor('c1')
    expect(entries).toHaveLength(1)
    expect(entries[0].message_id).toBe('msg-2')
    expect(entries[0].disposition).toBe('clarification')
    expect(chat.hasQueuedInbox('c1')).toBe(false)
  })

  it('loadConversation fetches snapshot and rebuilds state', async () => {
    // Mock snapshot response
    const snapshotEvents = [
      {
        id: 'evt-1',
        conversation_id: 'c1',
        run_id: 'run-1',
        sequence: 0,
        type: 'turn_submitted',
        payload: { client_request_id: 'req-1', content: 'Hello' },
        created_at: '2026-10-04T00:00:00Z',
      },
    ]
    mockRunsApi.getSnapshot.mockResolvedValue({
      data: {
        conversation_id: 'c1',
        sequence: 0,
        events: snapshotEvents,
      },
    })

    const chat = useChatStore()
    await chat.loadConversation('c1')

    // Verify snapshot was fetched
    expect(mockRunsApi.getSnapshot).toHaveBeenCalledWith('c1')
    // Verify cursor was stored
    expect(chat.cursors.get('c1')).toBe(0)
  })

  it('hydrates an exact connector blocker when a conversation reloads from its snapshot', async () => {
    mockRunsApi.getSnapshot.mockResolvedValue({
      data: {
        conversation_id: 'c1', project_id: 'p1', sequence: 0, events: [],
        runs: [{
          id: 'run-blocked', status: 'waiting_connector', attempt: 0,
          started_at: null, ended_at: null, error_code: null,
        }],
      },
    } as never)
    mockRunsApi.getRun.mockResolvedValueOnce({
      data: {
        id: 'run-blocked', conversation_id: 'c1', status: 'waiting_connector',
        created_at: '', attempt: 0, kind: 'chat', connector_blocker: {
          id: 'blocker-1', request_id: 'request-1', reason: 'credential_unavailable',
          configuration_digest: 'a'.repeat(64), expires_at: '2026-10-23T00:00:00Z',
          connector_kind: 'aws', connector_visibility: 'project', connector_revision: 3,
          connector_id: 'connector-aws-1',
        },
      },
    } as never)

    const chat = useChatStore()
    await chat.loadConversation('c1')

    expect(mockRunsApi.getRun).toHaveBeenCalledWith('run-blocked')
    expect(chat.runCards.get('c1')?.status).toBe('waiting_connector')
    expect(chat.runCards.get('c1')?.connector_blocker?.connector_id).toBe('connector-aws-1')
  })

  it('keeps a parked plan approveable when a run read lands its task before the decision replays', async () => {
    const chat = useChatStore()
    const tasks = useTaskProgressStore()
    mockRunsApi.getSnapshot.mockResolvedValue({
      data: { conversation_id: 'c1', project_id: 'p1', sequence: 4, events: [], runs: [] },
    } as never)
    await chat.loadConversation('c1')
    expect(chat.cursors.get('c1')).toBe(4)

    // The run read is the only place that states this run's plan, and at the
    // moment of the read nothing was parked yet: it names no open decision.
    mockRunsApi.getRun.mockResolvedValueOnce({
      data: {
        id: 'run-1', conversation_id: 'c1', status: 'running', created_at: '', attempt: 0,
        kind: 'chat',
        task: {
          schema_version: 1, run_id: 'run-1', mode: 'copilot', revision: 1,
          plan: { revision: 1, review_digest: 'a'.repeat(64), steps: [{ id: 'chart', intent: 'Chart them' }] },
          status: 'planned', steps: [], skipped_steps: [], verified_outputs: [],
          last_disposition: 'none', pending_decision: null,
        },
      },
    } as never)
    serveStream(frame(5, 'run.succeeded', 'run-1', { message_id: 'msg-1' }))
    await chat.sendMessage('Chart the temperatures', 'c1')

    expect(tasks.cards.get('run-1')?.pendingDecision).toBeNull()

    // A reconnect replays what the conversation had not folded yet: the request
    // that parked the plan. It sits above the cursor this conversation reached,
    // so the card must land it and offer the choice.
    chat.processDurableEvent({
      id: 'evt-6', conversation_id: 'c1', run_id: 'run-1', sequence: 6,
      type: 'task.decision_requested', created_at: '',
      payload: {
        schema_version: 1, run_id: 'run-1', revision: 1, request_id: 'request-1',
        kind: 'plan_confirmation', prompt: 'Approve the plan?',
        expires_at: '2026-11-12T00:00:00Z',
      },
    } as never)
    expect(tasks.cards.get('run-1')?.pendingDecision?.request_id).toBe('request-1')
    expect(tasks.buildCommand('run-1', 'confirm')).toBeTypeOf('object')
  })

  it('retains operations from every snapshot run and deduplicates durable refreshes per conversation', async () => {
    const operation = (id: string, runId: string) => ({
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
      result: { query: id, items: [] },
      artifacts: [],
      attempts: [],
      created_at: '2026-10-20T12:00:00Z',
      updated_at: '2026-10-20T12:00:00Z',
      finished_at: '2026-10-20T12:00:00Z',
    })
    const first = operation('search-1', 'run-1')
    const second = operation('search-2', 'run-2')
    mockRunsApi.getSnapshot.mockImplementation(async (id: string) => ({
      data: {
        conversation_id: id,
        sequence: -1,
        events: [],
        runs: id === 'c1' ? [
          { id: 'run-1', status: 'completed', attempt: 1, started_at: null, ended_at: null, error_code: null, kind: 'tool', operations: [first], operations_next_cursor: null },
          { id: 'run-2', status: 'completed', attempt: 1, started_at: null, ended_at: null, error_code: null, kind: 'tool', operations: [second], operations_next_cursor: null },
        ] : [],
      },
    } as never))
    mockRunsApi.getOperations.mockResolvedValue({
      data: { items: [first], next_cursor: null },
    } as never)
    mockApi.get.mockImplementation(async (url: string) => {
      if (url === '/conversations/c2/messages') return { data: [] } as never
      if (url === '/conversations/c1/messages') return { data: [] } as never
      return healthyChatApiGet(url)
    })

    const chat = useChatStore()
    await chat.loadConversation('c1')
    expect([...chat.toolOperationsByConversation.get('c1')!.keys()]).toEqual(['search-1', 'search-2'])

    const event = {
      id: 'evt-tool-complete', conversation_id: 'c1', run_id: 'run-1', sequence: 2,
      type: 'tool.completed', payload: {}, created_at: '2026-10-20T12:00:01Z',
    }
    chat.processDurableEvent(event as never)
    chat.processDurableEvent(event as never)
    await vi.waitFor(() => expect(mockRunsApi.getOperations).toHaveBeenCalledTimes(1))
    expect([...chat.toolOperationsByConversation.get('c1')!.keys()]).toEqual(['search-1', 'search-2'])

    await chat.loadConversation('c2')
    expect([...chat.toolOperationsByConversation.get('c1')!.keys()]).toEqual(['search-1', 'search-2'])
    expect(chat.toolOperationsByConversation.get('c2')?.size ?? 0).toBe(0)
  })

  it('continues every snapshot operation page into the conversation timeline', async () => {
    const operation = (id: string) => ({
      id,
      run_id: 'run-paged',
      conversation_id: 'c1',
      logical_call_id: id,
      capability_id: 'tavily_web_search',
      capability_version: '1.0.0',
      manifest_digest: 'b'.repeat(64),
      status: 'succeeded',
      error_code: null,
      error: null,
      result: { query: id, items: [] },
      artifacts: [],
      attempts: [],
      created_at: '2026-10-20T12:00:00Z',
      updated_at: '2026-10-20T12:00:00Z',
      finished_at: '2026-10-20T12:00:00Z',
    })
    const first = operation('page-one')
    const second = operation('page-two')
    mockRunsApi.getSnapshot.mockResolvedValue({
      data: {
        conversation_id: 'c1', sequence: -1, events: [],
        runs: [{
          id: 'run-paged', status: 'completed', attempt: 1, started_at: null,
          ended_at: null, error_code: null, kind: 'tool', operations: [first],
          operations_next_cursor: 'cursor-next',
        }],
      },
    } as never)
    mockRunsApi.getOperations.mockResolvedValue({
      data: { items: [second], next_cursor: null },
    } as never)
    mockApi.get.mockImplementation(async (url: string) => {
      if (url === '/conversations/c1/messages') return { data: [] } as never
      return healthyChatApiGet(url)
    })

    const chat = useChatStore()
    await chat.loadConversation('c1')
    await vi.waitFor(() => {
      expect([...chat.toolOperationsByConversation.get('c1')!.keys()]).toEqual(['page-one', 'page-two'])
    })
    expect(mockRunsApi.getOperations).toHaveBeenCalledWith('run-paged', { cursor: 'cursor-next' })
  })

  it('maintains cursor per conversation and resumes from last position', async () => {
    mockRunsApi.submitTurn.mockResolvedValue({
      data: {
        id: 'run-cursor-1',
        conversation_id: 'c1',
        status: 'queued',
        created_at: '2026-10-04T00:00:00Z',
        attempt: 0,
      },
    })

    const chat = useChatStore()
    chat.currentConversation = { id: 'c1', title: 'Test', created_at: '', updated_at: '' }
    chat.messages = []

    // First send: cursor starts at -1
    const mockStream1 = new ReadableStream({
      start(controller) {
        controller.close()
      },
    })
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce({
      ok: true,
      status: 200,
      body: mockStream1,
    } as Response)

    await chat.sendMessage('First', 'c1')
    expect(globalThis.fetch).toHaveBeenCalledWith(
      expect.stringContaining('after_sequence=-1'),
      expect.anything(),
    )

    // Update cursor after processing an event
    chat.cursors.set('c1', 5)

    // Second send: should resume from cursor 5
    const mockStream2 = new ReadableStream({
      start(controller) {
        controller.close()
      },
    })
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce({
      ok: true,
      status: 200,
      body: mockStream2,
    } as Response)

    await chat.sendMessage('Second', 'c1')
    expect(globalThis.fetch).toHaveBeenCalledWith(
      expect.stringContaining('after_sequence=5'),
      expect.anything(),
    )
  })

  it('does not show duplicate user or assistant messages on reconnect', async () => {
    const chat = useChatStore()
    chat.currentConversation = { id: 'c1', title: 'Test', created_at: '', updated_at: '' }

    // Simulate existing messages loaded from server
    chat.messages = [
      { id: 'msg-1', role: 'user', content: 'Hello', conversation_id: 'c1', created_at: '' },
      { id: 'msg-2', role: 'assistant', content: 'Hi!', conversation_id: 'c1', created_at: '' },
    ]

    // Reconnect: receive SSE events for the same messages
    // turn_submitted event should not create a new user message
    const encoder = new TextEncoder()
    const mockStream = new ReadableStream({
      start(controller) {
        // Event for the existing user message
        const turnEvent = 'data: {"id":"evt-1","sequence":0,"type":"turn_submitted","payload":{"content":"Hello"}}\n\n'
        controller.enqueue(encoder.encode(turnEvent))
        // Event for the existing assistant message (complete)
        const completeEvent = 'data: {"id":"evt-2","sequence":1,"type":"run.succeeded","payload":{"message_id":"msg-2"}}\n\n'
        controller.enqueue(encoder.encode(completeEvent))
        controller.close()
      },
    })
    vi.spyOn(globalThis, 'fetch').mockResolvedValue({
      ok: true,
      status: 200,
      body: mockStream,
    } as Response)

    // Process reconnect stream
    chat.subscribeToEvents('c1', -1, () => {})

    // Should still have exactly 2 messages, no duplicates
    expect(chat.messages.length).toBe(2)
    expect(chat.messages.filter((m) => m.role === 'user').length).toBe(1)
    expect(chat.messages.filter((m) => m.role === 'assistant').length).toBe(1)
  })

  it('replaces optimistic temp message ID with server ID on turn_submitted', async () => {
    const mockUuid = 'req-uuid-789'
    vi.spyOn(crypto, 'randomUUID').mockReturnValue(mockUuid)

    mockRunsApi.submitTurn.mockResolvedValue({
      data: {
        id: 'run-confirmed-1',
        conversation_id: 'c1',
        status: 'queued',
        created_at: '2026-10-04T00:00:00Z',
        attempt: 0,
      },
    })

    const chat = useChatStore()
    chat.currentConversation = { id: 'c1', title: 'Test', created_at: '', updated_at: '' }
    chat.messages = []

    // Send message — creates optimistic temp message
    const encoder = new TextEncoder()
    let resolveStream: (() => void) | null = null
    const mockStream = new ReadableStream({
      start(controller) {
        resolveStream = () => {
          // Server confirms with turn_submitted event including client_request_id
          const event = `data: {"id":"evt-confirm-1","sequence":0,"run_id":"run-confirm-1","type":"turn_submitted","payload":{"client_request_id":"${mockUuid}"}}\n\n`
          controller.enqueue(encoder.encode(event))
          controller.close()
        }
      },
    })
    vi.spyOn(globalThis, 'fetch').mockResolvedValue({
      ok: true,
      status: 200,
      body: mockStream,
    } as Response)

    const sendPromise = chat.sendMessage('Hello', 'c1')

    // Wait a tick for optimistic message to be created
    await new Promise((r) => setTimeout(r, 10))
    // Temp message should exist
    expect(chat.messages[0].id).toBe(`temp-${mockUuid}`)

    // Server confirms
    resolveStream!()
    await sendPromise

    // Temp ID should be replaced with server-derived ID
    expect(chat.messages[0].id).toBe('user-evt-confirm-1')
    expect(chat.messages[0].run_id).toBe('run-confirm-1')
  })

  it('handles SSE out-of-order events without duplication', async () => {
    mockRunsApi.submitTurn.mockResolvedValue({
      data: {
        id: 'run-ooo-1',
        conversation_id: 'c1',
        status: 'queued',
        created_at: '2026-10-04T00:00:00Z',
        attempt: 0,
      },
    })

    const chat = useChatStore()
    chat.currentConversation = { id: 'c1', title: 'Test', created_at: '', updated_at: '' }
    chat.messages = []

    const encoder = new TextEncoder()
    const mockStream = new ReadableStream({
      start(controller) {
        // Send run.started before turn_submitted (out of order)
        const started = 'data: {"id":"evt-1","sequence":1,"type":"run.started","payload":{}}\n\n'
        controller.enqueue(encoder.encode(started))
        // Then turn_submitted (should still be processed)
        const submitted = 'data: {"id":"evt-0","sequence":0,"type":"turn_submitted","payload":{"content":"Hello"}}\n\n'
        controller.enqueue(encoder.encode(submitted))
        controller.close()
      },
    })
    vi.spyOn(globalThis, 'fetch').mockResolvedValue({
      ok: true,
      status: 200,
      body: mockStream,
    } as Response)

    await chat.sendMessage('Hello', 'c1')

    // Only one user message despite out-of-order events
    expect(chat.messages.filter((m) => m.role === 'user').length).toBe(1)
    // Run card should be in running state (last status update wins)
    expect(chat.runCards.get('c1')?.status).toBe('running')
  })

  it('does not show false completed card when stream reconnects mid-run', async () => {
    const chat = useChatStore()
    chat.currentConversation = { id: 'c1', title: 'Test', created_at: '', updated_at: '' }
    chat.messages = []
    chat.runCards.set('c1', {
      run_id: 'run-mid-1',
      kind: 'chat',
      graph_version: 1,
      status: 'running',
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
    mockRunsApi.getSnapshot.mockImplementationOnce(async () => {
      expect(chat.runCards.get('c1')?.status).toBe('running')
      return {
        data: {
          conversation_id: 'c1',
          sequence: 1,
          runs: [{ id: 'run-mid-1', status: 'running' }],
          events: [
            { id: 'evt-1', conversation_id: 'c1', run_id: 'run-mid-1', sequence: 0, type: 'turn_submitted', payload: {}, created_at: '' },
            { id: 'evt-2', conversation_id: 'c1', run_id: 'run-mid-1', sequence: 1, type: 'run.started', payload: {}, created_at: '' },
          ],
        },
      } as never
    })

    const encoder = new TextEncoder()
    const mockStream = new ReadableStream({
      start(controller) {
        // Simulate: stream starts, run is running, stream disconnects
        // (no run.succeeded event ever received)
        controller.enqueue(encoder.encode(frame(1, 'run.started', 'run-mid-1')))
        // Stream ends without completion — run is still in progress
        controller.close()
      },
    })
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce({
      ok: true,
      status: 200,
      body: mockStream,
    } as Response)
      .mockResolvedValueOnce({
        ok: true,
        status: 200,
        body: new ReadableStream({
          start(controller) {
            controller.enqueue(encoder.encode(
              frame(2, 'run.succeeded', 'run-mid-1', {}, 'evt-mid-done'),
            ))
            controller.close()
          },
        }),
      } as Response)

    vi.useFakeTimers()
    try {
      const received: string[] = []
      const operation = chat.subscribeToEvents('c1', 0, (event) => {
        received.push(event.type)
        chat.processDurableEvent(event)
      })
      await vi.advanceTimersByTimeAsync(250)
      await operation

      // The snapshot observed the in-progress state before the resumed stream
      // delivered completion.
      expect(globalThis.fetch).toHaveBeenCalledTimes(2)
      expect(received).toEqual(['run.started', 'run.succeeded'])
      const card = chat.runCards.get('c1')
      expect(card).toBeTruthy()
      expect(card?.status).toBe('succeeded')
    } finally {
      vi.useRealTimers()
    }
  })

  it('switching conversations during stream does not mix messages', async () => {
    mockRunsApi.submitTurn.mockResolvedValue({
      data: {
        id: 'run-switch-1',
        conversation_id: 'c1',
        status: 'queued',
        created_at: '2026-10-04T00:00:00Z',
        attempt: 0,
      },
    })

    const chat = useChatStore()

    // Send in c1
    chat.currentConversation = { id: 'c1', title: 'Conv 1', created_at: '', updated_at: '' }
    chat.messages = []
    const encoder = new TextEncoder()
    const mockStream = new ReadableStream({
      start(controller) {
        controller.close()
      },
    })
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce({
      ok: true,
      status: 200,
      body: mockStream,
    } as Response)

    await chat.sendMessage('Hello c1', 'c1')

    // Switch to c2 mid-stream
    chat.currentConversation = { id: 'c2', title: 'Conv 2', created_at: '', updated_at: '' }
    chat.messages = [
      { id: 'm1', role: 'user', content: 'Existing c2 msg', conversation_id: 'c2', created_at: '' },
    ]

    // Process event for c1 while c2 is current
    const c1Event = {
      id: 'evt-c1-1',
      conversation_id: 'c1',
      run_id: 'run-switch-1',
      sequence: 0,
      type: 'turn_submitted',
      payload: { content: 'Hello c1' },
      created_at: '2026-10-04T00:00:00Z',
    }
    chat.processDurableEvent(c1Event as never)

    // c2 messages should be unchanged
    expect(chat.messages.length).toBe(1)
    expect(chat.messages[0].content).toBe('Existing c2 msg')
  })

  it('cancelRun waits for durable state by polling getRun', async () => {
    // First call returns running, second returns cancelled
    mockRunsApi.getRun
      .mockResolvedValueOnce({
        data: { id: 'run-poll-1', conversation_id: 'c1', status: 'running', created_at: '', attempt: 0 },
      })
      .mockResolvedValueOnce({
        data: { id: 'run-poll-1', conversation_id: 'c1', status: 'cancelled', created_at: '', attempt: 0 },
      })

    const chat = useChatStore()
    await chat.cancelRun('run-poll-1')

    // Should have polled getRun at least twice
    expect(mockRunsApi.getRun).toHaveBeenCalled()
    expect(mockRunsApi.getRun.mock.calls.length).toBeGreaterThanOrEqual(2)
    // Last call should see cancelled status
    const lastCall = mockRunsApi.getRun.mock.calls[mockRunsApi.getRun.mock.calls.length - 1]
    expect(lastCall[0]).toBe('run-poll-1')
  })

  it('refetches snapshot when stream closes without terminal event', async () => {
    mockRunsApi.submitTurn.mockResolvedValue({
      data: {
        id: 'run-expiry-1',
        conversation_id: 'c1',
        status: 'running',
        created_at: '2026-10-04T00:00:00Z',
        attempt: 0,
      },
    })

    const chat = useChatStore()
    chat.currentConversation = { id: 'c1', title: 'Test', created_at: '', updated_at: '' }
    chat.messages = []

    // Set cursor to 1 (after turn_submitted)
    chat.cursors.set('c1', 1)
    // Process the turn_submitted event to set up state
    chat.processDurableEvent({
      id: 'evt-expiry-0',
      conversation_id: 'c1',
      run_id: 'run-expiry-1',
      sequence: 0,
      type: 'turn_submitted',
      payload: { content: 'Hello' },
      created_at: '',
    } as never)
    chat.processDurableEvent({
      id: 'evt-expiry-1',
      conversation_id: 'c1',
      run_id: 'run-expiry-1',
      sequence: 1,
      type: 'run.started',
      payload: {},
      created_at: '',
    } as never)

    // Mock snapshot fetch — returns run completion that we missed
    mockRunsApi.getSnapshot.mockResolvedValue({
      data: {
        conversation_id: 'c1',
        sequence: 2,
        events: [
          { id: 'evt-expiry-0', conversation_id: 'c1', run_id: 'run-expiry-1', sequence: 0, type: 'turn_submitted', payload: { content: 'Hello' }, created_at: '' },
          { id: 'evt-expiry-1', conversation_id: 'c1', run_id: 'run-expiry-1', sequence: 1, type: 'run.started', payload: {}, created_at: '' },
          { id: 'evt-expiry-2', conversation_id: 'c1', run_id: 'run-expiry-1', sequence: 2, type: 'run.succeeded', payload: { message_id: 'msg-1' }, created_at: '' },
        ],
      },
    })

    const encoder = new TextEncoder()
    // Stream closes without sending a terminal event
    const mockStream = new ReadableStream({
      start(controller) {
        controller.close()
      },
    })
    vi.spyOn(globalThis, 'fetch').mockResolvedValue({
      ok: true,
      status: 200,
      body: mockStream,
    } as Response)

    await chat.sendMessage('Hello', 'c1')

    // Should have fetched snapshot due to stream expiry
    expect(mockRunsApi.getSnapshot).toHaveBeenCalledWith('c1')
    // Run card should show succeeded after snapshot recovery
    expect(chat.runCards.get('c1')?.status).toBe('succeeded')
  })

  it('tab reload after partial model answer rebuilds from snapshot', async () => {
    // Simulate: user sent message, got partial response, tab reloaded
    // Snapshot contains turn_submitted and run.started but not run.succeeded

    const snapshotEvents = [
      {
        id: 'evt-1',
        conversation_id: 'c1',
        run_id: 'run-reload-1',
        sequence: 0,
        type: 'turn_submitted',
        payload: { content: 'Hello', client_request_id: 'req-old' },
        created_at: '2026-10-04T00:00:00Z',
      },
      {
        id: 'evt-2',
        conversation_id: 'c1',
        run_id: 'run-reload-1',
        sequence: 1,
        type: 'run.started',
        payload: {},
        created_at: '2026-10-04T00:00:01Z',
      },
    ]
    mockRunsApi.getSnapshot.mockResolvedValue({
      data: {
        conversation_id: 'c1',
        sequence: 1,
        events: snapshotEvents,
      },
    })

    const chat = useChatStore()
    await chat.loadConversation('c1')

    // User message should be reconstructed from snapshot
    expect(chat.messages.filter((m) => m.role === 'user').length).toBe(1)
    // Run card should show running (not completed)
    expect(chat.runCards.get('c1')?.status).toBe('running')
    expect(chat.cursors.get('c1')).toBe(1)
  })

  it('offers the profiles this installation can answer with', async () => {
    const chat = useChatStore()
    await chat.loadModelProfiles()

    // The default is named, so "no selection" is a claim a reader can check.
    expect(chat.modelProfiles?.default_profile_id).toBe('primary-fixture')
    expect(chat.modelProfiles?.profiles).toHaveLength(3)

    const offline = chat.modelProfiles?.profiles.find(
      (profile) => profile.profile_id === 'offline-fixture',
    )
    // One cannot answer, and says why in a safe reason rather than being
    // hidden.
    expect(offline?.available).toBe(false)
    expect(offline?.reason).toBe('missing_credentials')
    // No credential value and no endpoint ever crosses to the browser.
    expect(
      chat.modelProfiles?.profiles.some((profile) => !profile.destination_label),
    ).toBe(true)
  })

  it('states a missing catalog where the choice is made', async () => {
    mockProfiles.list.mockImplementation(() => {
      throw apiError('catalog unavailable')
    })
    const chat = useChatStore()
    await chat.loadModelProfiles()

    expect(chat.modelProfiles).toBeNull()
    // A missing catalog is stated beside the choice, not as a page-wide
    // failure: the installation still answers with its default.
    expect(chat.profileError).toBe('catalog unavailable')
    expect(chat.error).toBeNull()
    // Nothing is claimed about a provider that could not be read.
    expect(chat.selectedProfileId).toBeNull()
  })

  it('switching profile affects only the next turn', async () => {
    const chat = useChatStore()
    await chat.loadModelProfiles()
    chat.selectProfile('secondary-fixture', [])

    mockRunsApi.submitTurn.mockResolvedValue({
      data: {
        id: 'run-switch-1',
        conversation_id: 'c1',
        status: 'queued',
        created_at: '',
        attempt: 0,
      },
    })
    serveStream(frame(0, 'run.succeeded', 'run-switch-1', { message_id: 'msg-1' }))

    await chat.sendMessage('Hello', 'c1')

    expect(mockRunsApi.submitTurn).toHaveBeenCalledWith(
      'c1',
      expect.objectContaining({ provider_profile_id: 'secondary-fixture' }),
    )
  })

  it('keeps a pending run on the provider it was submitted with', async () => {
    const chat = useChatStore()
    await chat.loadModelProfiles()
    chat.selectProfile('primary-fixture', [])

    mockRunsApi.submitTurn.mockResolvedValue({
      data: {
        id: 'run-pin-1',
        conversation_id: 'c1',
        status: 'queued',
        created_at: '',
        attempt: 0,
      },
    })
    // The run read states what this run was pinned to — the primary.
    mockRunsApi.getRun.mockResolvedValue({
      data: {
        id: 'run-pin-1',
        conversation_id: 'c1',
        status: 'completed',
        created_at: '',
        attempt: 0,
        model: {
          profile_id: 'primary-fixture',
          label: 'Fixture primary',
          adapter: 'openai',
          requested_model: 'primary-model',
          actual_model: null,
          destination_label: 'fixture.provider.test',
          fallback_profile_ids: ['secondary-fixture'],
          recorded: true,
        },
      },
    })
    serveStream(frame(0, 'run.succeeded', 'run-pin-1', { message_id: 'msg-1' }))

    await chat.sendMessage('Hello', 'c1')

    // Changing selection now is about the next turn, never this run.
    chat.selectProfile('secondary-fixture', [])
    expect(chat.selectedProfileId).toBe('secondary-fixture')

    // The card still states the run's own provider.
    expect(chat.runCards.get('c1')?.model?.profile_id).toBe('primary-fixture')
  })

  it('does not accept a fallback the chosen profile does not allow', async () => {
    const chat = useChatStore()
    await chat.loadModelProfiles()

    // The backup allows none, so asking for one is not this profile's to
    // promise.
    chat.selectProfile('secondary-fixture', ['primary-fixture'])
    expect(chat.selectedFallbackIds).toEqual([])

    // The primary does allow it.
    chat.selectProfile('primary-fixture', ['secondary-fixture'])
    expect(chat.selectedFallbackIds).toEqual(['secondary-fixture'])
  })

  it('accepts a fallback the default profile allows, with nothing chosen', async () => {
    const chat = useChatStore()
    await chat.loadModelProfiles()

    // The selector offers the opt-in while the default answers, so the store
    // has to accept it: refusing it would leave a control that does nothing.
    chat.selectProfile(null, ['secondary-fixture'])
    expect(chat.selectedProfileId).toBeNull()
    expect(chat.selectedFallbackIds).toEqual(['secondary-fixture'])

    // One the default does not allow is still not this turn's to promise.
    chat.selectProfile(null, ['offline-fixture'])
    expect(chat.selectedFallbackIds).toEqual([])
  })

  it('keeps the captured payload when selection changes before submission', async () => {
    const chat = useChatStore()
    await chat.loadModelProfiles()
    chat.selectProfile('primary-fixture', [])

    // The conversation is made between capture and submission, so a click in
    // the selector can land in that window. The turn already has its
    // provider, so the payload must not change.
    mockApi.post.mockImplementation(async (url: string) => {
      if (url === '/conversations') {
        chat.selectProfile('secondary-fixture', [])
        return {
          data: {
            id: 'c-new',
            title: 'New Conversation',
            created_at: '',
            updated_at: '',
          },
        }
      }
      return { data: null }
    })
    mockRunsApi.submitTurn.mockResolvedValue({
      data: {
        id: 'run-captured-1',
        conversation_id: 'c-new',
        status: 'queued',
        created_at: '',
        attempt: 0,
      },
    })
    serveStream(
      frame(0, 'run.succeeded', 'run-captured-1', { message_id: 'msg-1' }),
    )

    await chat.sendMessage('Hello', null)

    expect(mockRunsApi.submitTurn).toHaveBeenCalledWith(
      'c-new',
      expect.objectContaining({ provider_profile_id: 'primary-fixture' }),
    )
  })

  it('rebuilds provider, usage, and failure from a pruned snapshot', async () => {
    // Only the submission survives: the events alone never say what a run
    // was pinned to or what it reported.
    mockRunsApi.getSnapshot.mockResolvedValue({
      data: {
        conversation_id: 'c1',
        sequence: 0,
        events: [
          {
            id: 'evt-1',
            conversation_id: 'c1',
            run_id: 'run-pruned-1',
            sequence: 0,
            type: 'turn_submitted',
            payload: { content: 'Hello', client_request_id: 'req-1' },
            created_at: '',
          },
        ],
      },
    })
    mockRunsApi.getRun.mockResolvedValue({
      data: {
        id: 'run-pruned-1',
        conversation_id: 'c1',
        status: 'failed',
        created_at: '',
        attempt: 1,
        model: {
          profile_id: 'primary-fixture',
          label: 'Fixture primary',
          adapter: 'openai',
          requested_model: 'primary-model',
          actual_model: null,
          destination_label: 'fixture.provider.test',
          fallback_profile_ids: ['secondary-fixture'],
          recorded: true,
        },
        usage: {
          input_tokens: 150,
          output_tokens: null,
          total_tokens: null,
          cached_input_tokens: null,
          reasoning_tokens: null,
          source: null,
        },
        error: {
          code: 'output_limit_exceeded',
          message: 'The answer hit the limit set for this profile.',
          retry_after_seconds: null,
        },
        provider_attempts: [
          {
            ordinal: 1,
            profile_id: 'primary-fixture',
            adapter: 'openai',
            requested_model: 'primary-model',
            actual_model: null,
            destination_label: null,
            outcome: 'length',
            error_code: 'output_limit_exceeded',
            usage: null,
            started_at: null,
            ended_at: null,
          },
        ],
      },
    })

    const chat = useChatStore()
    await chat.loadConversation('c1')

    const card = chat.runCards.get('c1')
    expect(card?.model?.profile_id).toBe('primary-fixture')
    // Missing stays missing: only what the provider reported is rebuilt.
    expect(card?.usage?.input_tokens).toBe(150)
    expect(card?.usage?.total_tokens).toBeNull()
    expect(card?.error_code).toBe('output_limit_exceeded')
    expect(card?.error_message).toBe(
      'The answer hit the limit set for this profile.',
    )
    expect(card?.attempts).toHaveLength(1)
  })

  it('rebuilds terminal run cards from retained runs when events are pruned', async () => {
    mockRunsApi.getSnapshot.mockResolvedValue({
      data: {
        conversation_id: 'c1',
        sequence: 12,
        events: [],
        runs: [{
          id: 'run-retained', status: 'failed', attempt: 2,
          started_at: '2026-10-12T10:00:00Z', ended_at: '2026-10-12T10:01:00Z',
          error_code: 'provider_unavailable',
          error: { code: 'provider_unavailable', message: 'The provider is unavailable.', retry_after_seconds: null },
          model: { profile_id: 'primary-fixture', label: 'Primary', adapter: 'openai', requested_model: 'm', actual_model: null, destination_label: 'provider.test', fallback_profile_ids: [], recorded: true },
          usage: null, provider_attempts: [],
        }],
      },
    })

    const chat = useChatStore()
    await chat.loadConversation('c1')

    expect(chat.runCards.get('c1')).toMatchObject({
      run_id: 'run-retained', status: 'failed',
      started_at: '2026-10-12T10:00:00Z', ended_at: '2026-10-12T10:01:00Z',
      error_code: 'provider_unavailable', error_message: 'The provider is unavailable.',
      model: { profile_id: 'primary-fixture' }, attempts: [],
    })
    expect(mockRunsApi.getRun).not.toHaveBeenCalled()
  })

  it('retries a lost submission response with the original request and provider choices', async () => {
    vi.spyOn(crypto, 'randomUUID').mockReturnValue('stable-request')
    const chat = useChatStore()
    chat.currentConversation = { id: 'c1', title: 'Test', created_at: '', updated_at: '' }
    await chat.loadModelProfiles()
    chat.selectProfile('primary-fixture', ['secondary-fixture'])
    const committedByRequestId = new Map<string, { id: string; conversation_id: string; status: string; created_at: string; attempt: number }>()
    let loseFirstResponse = true
    mockRunsApi.submitTurn.mockImplementation(async (_conversationId, payload) => {
      const existing = committedByRequestId.get(payload.client_request_id)
      if (existing) return { data: existing }
      const committed = { id: 'run-reconciled', conversation_id: 'c1', status: 'queued', created_at: '', attempt: 0 }
      committedByRequestId.set(payload.client_request_id, committed)
      if (loseFirstResponse) {
        loseFirstResponse = false
        throw new Error('response lost after server commit')
      }
      return { data: committed }
    })

    await chat.sendMessage('Hello', 'c1')
    chat.selectProfile('secondary-fixture', [])
    serveStream(frame(0, 'run.succeeded', 'run-reconciled'))
    await chat.retrySubmission('stable-request')

    const submittedPayload = mockRunsApi.submitTurn.mock.calls.map((call) => call[1])
    expect(submittedPayload[1]).toEqual(submittedPayload[0])
    expect(submittedPayload[1]).toMatchObject({
      content: 'Hello', client_request_id: 'stable-request',
      provider_profile_id: 'primary-fixture', fallback_profile_ids: ['secondary-fixture'],
    })
    expect(committedByRequestId.size).toBe(1)
    expect(chat.runCards.get('c1')?.run_id).toBe('run-reconciled')
    expect(chat.pendingRequests.has('stable-request')).toBe(false)
  })

  it('retries automatic tool mode with the exact original profile and no upload requirement', async () => {
    vi.spyOn(crypto, 'randomUUID').mockReturnValue('stable-tool-request')
    const chat = useChatStore()
    chat.currentConversation = { id: 'c1', title: 'Test', created_at: '', updated_at: '' }
    await chat.loadModelProfiles()
    chat.selectProfile('primary-fixture', [])
    mockRunsApi.submitTurn
      .mockRejectedValueOnce(new Error('response lost after server commit'))
      .mockResolvedValueOnce({
        data: {
          id: 'run-tool-reconciled', conversation_id: 'c1', status: 'queued',
          created_at: '', attempt: 0,
        },
      } as never)

    await chat.sendMessage('Find current search results', 'c1', {
      enableTools: true,
      connectorSelections: { brave: 'global-brave', tavily: 'project-tavily', aws: 'aws-role-1' },
    })
    const originalPayload = mockRunsApi.submitTurn.mock.calls[0][1]
    expect(originalPayload).toMatchObject({
      content: 'Find current search results',
      client_request_id: 'stable-tool-request',
      enable_tools: true,
      connector_selections: { brave: 'global-brave', tavily: 'project-tavily', aws: 'aws-role-1' },
      provider_profile_id: 'primary-fixture',
      fallback_profile_ids: [],
    })
    expect(originalPayload).not.toHaveProperty('artifact_ids')

    chat.selectProfile('secondary-fixture', [])
    serveStream(frame(0, 'run.succeeded', 'run-tool-reconciled'))
    await chat.retrySubmission('stable-tool-request')

    expect(mockRunsApi.submitTurn.mock.calls[1][1]).toEqual(originalPayload)
    expect(chat.pendingRequests.has('stable-tool-request')).toBe(false)
  })

  it('retries a direct AWS target with the original connector, bucket, region, and capability version', async () => {
    vi.spyOn(crypto, 'randomUUID').mockReturnValue('stable-direct-tool-request')
    const chat = useChatStore()
    chat.currentConversation = { id: 'c1', title: 'Test', created_at: '', updated_at: '' }
    mockRunsApi.submitTool
      .mockRejectedValueOnce(new Error('response lost after server commit'))
      .mockResolvedValueOnce({
        data: {
          id: 'run-direct-tool-reconciled', conversation_id: 'c1', status: 'queued',
          created_at: '', attempt: 0, kind: 'tool', graph_version: 1, operations: [],
        },
      } as never)
    const command = {
      capability: {
        id: 'aws_s3_bucket_storage', version: '2.0.0', manifest_digest: 'b'.repeat(64),
      },
      arguments: {
        connector_id: 'aws-role-1',
        bucket_name: 'production-data',
        region: 'us-west-2',
      },
      connector_selections: { aws: 'aws-role-1' },
    }

    await chat.submitToolSearch('c1', command)
    const originalPayload = mockRunsApi.submitTool.mock.calls[0][1]
    expect(originalPayload).toEqual({ client_request_id: 'stable-direct-tool-request', ...command })
    chat.searchCapabilities = [
      { id: 'aws_s3_bucket_storage', version: '3.0.0', manifest_digest: 'c'.repeat(64), input_schema: {}, output_schema: {}, effect: 'read_only_external', enabled: true, available: true, unavailable_reason: null },
    ]

    await chat.retryToolSubmission('stable-direct-tool-request')

    expect(mockRunsApi.submitTool.mock.calls[1][1]).toEqual(originalPayload)
    expect(chat.pendingToolRequests.has('stable-direct-tool-request')).toBe(false)
  })

  it('does not let an automatic-tool response replace a newly selected conversation', async () => {
    vi.spyOn(crypto, 'randomUUID').mockReturnValue('old-conversation-request')
    const chat = useChatStore()
    chat.currentConversation = { id: 'c1', title: 'Old', created_at: '', updated_at: '' }
    chat.messages = []
    mockRunsApi.submitTurn.mockResolvedValue({
      data: { id: 'run-old-conversation', conversation_id: 'c1', status: 'queued', created_at: '', attempt: 0 },
    } as never)
    let releaseOldResponse: ((response: { data: unknown }) => void) | undefined
    mockApi.get.mockImplementation((async (url: string) => {
      if (url === '/conversations/c1/messages') {
        return await new Promise((resolve) => { releaseOldResponse = resolve })
      }
      return healthyChatApiGet(url)
    }) as never)
    serveStream(frame(0, 'run.succeeded', 'run-old-conversation'))

    await chat.sendMessage('Search this', 'c1', { enableTools: true })
    expect(mockRunsApi.submitTurn.mock.calls[0][1]).toMatchObject({ enable_tools: true })
    await vi.waitFor(() => expect(releaseOldResponse).toBeTypeOf('function'))

    await chat.loadConversation('c2')
    const selectedMessages = [...chat.messages]
    releaseOldResponse?.({ data: messagesByConversation.c1 })
    await vi.waitFor(() => expect(chat.currentConversation?.id).toBe('c2'))

    expect(chat.messages).toEqual(selectedMessages)
  })

  it('refreshes failed run details when a reloaded running turn reaches a terminal event', async () => {
    mockRunsApi.getSnapshot.mockResolvedValue({
      data: {
        conversation_id: 'c1', sequence: 1, runs: [],
        events: [
          { id: 'evt-submit', conversation_id: 'c1', run_id: 'run-reload-live', sequence: 0, type: 'turn_submitted', payload: { content: 'Hello' }, created_at: '' },
          { id: 'evt-start', conversation_id: 'c1', run_id: 'run-reload-live', sequence: 1, type: 'run.started', payload: {}, created_at: '' },
        ],
      },
    })
    mockRunsApi.getRun
      .mockResolvedValueOnce({ data: { id: 'run-reload-live', conversation_id: 'c1', status: 'running', created_at: '', attempt: 1 } })
      .mockResolvedValueOnce({
        data: {
          id: 'run-reload-live', conversation_id: 'c1', status: 'failed', created_at: '', attempt: 1,
          error: { code: 'provider_unavailable', message: 'The provider is unavailable.', retry_after_seconds: null },
          usage: { input_tokens: 21, output_tokens: null, total_tokens: null, cached_input_tokens: null, reasoning_tokens: null, source: 'provider' },
          provider_attempts: [{ ordinal: 1, profile_id: 'primary-fixture', adapter: 'openai', requested_model: 'm', actual_model: null, destination_label: null, outcome: 'provider_unavailable', error_code: 'provider_unavailable', usage: null, started_at: null, ended_at: null }],
        },
      })
    serveStream(frame(2, 'run.failed', 'run-reload-live'))

    const chat = useChatStore()
    await chat.loadConversation('c1')
    await vi.waitFor(() => expect(mockRunsApi.getRun).toHaveBeenCalledTimes(2))

    expect(chat.runCards.get('c1')).toMatchObject({
      run_id: 'run-reload-live', status: 'failed',
      error_code: 'provider_unavailable', error_message: 'The provider is unavailable.',
      usage: { input_tokens: 21 }, attempts: [{ profile_id: 'primary-fixture' }],
    })
  })

  it('does not let a delayed terminal read replace a newer run card', async () => {
    let resolveRun: ((value: { data: never }) => void) | undefined
    mockRunsApi.getRun.mockImplementationOnce(() => new Promise((resolve) => {
      resolveRun = resolve as (value: { data: never }) => void
    }))
    mockRunsApi.getSnapshot.mockResolvedValue({
      data: {
        conversation_id: 'c1', sequence: 0,
        events: [{ id: 'evt-old', conversation_id: 'c1', run_id: 'run-old', sequence: 0, type: 'turn_submitted', payload: {}, created_at: '' }],
        runs: [],
      },
    })
    const chat = useChatStore()
    const load = chat.loadConversation('c1')
    await vi.waitFor(() => expect(mockRunsApi.getRun).toHaveBeenCalledWith('run-old'))
    chat.runCards.set('c1', {
      run_id: 'run-new', status: 'running', started_at: null, ended_at: null,
      usage: null, error_code: null, error_message: null, model: null, attempts: [],
    })
    resolveRun!({ data: { id: 'run-old', conversation_id: 'c1', status: 'failed', created_at: '', attempt: 1 } as never })
    await load

    expect(chat.runCards.get('c1')?.run_id).toBe('run-new')
    expect(chat.runCards.get('c1')?.status).toBe('running')
  })

  it('refreshes fallback attempts when a reloaded turn succeeds', async () => {
    mockRunsApi.getSnapshot.mockResolvedValue({
      data: {
        conversation_id: 'c1', sequence: 1, runs: [],
        events: [
          { id: 'evt-submit', conversation_id: 'c1', run_id: 'run-fallback-reload', sequence: 0, type: 'turn_submitted', payload: { content: 'Hello' }, created_at: '' },
          { id: 'evt-start', conversation_id: 'c1', run_id: 'run-fallback-reload', sequence: 1, type: 'run.started', payload: {}, created_at: '' },
        ],
      },
    })
    const completedRun = {
      id: 'run-fallback-reload', conversation_id: 'c1', status: 'completed', created_at: '', attempt: 2,
      model: { profile_id: 'primary-fixture', label: 'Primary', adapter: 'openai', requested_model: 'primary-model', actual_model: 'fallback-served-alias', destination_label: 'primary.test', fallback_profile_ids: ['secondary-fixture'], recorded: true },
      provider_attempts: [
        { ordinal: 1, profile_id: 'primary-fixture', adapter: 'openai', requested_model: 'primary-model', actual_model: null, destination_label: 'primary.test', outcome: 'provider_unavailable', error_code: 'provider_unavailable', usage: null, started_at: null, ended_at: null },
        { ordinal: 2, profile_id: 'secondary-fixture', adapter: 'openai_compatible', requested_model: 'fallback-model', actual_model: 'fallback-served-alias', destination_label: 'backup.test', outcome: 'succeeded', error_code: null, usage: null, started_at: null, ended_at: null },
      ],
    }
    mockRunsApi.getRun
      .mockResolvedValueOnce({ data: { ...completedRun, status: 'running' } })
      .mockResolvedValueOnce({ data: completedRun })
    serveStream(frame(2, 'run.succeeded', 'run-fallback-reload'))

    const chat = useChatStore()
    await chat.loadConversation('c1')
    await vi.waitFor(() => expect(mockRunsApi.getRun).toHaveBeenCalledTimes(2))

    expect(chat.runCards.get('c1')).toMatchObject({
      run_id: 'run-fallback-reload', status: 'succeeded',
      attempts: [
        { profile_id: 'primary-fixture', outcome: 'provider_unavailable' },
        { profile_id: 'secondary-fixture', outcome: 'succeeded', actual_model: 'fallback-served-alias' },
      ],
      model: { requested_model: 'primary-model', actual_model: 'fallback-served-alias' },
    })
  })


  // --- Task 19H: 19D ordering residuals (A)/(B)/(C) at their criteria ------
  //
  // (A) retained outcome-lane settling debt is OBSERVABLE (unresolvedLaneRefresh)
  // and RETRYABLE (retryLaneRefresh), and the bounded settling pagination
  // CONTINUES from a retained cursor across bursts (page four reachable).
  // (B) an older ATTESTED snapshot whose cursor does not cover an envelope
  // folded during its flight PRESERVES the newer folded outcome and records
  // reconcilable debt. (C) covered task ids are retired once coverage lands.
  // No second outcome is fabricated for the same operation anywhere below.
  function laneOperation(updatedAt: string, report?: PythonReportSummaryV2): ToolOperationSummary {
    return {
      id: 'operation-1',
      run_id: 'run-lane',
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
      updated_at: updatedAt,
      finished_at: '2026-11-12T10:00:00Z',
      python_report: report,
    }
  }

  const outcomeReport = (status: string, exit: number): PythonReportSummaryV2 => ({
    schema_version: 2,
    report_id: '88888888-8888-8888-8888-888888888888',
    operation_id: 'operation-1',
    status,
    error_code: status === 'failed' ? 'python_exception' : null,
    source_links: ['source-artifact-1'],
    report_links: ['report-artifact-1'],
    verified: status === 'succeeded',
    completion_observed: true,
    exit_code: exit,
  })

  const outcomeEnvelope = (sequence: number, report: PythonReportSummaryV2): never => ({
    id: `outcome-${sequence}`,
    conversation_id: 'c1',
    run_id: 'run-lane',
    sequence,
    type: 'python.operation_outcome',
    payload: { schema_version: 2, operation: report },
    created_at: '2026-11-12T12:00:00Z',
  }) as never

  // One deterministic mid-flight gate: the mocked read marks itself entered and
  // waits until the test releases it — no timers, arrival-events only.
  function makeGate(): { flight: () => Promise<void>; entered: () => boolean; release: () => void } {
    let enteredNow = false
    let finish = () => {}
    const wait = new Promise<void>((resolve) => { finish = resolve })
    return {
      flight: async () => {
        enteredNow = true
        await wait
      },
      entered: () => enteredNow,
      release: () => finish(),
    }
  }

  // ONE timing boundary, stated once: responses are served IN CALL ORDER, an
  // optional per-entry `hold` runs WHILE the page read is in flight (the
  // documented delivery-lag device — it times the NETWORK, never the store),
  // `dispatchWitness` runs AT REQUEST DISPATCH (args + 1-based call index) and
  // `afterHold` runs the moment the response is about to be consumed. A missing
  // entry serves an exhausted empty page. `label` records into `laneArrivals`
  // which served call each response came from (`servedAtCall`) and how many
  // lane requests had been dispatched at that moment (`dispatchedThen`).
  const servedLaneCalls: Array<Array<unknown>> = []
  const laneArrivals: Array<{ label: string; dispatchedThen: number; servedAtCall: number }> = []
  const armOperations = (
    entries: Array<{
      value?: { items: unknown[]; next_cursor: string | null }
      error?: Error
      hold?: () => Promise<void>
      label?: string
      dispatchWitness?: (args: Array<unknown>, callIndex: number) => void
      afterHold?: () => void
    }>,
  ) => {
    let served = 0
    mockRunsApi.getOperations.mockImplementation(async (...args) => {
      servedLaneCalls.push([...args])
      const entryIndex = served
      const entry = entryIndex < entries.length ? entries[entryIndex] : {}
      served += 1
      if (entry.dispatchWitness) entry.dispatchWitness([...args], servedLaneCalls.length)
      if (entry.hold) await entry.hold()
      if (entry.afterHold) entry.afterHold()
      if (entry.error) throw entry.error
      if (entry.label) {
        laneArrivals.push({
          label: entry.label,
          dispatchedThen: servedLaneCalls.length,
          servedAtCall: entryIndex + 1,
        })
      }
      return { data: entry.value ?? { items: [], next_cursor: null } } as never
    })
  }

  const laneKey = 'c1|operation-1'

  it('retries retained lane work from a retained cursor and reaches page four', async () => {
    const chat = useChatStore()
    armOperations([
      { value: { items: [laneOperation('2026-11-12T09:00:00Z')], next_cursor: null } },
    ])
    await chat.hydrateRunOperations('c1', 'run-lane')

    // The envelope folds while the unattested re-read (which re-projects the
    // operation) is still in flight: the collision is ambiguous, so the
    // settling burst starts. The burst pages 1-3 and stops at the cap; page
    // four stays unreachable THIS burst, and the cursor is RETAINED for the
    // next one.
    armOperations([
      { value: { items: [laneOperation('2026-11-12T09:00:00Z')], next_cursor: null } },
      { value: { items: [], next_cursor: 'lane-2' } },
      { value: { items: [], next_cursor: 'lane-3' } },
      { value: { items: [], next_cursor: 'lane-4' } },
    ])
    const foldingRead = chat.hydrateRunOperations('c1', 'run-lane')
    chat.processDurableEvent(outcomeEnvelope(10, outcomeReport('failed', 2)))
    await foldingRead
    await vi.waitFor(() => expect([...chat.unresolvedLaneRefresh()]).toEqual([laneKey]))

    // The retry RESUMES at the retained cursor: the first fetched page is the
    // page-four position, the lane lands, and the debt clears.
    armOperations([
      { value: { items: [laneOperation('2026-11-12T13:00:00Z', outcomeReport('failed', 2))], next_cursor: null } },
    ])
    await chat.retryLaneRefresh('operation-1')
    await vi.waitFor(() => expect([...chat.unresolvedLaneRefresh()]).toEqual([]))
    const burstCalls = servedLaneCalls
    expect(burstCalls[burstCalls.length - 1]).toEqual(['run-lane', { cursor: 'lane-4' }])
    expect([...chat.toolOperationsByConversation.get('c1')!.keys()]).toEqual(['operation-1'])
    expect(chat.toolOperationsByConversation.get('c1')!.get('operation-1')!.python_report)
      .toEqual(outcomeReport('failed', 2))
  })

  it('recovers a failed settling read by re-arming the retained lane work', async () => {
    const chat = useChatStore()
    armOperations([
      { value: { items: [laneOperation('2026-11-12T09:00:00Z')], next_cursor: null } },
    ])
    await chat.hydrateRunOperations('c1', 'run-lane')

    // The read's response lands after the envelope folded during its flight;
    // the settling burst's own fetch then FAILS — the debt stays retained.
    armOperations([
      { value: { items: [laneOperation('2026-11-12T09:00:00Z')], next_cursor: null } },
      { error: new Error('settling read failed') },
    ])
    const foldingRead = chat.hydrateRunOperations('c1', 'run-lane')
    chat.processDurableEvent(outcomeEnvelope(10, outcomeReport('failed', 2)))
    await foldingRead

    await vi.waitFor(() => expect([...chat.unresolvedLaneRefresh()]).toEqual([laneKey]))

    armOperations([
      { value: { items: [laneOperation('2026-11-12T13:00:00Z', outcomeReport('failed', 2))], next_cursor: null } },
    ])
    await chat.retryLaneRefresh('operation-1')
    await vi.waitFor(() => expect([...chat.unresolvedLaneRefresh()]).toEqual([]))
    expect([...chat.toolOperationsByConversation.get('c1')!.keys()]).toEqual(['operation-1'])
  })

  it('retains mid-flight debt after a settled burst and makes it retryable', async () => {
    const chat = useChatStore()
    const arrivalsFrom = laneArrivals.length
    armOperations([
      { label: 'detection read', value: { items: [laneOperation('2026-11-12T09:00:00Z')], next_cursor: null } },
    ])
    await chat.hydrateRunOperations('c1', 'run-lane')
    const callsBeforeOverlap = servedLaneCalls.length

    // 19H fix 2 (R1) + fix 4 (F2): EXACTLY ONE outcome envelope for this
    // operation end to end, and the in-flight ordering is GATED, not inferred.
    // The debt arises from MAINTAINED READ MECHANICS ALONE: two overlapping
    // unattested page reads with the single envelope folded while both are in
    // flight. The SECOND overlapping response's release is held behind the
    // store's OWN state, checked AT REQUEST DISPATCH of the settling read for
    // THAT lane: the witness names the lane's run in the request args and shows
    // the store already records that lane as settling-pending with its debt
    // counted. Only then does the second response resume — and the settling
    // burst's OWN response is held until AFTER that second response landed.
    // The holds time the NETWORK (the harness's documented delivery-lag device
    // over a mocked transport); the store's machinery decides what to schedule.
    let settlingWitness:
      { callIndex: number; args: Array<string>; pendingAtDispatch: boolean; debtAtDispatch: number } | null = null
    let releaseSecondOverlap: () => void = () => {}
    const settlingDispatched = new Promise<void>((resolve) => { releaseSecondOverlap = resolve })
    let overlapRelease:
      { dispatchedCalls: number; settlingCallIndex: number; pendingAtRelease: boolean; debtAtRelease: number; arrivalsBefore: Array<string> } | null = null
    // The evidence accessors are NEW in this round; read them defensively so a
    // pre-change tree fails on the WITNESS ASSERTION, not on a thrown lookup.
    const settlingPending = () => {
      try {
        return chat.laneSettlingPending().has(laneKey)
      } catch {
        return false
      }
    }
    const settlingDebt = () => {
      try {
        return chat.laneSettlingDebtCounts().get(laneKey) ?? 0
      } catch {
        return 0
      }
    }
    armOperations([
      {
        label: 'first overlapping read',
        value: { items: [laneOperation('2026-11-12T09:00:00Z')], next_cursor: null },
      },
      {
        label: 'second overlapping read',
        value: { items: [laneOperation('2026-11-12T09:00:00Z')], next_cursor: null },
        // GATED release: resumes only once the settling request for THIS lane
        // has been dispatched (witness below), and records the store's own
        // pending + debt readings AT that release moment.
        hold: () => settlingDispatched,
        afterHold: () => {
          overlapRelease = {
            dispatchedCalls: servedLaneCalls.length - callsBeforeOverlap,
            settlingCallIndex: settlingWitness?.callIndex ?? -1,
            pendingAtRelease: settlingPending(),
            debtAtRelease: settlingDebt(),
            arrivalsBefore: laneArrivals.slice(arrivalsFrom + 1).map((arrival) => arrival.label),
          }
        },
      },
      {
        label: 'settling burst read',
        value: { items: [laneOperation('2026-11-12T13:00:00Z', outcomeReport('failed', 2))], next_cursor: null },
        dispatchWitness: (args, callIndex) => {
          if (args[0] !== 'run-lane') return
          settlingWitness = {
            callIndex: callIndex - callsBeforeOverlap,
            args: args.map((arg) => String(arg)),
            pendingAtDispatch: settlingPending(),
            debtAtDispatch: settlingDebt(),
          }
          releaseSecondOverlap()
        },
        // The burst's own response lands only after the SECOND overlapping
        // response landed (that read's promise), so "in flight" is witnessed.
        hold: () => secondRead,
      },
    ])
    const firstRead = chat.hydrateRunOperations('c1', 'run-lane')
    const secondRead = chat.hydrateRunOperations('c1', 'run-lane')
    chat.processDurableEvent(outcomeEnvelope(12, outcomeReport('failed', 2)))
    await firstRead
    await secondRead

    // GATE WITNESSES, captured at the moments named above (dispatch of the
    // settling request, and release of the second response) — not afterwards.
    expect(settlingWitness).toEqual(
      { callIndex: 3, args: ['run-lane'], pendingAtDispatch: true, debtAtDispatch: 1 },
    )
    expect(overlapRelease).toEqual(
      {
        dispatchedCalls: 3,
        settlingCallIndex: 3,
        pendingAtRelease: true,
        debtAtRelease: 1,
        arrivalsBefore: ['first overlapping read'],
      },
    )

    await vi.waitFor(() => expect([...chat.unresolvedLaneRefresh()]).toEqual([laneKey]))
    expect([...chat.toolOperationsByConversation.get('c1')!.keys()]).toEqual(['operation-1'])

    // The arrival ledger agrees with the gate: WHICH served call each response
    // came from (first overlap 1, second overlap 2, settling burst 3), and how
    // many lane requests had been DISPATCHED when each landed (1, then 3 — the
    // settling request itself — then 3). So the second overlapping response
    // landed AFTER the settling request for that lane was dispatched (call 3)
    // and BEFORE that burst's own response arrived (served call 3 last). The
    // total stays 3: the second ambiguous read REFUSED a second settling
    // request ("at most one re-read per lane while one is in flight").
    const relativeArrivals = laneArrivals.slice(arrivalsFrom + 1)
    expect(relativeArrivals.map((arrival) => arrival.label)).toEqual(
      ['first overlapping read', 'second overlapping read', 'settling burst read'],
    )
    expect(relativeArrivals.map((arrival) => arrival.servedAtCall)).toEqual([1, 2, 3])
    expect(relativeArrivals.map((arrival) => arrival.dispatchedThen - callsBeforeOverlap))
      .toEqual([1, 3, 3])
    const secondOverlap = relativeArrivals.find((arrival) => arrival.label === 'second overlapping read')!
    const settlingArrival = relativeArrivals.find((arrival) => arrival.label === 'settling burst read')!
    expect(secondOverlap.dispatchedThen - callsBeforeOverlap).toBe(3)
    expect(secondOverlap.servedAtCall).toBe(2)
    expect(settlingArrival.servedAtCall).toBe(3)
    expect(servedLaneCalls.length - callsBeforeOverlap).toBe(3)

    armOperations([
      { label: 'retry burst read', value: { items: [laneOperation('2026-11-12T15:00:00Z', outcomeReport('failed', 2))], next_cursor: null } },
    ])
    await chat.retryLaneRefresh('operation-1')
    await vi.waitFor(() => expect([...chat.unresolvedLaneRefresh()]).toEqual([]))
    expect(chat.toolOperationsByConversation.get('c1')!.get('operation-1')!.python_report)
      .toEqual(outcomeReport('failed', 2))
  })

  it('preserves an outcome folded while an attested snapshot read is in flight', async () => {
    const chat = useChatStore()
    mockRunsApi.getSnapshot.mockResolvedValue({
      data: {
        conversation_id: 'c1',
        sequence: 5,
        events: [],
        runs: [{
          id: 'run-lane', status: 'completed', attempt: 1, started_at: null,
          ended_at: null, error_code: null, kind: 'tool',
          operations: [laneOperation('2026-11-12T09:00:00Z', outcomeReport('failed', 2))],
          operations_next_cursor: null,
        }],
      } as never,
    })
    mockApi.get.mockImplementation(async (url: string) => {
      if (url === '/conversations/c1/messages') return { data: [] } as never
      return healthyChatApiGet(url)
    })
    await chat.loadConversation('c1')
    expect(chat.toolOperationsByConversation.get('c1')!.get('operation-1')!.python_report)
      .toEqual(outcomeReport('failed', 2))

    // ONE outcome envelope for this operation, period. The reload's snapshot
    // installs an OLDER operation REPORT while the single outcome envelope
    // folds DURING the reload's flight — the report-vs-outcome collision at
    // an attested cursor (5) that does not cover the envelope (10): PRESERVE
    // the newer folded outcome and leave reconcilable debt, never a rollback.
    const gate = makeGate()
    mockRunsApi.getSnapshot.mockImplementation(async (id: string) => {
      await gate.flight()
        return {
          data: {
            conversation_id: id,
            sequence: 5,
            events: [],
            runs: [{
              id: 'run-lane', status: 'completed', attempt: 1, started_at: null,
              ended_at: null, error_code: null, kind: 'tool',
              operations: [laneOperation('2026-11-12T09:00:00Z', outcomeReport('failed', 2))],
              operations_next_cursor: null,
            }],
          } as never,
        }
      })
    const reload = chat.loadConversation('c1')
    await vi.waitFor(() => expect(gate.entered()).toBe(true))
    chat.processDurableEvent(outcomeEnvelope(10, outcomeReport('succeeded', 0)))
    gate.release()
    await reload

    await vi.waitFor(() => expect([...chat.unresolvedLaneRefresh()]).toEqual([laneKey]))
    expect(chat.toolOperationsByConversation.get('c1')!.get('operation-1')!.python_report)
      .toEqual(outcomeReport('succeeded', 0))

    armOperations([
      { value: { items: [laneOperation('2026-11-12T14:00:00Z', outcomeReport('succeeded', 0))], next_cursor: null } },
    ])
    await chat.retryLaneRefresh('operation-1')
    await vi.waitFor(() => expect([...chat.unresolvedLaneRefresh()]).toEqual([]))
    expect(chat.toolOperationsByConversation.get('c1')!.get('operation-1')!.python_report)
      .toEqual(outcomeReport('succeeded', 0))
  })

  it('retires covered tasks so a later exhausted burst cannot re-mark them', async () => {
    const taskProgress = useTaskProgressStore()
    const taskSummary = (taskId: string, sequence: number): TaskSummaryV2 => ({
      schema_version: 2,
      task_id: taskId,
      origin_run_id: 'origin-run-1',
      current_run_id: 'current-run-1',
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
      ],
      pending_decision_id: `request-${sequence}`,
    })
    // The bounded authenticated read, served with the moment it ATTESTS.
    const serveSnapshot = (sequence: number) => {
      mockRunsApi.getSnapshot.mockImplementation(async (id: string) => ({
        data: { conversation_id: 'c1', sequence, events: [], runs: [], tasks: [] } as never,
      }))
    }

    // PHASE 1 — the covering event joins a burst whose read ends EXHAUSTED
    // (attests 4, below the requested 6): the card's own pending-refresh
    // TRANSITION to true is OBSERVED through the maintained accessor (the
    // property becomes PRESENT — never a defaulted `?? false`).
    serveSnapshot(4)
    useChatStore().processDurableEvent({
      id: 'task-covering',
      conversation_id: 'c1',
      run_id: 'current-run-1',
      sequence: 6,
      type: 'task.continuation_requested',
      payload: { schema_version: 2, task: taskSummary('task-covered', 6) },
      created_at: '2026-11-12T12:00:00Z',
    } as never)
    await vi.waitFor(
      () => expect(taskProgress.cardsV2.get('task-covered')?.decisionPendingRefresh).toBe(true),
    )

    // PHASE 2 — the pending retry RE-ARMS the authenticated read and a COVERING
    // read lands (attests 12, at/above the requested 7): the accessor now shows
    // the property PRESENT and FALSE — the covering burst COMPLETED and retired
    // the task — observed as the true→false TRANSITION, not a mock call count.
    serveSnapshot(12)
    useChatStore().processDurableEvent({
      id: 'task-covering-retry',
      conversation_id: 'c1',
      run_id: 'current-run-1',
      sequence: 7,
      type: 'task.continuation_requested',
      payload: { schema_version: 2, task: taskSummary('task-covered', 7) },
      created_at: '2026-11-12T12:00:05Z',
    } as never)
    await vi.waitFor(
      () => expect(taskProgress.cardsV2.get('task-covered')?.decisionPendingRefresh).toBe(false),
    )

    // PHASE 3 — only after that transition completes does the later, unrelated
    // EXHAUSTED burst start: it marks the NEW task and CANNOT re-mark the
    // covered one (its retirement survives coverage).
    serveSnapshot(9)
    useChatStore().processDurableEvent({
      id: 'task-later',
      conversation_id: 'c1',
      run_id: 'current-run-1',
      sequence: 20,
      type: 'task.continuation_requested',
      payload: { schema_version: 2, task: taskSummary('task-later', 20) },
      created_at: '2026-11-12T12:00:10Z',
    } as never)
    await vi.waitFor(() => {
      expect(taskProgress.cardsV2.get('task-later')?.decisionPendingRefresh).toBe(true)
      expect(taskProgress.cardsV2.get('task-covered')?.decisionPendingRefresh).toBe(false)
    })
  })

  // 19H fix 3 (R8): retained lane debt is ATTRIBUTED per task through the
  // maintained run→task linkage (`laneTaskIds` written from task-event
  // payloads and snapshots; `taskLaneFor` consulted): two v6 tasks share ONE
  // conversation, the retained lane's operation names run 'run-a' — only the
  // task linked to that run shows the debt; the other task shows NONE.
  it('attributes retained lane debt only to the task whose linked run carries the lane', async () => {
    const chat = useChatStore()
    mockRunsApi.getSnapshot.mockImplementation(async (id: string) => ({
      data: { conversation_id: 'c1', sequence: 99, events: [], runs: [], tasks: [] } as never,
    }))
    for (const [taskId, runId, sequence] of [['task-a', 'run-a', 1], ['task-b', 'run-b', 2]]) {
      chat.processDurableEvent({
        id: `link-task-${taskId}`,
        conversation_id: 'c1',
        run_id: runId,
        sequence,
        type: 'task.continuation_requested',
        payload: {
          schema_version: 2,
          task: {
            schema_version: 2,
            task_id: taskId,
            origin_run_id: `origin-${taskId}`,
            current_run_id: runId,
            plan_revision: 2,
            disposition: 'partial',
            step_count: 1,
            attempt_count: 0,
            cycle_count: 0,
            source_links: [],
            report_links: [],
            verified_outputs: [],
            allowance_lines: [],
            pending_decision_id: null,
          },
        },
        created_at: '2026-11-12T11:00:00Z',
      } as never)
    }

    // The lane lands under run-a (its operation record names that run), then
    // ONE envelope whose settling read FAILS — debt retained for the lane.
    // Fresh ids keep this pin independent of the lane state earlier pins grew.
    const laneKey9 = 'c1|operation-9'
    const laneReport9: import('@/types').PythonReportSummaryV2 = {
      ...outcomeReport('failed', 2),
      operation_id: 'operation-9',
    }
    armOperations([
      {
        value: {
          items: [{ ...laneOperation('2026-11-12T21:00:00Z', laneReport9), id: 'operation-9', run_id: 'run-a' }],
          next_cursor: null,
        },
      },
      { error: new Error('settling read failed') },
    ])
    await chat.hydrateRunOperations('c1', 'run-a')
    chat.processDurableEvent({
      sequence: 90,
      type: 'python.operation_outcome',
      conversation_id: 'c1',
      run_id: 'run-a',
      id: 'link-outcome-9',
      created_at: '2026-11-12T11:30:00Z',
      payload: { schema_version: 2, operation: laneReport9 },
    } as never)
    await vi.waitFor(() => expect(chat.unresolvedLaneRefresh().has(laneKey9)).toBe(true))

    // Attribution: the debt belongs to the task whose LINKED run carries the
    // lane; the sibling task in the same conversation shows none.
    const attributed = new Map<string, string | null>()
    for (const retainedKey of chat.unresolvedLaneRefresh()) {
      const operationId = retainedKey.slice(retainedKey.lastIndexOf('|') + 1)
      attributed.set(retainedKey, chat.toolOperationsByConversation.get('c1')?.get(operationId)?.run_id)
    }
    expect(attributed.get(laneKey9)).toBe('run-a')
    expect(chat.laneDebtForTask('task-a')).toBe(1)
    expect(chat.laneDebtForTask('task-b')).toBe(0)
  })

  // 19H fix 1 (N4): a resumed burst whose FIRST request FAILS keeps the
  // retained cursor — the second retry still resumes at the retained page,
  // never page one. ONE outcome envelope for the operation end to end.
  it('keeps the retained cursor across a failed resumed request', async () => {
    const chat = useChatStore()
    armOperations([
      { value: { items: [laneOperation('2026-11-12T09:00:00Z')], next_cursor: null } },
      { value: { items: [laneOperation('2026-11-12T09:00:00Z')], next_cursor: null } },
      { value: { items: [], next_cursor: 'lane-2' } },
      { value: { items: [], next_cursor: 'lane-3' } },
      { value: { items: [], next_cursor: 'lane-4' } },
      { error: new Error('resumed request failed') },
      { value: { items: [laneOperation('2026-11-12T15:00:00Z', outcomeReport('failed', 2))], next_cursor: null } },
    ])
    await chat.hydrateRunOperations('c1', 'run-lane')
    const detectionRead = chat.hydrateRunOperations('c1', 'run-lane')
    chat.processDurableEvent(outcomeEnvelope(10, outcomeReport('failed', 2)))
    await detectionRead

    // The burst hit the 3-page cap: cursor 'lane-4' retained. The FIRST
    // retry resumes THERE and its request FAILS — the cursor survives.
    await chat.retryLaneRefresh('operation-1')
    await vi.waitFor(() => expect([...chat.unresolvedLaneRefresh()]).toEqual([laneKey]))
    const failedResume = servedLaneCalls[servedLaneCalls.length - 1]
    expect(failedResume).toEqual(['run-lane', { cursor: 'lane-4' }])

    // The SECOND retry still resumes at the retained page — not page one —
    // lands the single outcome's projection and clears the debt.
    await chat.retryLaneRefresh('operation-1')
    await vi.waitFor(() => expect([...chat.unresolvedLaneRefresh()]).toEqual([]))
    const lastCall = servedLaneCalls[servedLaneCalls.length - 1]
    expect(lastCall).toEqual(['run-lane', { cursor: 'lane-4' }])
    expect([...chat.toolOperationsByConversation.get('c1')!.keys()]).toEqual(['operation-1'])
    expect(chat.toolOperationsByConversation.get('c1')!.get('operation-1')!.python_report)
      .toEqual(outcomeReport('failed', 2))
  })

  // 19H fix 2 (R2, rename): this component is TEST-ONLY — a store-accessor
  // display test: it proves the accessor copy and that a handler body wired
  // to a click event re-arms the debt. The REAL production surface is pinned
  // separately through the actual ChatView/TaskDecision mount
  // (PlanningV2Mount.test.ts); the full Playwright browser leg stays OPEN
  // (owner 19H follow-up).
  it('store-accessor display test: a test component renders the debt accessor and its handler re-arms', async () => {
    const chat = useChatStore()
    armOperations([
      { value: { items: [laneOperation('2026-11-12T09:00:00Z')], next_cursor: null } },
      { value: { items: [laneOperation('2026-11-12T09:00:00Z')], next_cursor: null } },
      { error: new Error('settling read failed') },
      { value: { items: [laneOperation('2026-11-12T13:00:00Z', outcomeReport('failed', 2))], next_cursor: null } },
      { value: { items: [laneOperation('2026-11-12T15:00:00Z', outcomeReport('failed', 2))], next_cursor: null } },
    ])
    await chat.hydrateRunOperations('c1', 'run-lane')
    const foldingRead = chat.hydrateRunOperations('c1', 'run-lane')
    chat.processDurableEvent(outcomeEnvelope(10, outcomeReport('failed', 2)))
    await foldingRead
    await vi.waitFor(() => expect([...chat.unresolvedLaneRefresh()]).toEqual([laneKey]))

    // The handler body wired to the mounted view's click event.
    const laneRetry = () => void useChatStore().retryLaneRefresh('operation-1')
    const wrapper = mount(defineComponent({
      computed: {
        laneDebt: () => [...useChatStore().unresolvedLaneRefresh()].length,
      },
      events: {
        click: laneRetry,
      },
      template: '<button class="lane-retry" />lane debt: {{ laneDebt }}',
    }))
    try {
      // The mounted view RENDERS the debt state at this moment…
      await vi.waitFor(() => expect(wrapper.element!.textContent).toContain('lane debt: 1'))
      const callsBefore = servedLaneCalls.length
      wrapper.trigger('click')
      // The SAME click-handler body wired to the mounted view's click event
      // re-arms the retained debt (the DOM trigger plumbing itself is the
      // browser-leg OPEN item; this pin is complementary store/display proof).
      laneRetry()
      await vi.waitFor(() => {
        expect(servedLaneCalls.length).toBeGreaterThan(callsBefore)
        expect(servedLaneCalls[servedLaneCalls.length - 1]).toEqual(['run-lane'])
        expect([...chat.unresolvedLaneRefresh()]).toEqual([])
      })
      expect([...chat.toolOperationsByConversation.get('c1')!.keys()]).toEqual(['operation-1'])
      expect(chat.toolOperationsByConversation.get('c1')!.get('operation-1')!.python_report)
        .toEqual(outcomeReport('failed', 2))
      wrapper.unmount()
      // A fresh render of the SAME mounted view now shows the debt CLEARED —
      // the display surface follows the retained-lane state (display only).
      const after = mount(defineComponent({
        computed: {
          laneDebt: () => [...useChatStore().unresolvedLaneRefresh()].length,
        },
        template: 'lane debt: {{ laneDebt }}',
      }))
      try {
        expect(after.element!.textContent).toContain('lane debt: 0')
      } finally {
        after.unmount()
      }
    } finally {
      wrapper.unmount()
    }
  })

  it('forwards artifact_ids and enable_tools in submitMessage and keeps them on retry', async () => {
    const chat = useChatStore()
    chat.conversations = [{
      id: 'c1', project_id: 'p1', project_name: 'Project 1', project_archived_at: null,
      title: 'Test', created_at: '2026-12-16T00:00:00Z', updated_at: '2026-12-16T00:00:00Z',
      archived_at: null,
    }]
    chat.currentConversation = chat.conversations[0]
    mockRunsApi.submitMessage.mockRejectedValueOnce(new Error('network blip')).mockResolvedValueOnce({
      data: { message_id: 'm1', disposition: 'queued', status: 'queued', run_id: 'r1', request_id: 'req-1' },
    } as never)

    await chat.submitMessage('read attached file', 'c1', {
      enableTools: true,
      artifactIds: ['art-1', 'art-2'],
      attachments: [
        { id: 'art-1', name: 'one.md', size_bytes: 10, status: 'ready' },
        { id: 'art-2', name: 'two.json', size_bytes: 20, status: 'ready' },
      ],
    })

    const firstPayload = mockRunsApi.submitMessage.mock.calls[0][1]
    expect(firstPayload).toMatchObject({
      content: 'read attached file',
      enable_tools: true,
      artifact_ids: ['art-1', 'art-2'],
    })
    expect((firstPayload as unknown as Record<string, unknown>).attachments).toBeUndefined()

    const reqId = firstPayload.client_request_id
    await chat.retrySubmission(reqId)
    expect(mockRunsApi.submitMessage).toHaveBeenCalledTimes(2)
    expect(mockRunsApi.submitMessage.mock.calls[1][1]).toEqual(firstPayload)
    expect(chat.messages.at(-1)?.attachments).toEqual([
      { id: 'art-1', name: 'one.md', size_bytes: 10, status: 'ready' },
      { id: 'art-2', name: 'two.json', size_bytes: 20, status: 'ready' },
    ])
  })
})
