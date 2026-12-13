import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { artifactsApi, conversationsApi, workspaceApi } from '@/services/api'
import { useArtifactsStore } from '@/stores/artifacts'
import { useChatStore } from '@/stores/chat'
import type {
  ConversationWorkspacePage,
  ConversationWorkspaceSummary,
  WorkspaceFileRead,
  WorkspaceFileSlice,
  WorkspaceTreePage,
} from '@/types'

vi.mock('@/services/api', () => ({
  default: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
  artifactsApi: { list: vi.fn(), download: vi.fn(), delete: vi.fn() },
  conversationsApi: { list: vi.fn(), get: vi.fn(), archive: vi.fn(), restore: vi.fn() },
  workspaceApi: {
    get: vi.fn(),
    readFile: vi.fn(),
    getTree: vi.fn(),
    readSlice: vi.fn(),
    downloadPath: vi.fn(),
    registerArtifact: vi.fn(),
  },
}))

const mockWorkspace = vi.mocked(workspaceApi)
const mockArtifacts = vi.mocked(artifactsApi)
const mockConversations = vi.mocked(conversationsApi)

function page(
  conversationId: string,
  ids: string[],
  nextCursor: string | null = null,
  fsUsage: Pick<ConversationWorkspaceSummary, 'fs_bytes' | 'fs_files'> = { fs_bytes: 0, fs_files: 0 },
): ConversationWorkspacePage {
  return {
    workspace: {
      id: `workspace-${conversationId}`,
      conversation_id: conversationId,
      project_id: 'project-1',
      schema_version: 1,
      storage_id: 'storage-1',
      status: 'available',
      created_at: '2026-10-20T12:00:00Z',
      ...fsUsage,
      quota: { committed_bytes: 10, committed_count: ids.length, reserved_bytes: 0, reserved_count: 0, max_bytes: 100, max_count: 10 },
    },
    files: {
      items: ids.map((id) => ({
        id,
        sha256: id.padEnd(64, 'a').slice(0, 64),
        size_bytes: 10,
        media_type: 'text/plain',
        conversation_id: conversationId,
        project_id: 'project-1',
        name: 'same-name.txt',
        source: 'upload',
        status: 'ready' as const,
        created_at: '2026-10-20T12:00:00Z',
        mutability: 'immutable' as const,
      })),
      next_cursor: nextCursor,
    },
  }
}

function read(artifactId: string, content: string, nextOffset: number | null = null): WorkspaceFileRead {
  return {
    workspace_id: 'workspace-c1',
    artifact_id: artifactId,
    version_id: artifactId,
    sha256: artifactId.padEnd(64, 'a').slice(0, 64),
    media_type: 'text/plain',
    size_bytes: 10,
    offset: 0,
    content,
    next_offset: nextOffset,
  }
}

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((done) => { resolve = done })
  return { promise, resolve }
}

describe('conversation file store', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    setActivePinia(createPinia())
    mockConversations.list.mockResolvedValue({ data: [] } as never)
  })

  it('hydrates the conversation association and paginates distinct same-name snapshots', async () => {
    mockWorkspace.get
      .mockResolvedValueOnce({ data: page('c1', ['file-1'], 'cursor-2') } as never)
      .mockResolvedValueOnce({ data: page('c1', ['file-2']) } as never)
    const store = useArtifactsStore()

    await store.loadConversation('c1')
    await store.loadMore('c1')

    expect(mockWorkspace.get).toHaveBeenNthCalledWith(1, 'c1', { limit: 50, cursor: undefined })
    expect(mockWorkspace.get).toHaveBeenNthCalledWith(2, 'c1', { limit: 50, cursor: 'cursor-2' })
    expect(store.workspaceByConversation.get('c1')?.id).toBe('workspace-c1')
    expect(store.byConversation.get('c1')?.map((item) => item.id)).toEqual(['file-1', 'file-2'])
  })

  it('carries the filesystem counters to the summary from one workspace request', async () => {
    mockWorkspace.get.mockResolvedValueOnce({
      data: page('c1', ['file-1'], null, { fs_bytes: 4096, fs_files: 3 }),
    } as never)
    const store = useArtifactsStore()

    await store.loadConversation('c1')

    const summary = store.workspaceByConversation.get('c1')
    expect(summary?.fs_bytes).toBe(4096)
    expect(summary?.fs_files).toBe(3)
    expect(summary?.quota.committed_bytes).toBe(10)
    expect(mockWorkspace.get).toHaveBeenCalledTimes(1)
  })

  it('keeps reads tied to an exact artifact and ignores a delayed response after switching conversations', async () => {
    const delayedRead = deferred<{ data: WorkspaceFileRead }>()
    mockWorkspace.get
      .mockResolvedValueOnce({ data: page('c1', ['file-c1']) } as never)
      .mockResolvedValueOnce({ data: page('c2', ['file-c2']) } as never)
    mockWorkspace.readFile.mockReturnValue(delayedRead.promise as never)
    const store = useArtifactsStore()
    await store.loadConversation('c1')
    const pendingRead = store.selectFile('c1', 'file-c1')
    await Promise.resolve()
    await store.loadConversation('c2')
    delayedRead.resolve({ data: read('file-c1', 'private old conversation') })
    await pendingRead

    expect(store.selectedByConversation.get('c1')).toBe('file-c1')
    expect(store.contentByArtifact.has('file-c1')).toBe(false)
    expect(store.byConversation.get('c2')?.map((item) => item.id)).toEqual(['file-c2'])
  })

  it('appends bounded read chunks and refuses to select an ID outside the active conversation list', async () => {
    mockWorkspace.get.mockResolvedValueOnce({ data: page('c1', ['file-1']) } as never)
    mockWorkspace.readFile
      .mockResolvedValueOnce({ data: read('file-1', 'first ', 6) } as never)
      .mockResolvedValueOnce({ data: { ...read('file-1', 'second'), offset: 6 } } as never)
    const store = useArtifactsStore()
    await store.loadConversation('c1')
    await store.selectFile('c1', 'not-in-this-conversation')
    expect(mockWorkspace.readFile).not.toHaveBeenCalled()

    await store.selectFile('c1', 'file-1')
    await store.readMore('c1', 'file-1')
    expect(store.contentByArtifact.get('file-1')?.content).toBe('first second')
    expect(mockWorkspace.readFile).toHaveBeenNthCalledWith(2, 'c1', 'file-1', { offset: 6, max_bytes: 16 * 1024 })
  })

  it('closes a file preview when its selected file is selected again', async () => {
    mockWorkspace.get.mockResolvedValueOnce({ data: page('c1', ['file-1']) } as never)
    mockWorkspace.readFile.mockResolvedValueOnce({ data: read('file-1', 'preview content') } as never)
    const store = useArtifactsStore()
    await store.loadConversation('c1')

    await store.selectFile('c1', 'file-1')
    expect(store.selectedByConversation.get('c1')).toBe('file-1')
    expect(store.contentByArtifact.get('file-1')?.content).toBe('preview content')

    await store.selectFile('c1', 'file-1')

    expect(store.selectedByConversation.get('c1')).toBeNull()
    expect(mockWorkspace.readFile).toHaveBeenCalledTimes(1)
  })

  it('keeps a pinned artifact listed and reports a safe delete refusal', async () => {
    mockWorkspace.get.mockResolvedValueOnce({ data: page('c1', ['file-1']) } as never)
    mockArtifacts.delete.mockRejectedValueOnce({
      response: { data: { detail: { error: { code: 'artifact_is_pinned' } } } },
    })
    const store = useArtifactsStore()
    await store.loadConversation('c1')
    await store.deleteArtifact('c1', 'file-1')

    expect(store.byConversation.get('c1')?.[0].id).toBe('file-1')
    expect(store.error).toBe('This file is in use by an active operation and cannot be deleted.')
  })

  it('refreshes conversation state when file deletion conflicts with an archived conversation', async () => {
    const archivedConversation = {
      id: 'c1', project_id: 'project-1', project_name: 'Production',
      project_archived_at: null, title: 'Conversation', created_at: '', updated_at: '',
      archived_at: '2026-10-22T12:00:00Z',
    }
    mockWorkspace.get.mockResolvedValueOnce({ data: page('c1', ['file-1']) } as never)
    mockArtifacts.delete.mockRejectedValueOnce({
      response: {
        status: 409,
        data: { detail: { error: { code: 'conversation_archived', message: 'Restore this conversation before continuing.' } } },
      },
    })
    mockConversations.get.mockResolvedValueOnce({ data: archivedConversation } as never)
    const chat = useChatStore()
    chat.currentConversation = { ...archivedConversation, archived_at: null }
    chat.conversationMetadataReady = true
    const store = useArtifactsStore()
    await store.loadConversation('c1')

    await store.deleteArtifact('c1', 'file-1')

    expect(chat.currentConversationReadOnly).toBe(true)
    expect(chat.currentConversation?.archived_at).toBe(archivedConversation.archived_at)
    expect(store.error).toBe('Restore this conversation before continuing.')
    expect(store.byConversation.get('c1')?.[0].id).toBe('file-1')
  })

  it('browses workspace directories, reads line slices, ignores stale reads, and downloads files', async () => {
    const page1: WorkspaceTreePage = {
      path: 'src',
      entries: [
        { path: 'src/sub', name: 'sub', type: 'dir', size: 0 },
        { path: 'src/a.txt', name: 'a.txt', type: 'file', size: 120 },
      ],
      truncated: true,
      next_cursor: 'src/a.txt',
    }
    const page2: WorkspaceTreePage = {
      path: 'src',
      entries: [{ path: 'src/b.txt', name: 'b.txt', type: 'file', size: 80 }],
      truncated: false,
      next_cursor: null,
    }
    const slice1: WorkspaceFileSlice = {
      path: 'src/a.txt',
      start_line: 1,
      end_line: 2,
      total_lines: 4,
      truncated: true,
      sha256: 'a'.repeat(64),
      content: '1: line1\n2: line2',
    }
    const slice2: WorkspaceFileSlice = {
      path: 'src/a.txt',
      start_line: 3,
      end_line: 4,
      total_lines: 4,
      truncated: false,
      sha256: 'a'.repeat(64),
      content: '3: line3\n4: line4',
    }

    mockWorkspace.getTree
      .mockResolvedValueOnce({ data: page1 } as never)
      .mockResolvedValueOnce({ data: page2 } as never)
    mockWorkspace.readSlice
      .mockResolvedValueOnce({ data: slice1 } as never)
      .mockResolvedValueOnce({ data: slice2 } as never)
    mockWorkspace.downloadPath.mockResolvedValueOnce({ data: new Blob(['hello']) } as never)

    const createObjectURL = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:mock')
    const revokeObjectURL = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})

    try {
      const store = useArtifactsStore()
      await store.loadTree('c1', 'src')
      await store.loadMoreTree('c1')

      expect(mockWorkspace.getTree).toHaveBeenNthCalledWith(1, 'c1', { path: 'src', depth: 1, limit: 100, cursor: undefined })
      expect(mockWorkspace.getTree).toHaveBeenNthCalledWith(2, 'c1', { path: 'src', depth: 1, limit: 100, cursor: 'src/a.txt' })
      expect(store.treeEntriesByConversation.get('c1')?.map((e) => e.path)).toEqual(['src/sub', 'src/a.txt', 'src/b.txt'])

      // Refuses directory selection or unknown path.
      await store.selectTreeFile('c1', 'src/sub')
      await store.selectTreeFile('c1', 'src/missing.txt')
      expect(mockWorkspace.readSlice).not.toHaveBeenCalled()

      await store.selectTreeFile('c1', 'src/a.txt')
      await store.readMoreSlice('c1')
      expect(mockWorkspace.readSlice).toHaveBeenNthCalledWith(1, 'c1', { path: 'src/a.txt', start_line: 1, max_lines: 200, max_bytes: 12 * 1024 })
      expect(mockWorkspace.readSlice).toHaveBeenNthCalledWith(2, 'c1', { path: 'src/a.txt', start_line: 3, max_lines: 200, max_bytes: 12 * 1024 })
      expect(store.sliceByConversation.get('c1')?.content).toBe('1: line1\n2: line2\n3: line3\n4: line4')
      expect(store.sliceByConversation.get('c1')?.truncated).toBe(false)

      await store.downloadTreeFile('c1', 'src/a.txt', 'a.txt')
      expect(mockWorkspace.downloadPath).toHaveBeenCalledWith('c1', 'src/a.txt')
      expect(click).toHaveBeenCalledTimes(1)

      // Toggles preview off on second click.
      await store.selectTreeFile('c1', 'src/a.txt')
      expect(store.selectedTreePathByConversation.get('c1')).toBeNull()
      expect(store.sliceByConversation.has('c1')).toBe(false)
    } finally {
      createObjectURL.mockRestore()
      revokeObjectURL.mockRestore()
      click.mockRestore()
    }
  })

  it('ignores delayed workspace slice responses after switching directories', async () => {
    const delayed = deferred<{ data: WorkspaceFileSlice }>()
    mockWorkspace.getTree
      .mockResolvedValueOnce({
        data: { path: '.', entries: [{ path: 'old.txt', name: 'old.txt', type: 'file', size: 10 }], truncated: false, next_cursor: null },
      } as never)
      .mockResolvedValueOnce({
        data: { path: 'sub', entries: [], truncated: false, next_cursor: null },
      } as never)
    mockWorkspace.readSlice.mockReturnValueOnce(delayed.promise as never)

    const store = useArtifactsStore()
    await store.loadTree('c1', '.')
    const pending = store.selectTreeFile('c1', 'old.txt')
    await Promise.resolve()
    await store.loadTree('c1', 'sub')
    delayed.resolve({
      data: { path: 'old.txt', start_line: 1, end_line: 1, total_lines: 1, truncated: false, sha256: 'a'.repeat(64), content: '1: stale' },
    })
    await pending

    expect(store.selectedTreePathByConversation.get('c1')).toBeNull()
    expect(store.sliceByConversation.has('c1')).toBe(false)
  })

  it('registers a workspace file as an artifact and updates conversation artifacts', async () => {
    const initial = page('c1', ['existing-1'])
    const created = {
      id: 'registered-1',
      sha256: 'c'.repeat(64),
      size_bytes: 64,
      media_type: 'text/markdown',
      conversation_id: 'c1',
      project_id: 'project-1',
      name: 'report.md',
      source: 'workspace_register',
      status: 'ready' as const,
      created_at: '2026-10-20T12:05:00Z',
      mutability: 'immutable' as const,
    }
    const refreshed = {
      workspace: {
        ...initial.workspace,
        quota: { ...initial.workspace.quota, committed_bytes: 74, committed_count: 2 },
      },
      files: {
        items: [created, ...initial.files.items],
        next_cursor: null,
      },
    }

    mockWorkspace.get
      .mockResolvedValueOnce({ data: initial } as never)
      .mockResolvedValueOnce({ data: refreshed } as never)
    mockWorkspace.registerArtifact.mockResolvedValueOnce({ data: created } as never)

    const store = useArtifactsStore()
    await store.loadConversation('c1')
    const result = await store.registerWorkspaceFile('c1', 'out/report.md')

    expect(result).toEqual(created)
    expect(mockWorkspace.registerArtifact).toHaveBeenCalledWith('c1', { path: 'out/report.md' })
    expect(store.byConversation.get('c1')?.map((item) => item.id)).toEqual(['registered-1', 'existing-1'])
    expect(store.workspaceByConversation.get('c1')?.quota.committed_count).toBe(2)
    expect(store.registeringPath).toBeNull()
    expect(store.treeError).toBeNull()
  })

  it('carries the filesystem counters and the hidden-entry count on the shared workspace types', () => {
    // The API reports fs_bytes/fs_files on the summary and hidden_entries on the
    // list-dir result (review E7), so the shared types declare them: a component
    // reads them off `ConversationWorkspaceSummary`/`WorkspaceTreePage` directly
    // instead of a locally widened copy that silently drops them.
    const usage: Pick<ConversationWorkspaceSummary, 'fs_bytes' | 'fs_files'> = { fs_bytes: 4096, fs_files: 3 }
    const listDir: WorkspaceTreePage = {
      path: '.',
      entries: [{ path: 'notes.txt', name: 'notes.txt', type: 'file', size: 32 }],
      truncated: false,
      next_cursor: null,
      hidden_entries: 3,
    }

    expect(usage.fs_bytes).toBe(4096)
    expect(usage.fs_files).toBe(3)
    expect(listDir.hidden_entries).toBe(3)
  })

  it('records synced workspace paths from tree loads and workspace.file_synced path updates', async () => {
    mockWorkspace.getTree.mockResolvedValueOnce({
      data: {
        path: 'uploads',
        entries: [
          { path: 'uploads/spec.pdf', name: 'spec.pdf', type: 'file', size: 512 },
          { path: 'notes.txt', name: 'notes.txt', type: 'file', size: 32 },
        ],
        truncated: false,
        next_cursor: null,
      },
    } as never)

    const store = useArtifactsStore()
    await store.loadTree('c1', 'uploads')
    store.recordSyncedPath('c1', 'custom/synced.csv')
    store.recordSyncedPath('c1', 'uploads/spec.pdf')

    expect([...(store.syncedPathsByConversation.get('c1') ?? [])]).toEqual([
      'uploads/spec.pdf',
      'custom/synced.csv',
    ])
  })
})
