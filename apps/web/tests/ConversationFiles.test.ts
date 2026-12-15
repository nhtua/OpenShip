import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import ConversationFiles from '@/components/chat/ConversationFiles.vue'
import type { ArtifactSummary, ConversationWorkspaceSummary } from '@/types'

const workspace: ConversationWorkspaceSummary = {
  id: 'workspace-1',
  conversation_id: 'conversation-1',
  project_id: 'project-1',
  schema_version: 1,
  storage_id: 'storage-1',
  status: 'available',
  created_at: '2026-10-20T12:00:00Z',
  quota: {
    committed_bytes: 512,
    committed_count: 2,
    reserved_bytes: 0,
    reserved_count: 0,
    max_bytes: 1024,
    max_count: 20,
  },
}

function artifact(id: string, name: string, status: ArtifactSummary['status'] = 'ready'): ArtifactSummary {
  return {
    id,
    sha256: id.padEnd(64, 'a').slice(0, 64),
    size_bytes: 256,
    media_type: 'text/plain',
    conversation_id: 'conversation-1',
    project_id: 'project-1',
    name,
    source: 'brave_web_search',
    status,
    created_at: '2026-10-20T12:00:00Z',
    mutability: 'immutable',
  }
}

function props(overrides: Record<string, unknown> = {}) {
  return {
    conversationId: 'conversation-1',
    workspace,
    files: [artifact('artifact-1', 'same.txt'), artifact('artifact-2', 'same.txt')],
    loading: false,
    loadingMore: false,
    error: null,
    nextCursor: null,
    selectedArtifactId: null,
    selectedContent: null,
    selectedNextOffset: null,
    readingArtifactId: null,
    deletingArtifactId: null,
    ...overrides,
  }
}

describe('ConversationFiles', () => {
  it('wraps full filenames and keeps internal artifact IDs out of the list', async () => {
    const longName = 'search-results-with-a-long-filename.json'
    const wrapper = mount(ConversationFiles, {
      props: props({ files: [artifact('artifact-id-one', longName), artifact('artifact-id-two', longName)] }),
    })
    expect(wrapper.get('[data-testid="conversation-file-list"]').exists()).toBe(true)
    const rows = wrapper.findAll('[data-testid="conversation-file"]')
    expect(rows).toHaveLength(2)
    expect(rows[0].text()).toContain(longName)
    expect(rows[1].text()).toContain(longName)
    expect(rows[0].text()).not.toContain('artifact-id-one')
    expect(rows[1].text()).not.toContain('artifact-id-two')
    expect(rows[0].find('span').classes()).toContain('break-words')
    expect(wrapper.text()).toContain('512 B of 1 KB used')
  })

  it('selects, downloads, and requests deletion by exact artifact ID', async () => {
    const wrapper = mount(ConversationFiles, { props: props() })
    const preview = wrapper.get('[aria-label="Preview same.txt"]')
    const download = wrapper.get('[aria-label="Download same.txt"]')
    const remove = wrapper.get('[aria-label="Delete same.txt"]')
    expect(preview.text()).toBe('')
    expect(preview.get('i').classes()).toContain('pi-eye')
    expect(download.text()).toBe('')
    expect(download.get('i').classes()).toContain('pi-download')
    expect(remove.text()).toBe('')
    expect(remove.get('i').classes()).toContain('pi-trash')

    await preview.trigger('click')
    await download.trigger('click')
    await remove.trigger('click')

    expect(wrapper.emitted('select-file')?.[0]).toEqual(['conversation-1', 'artifact-1'])
    expect(wrapper.emitted('download-file')?.[0]).toEqual(['artifact-1', 'same.txt'])
    expect(wrapper.emitted('delete-file')?.[0]).toEqual(['conversation-1', 'artifact-1'])
  })

  it('keeps archived files readable and blocks delete controls and emits', async () => {
    const wrapper = mount(ConversationFiles, { props: props({ readOnly: true }) })

    expect(wrapper.get('[aria-label="Preview same.txt"]').exists()).toBe(true)
    expect(wrapper.get('[aria-label="Download same.txt"]').exists()).toBe(true)
    expect(wrapper.find('[aria-label="Delete same.txt"]').exists()).toBe(false)
    await wrapper.get('[aria-label="Preview same.txt"]').trigger('click')
    await wrapper.get('[aria-label="Download same.txt"]').trigger('click')

    expect(wrapper.emitted('select-file')?.[0]).toEqual(['conversation-1', 'artifact-1'])
    expect(wrapper.emitted('download-file')?.[0]).toEqual(['artifact-1', 'same.txt'])
    expect(wrapper.emitted('delete-file')).toBeUndefined()
  })

  it('keeps the close-preview button enabled while the selected file is loading', () => {
    const wrapper = mount(ConversationFiles, {
      props: props({ selectedArtifactId: 'artifact-1', readingArtifactId: 'artifact-1' }),
    })
    const closePreview = wrapper.get('[aria-label="Close preview same.txt"]')
    expect(closePreview.attributes('disabled')).toBeUndefined()
  })

  it('renders selected content as text, and shows pagination and pinned-delete failures', async () => {
    const hostile = '<img src=x onerror=alert(1)>'
    const wrapper = mount(ConversationFiles, {
      props: props({
        selectedArtifactId: 'artifact-1',
        selectedContent: hostile,
        nextCursor: 'next-page',
        error: 'This file is in use by an active operation and cannot be deleted.',
      }),
    })
    expect(wrapper.find('[data-testid="selected-file-content"] img').exists()).toBe(false)
    expect(wrapper.get('[data-testid="selected-file-content"]').text()).toContain(hostile)
    expect(wrapper.get('[role="alert"]').text()).toContain('active operation')
    await wrapper.get('[data-testid="load-more-files"]').trigger('click')
    expect(wrapper.emitted('load-more')?.[0]).toEqual(['conversation-1'])
  })

  it('pretty-prints valid JSON and leaves incomplete JSON readable as text', async () => {
    const jsonArtifact = { ...artifact('json-artifact', 'search-results.json'), media_type: 'application/json' }
    const rawJson = '{"query":"nearest star","items":[{"rank":1,"title":"Alpha Centauri"}]}'
    const valid = mount(ConversationFiles, {
      props: props({
        files: [jsonArtifact],
        selectedArtifactId: jsonArtifact.id,
        selectedContent: rawJson,
      }),
    })
    expect(valid.get('[data-testid="selected-file-content"] pre').text()).toBe(
      JSON.stringify(JSON.parse(rawJson), null, 2),
    )
    expect(valid.get('[data-testid="selected-file-content"]').text()).not.toContain(`Version ${jsonArtifact.id}`)

    const partialJson = '{"query":"nearest star","items":['
    const partial = mount(ConversationFiles, {
      props: props({
        files: [jsonArtifact],
        selectedArtifactId: jsonArtifact.id,
        selectedContent: partialJson,
        selectedNextOffset: 1024,
      }),
    })
    expect(partial.get('[data-testid="selected-file-content"] pre').text()).toBe(partialJson)
  })

  it('distinguishes empty history from unavailable storage', async () => {
    const empty = mount(ConversationFiles, {
      props: props({ files: [], workspace: { ...workspace, quota: { ...workspace.quota, committed_count: 0 } } }),
    })
    expect(empty.text()).toContain('No saved files in this conversation.')
    expect(empty.text()).not.toContain('storage is unavailable')

    const unavailable = mount(ConversationFiles, {
      props: props({ files: [], workspace: { ...workspace, status: 'unavailable' } }),
    })
    expect(unavailable.text()).toContain('Workspace storage is unavailable.')
    expect(unavailable.text()).not.toContain('No saved files')
  })

  it('browses workspace directories, previews bounded line slices safely, and downloads files', async () => {
    const hostileSlice = '<img src=x onerror=alert(1)>'
    const wrapper = mount(ConversationFiles, {
      props: props({
        treePath: 'src/pkg',
        treeEntries: [
          { path: 'src/pkg/sub', name: 'sub', type: 'dir', size: 0 },
          { path: 'src/pkg/app.py', name: 'app.py', type: 'file', size: 320 },
        ],
        treeNextCursor: 'src/pkg/app.py',
        selectedTreePath: 'src/pkg/app.py',
        selectedSlice: {
          path: 'src/pkg/app.py',
          start_line: 1,
          end_line: 2,
          total_lines: 5,
          truncated: true,
          sha256: 'b'.repeat(64),
          content: `1: print("hi")\n2: ${hostileSlice}`,
        },
      }),
    })

    await wrapper.get('[data-testid="tab-workspace-files"]').trigger('click')
    expect(wrapper.emitted('navigate-tree')?.[0]).toEqual(['conversation-1', 'src/pkg'])

    expect(wrapper.get('[data-testid="workspace-tree-list"]').text()).toContain('sub')
    expect(wrapper.get('[data-testid="workspace-tree-list"]').text()).toContain('app.py')
    expect(wrapper.find('[aria-label="Delete app.py"]').exists()).toBe(false)

    await wrapper.get('[aria-label="Open directory sub"]').trigger('click')
    expect(wrapper.emitted('navigate-tree')?.[1]).toEqual(['conversation-1', 'src/pkg/sub'])

    await wrapper.get('[data-testid="workspace-root-crumb"]').trigger('click')
    expect(wrapper.emitted('navigate-tree')?.[2]).toEqual(['conversation-1', '.'])

    await wrapper.get('[aria-label="Close preview app.py"]').trigger('click')
    expect(wrapper.emitted('select-tree-file')?.[0]).toEqual(['conversation-1', 'src/pkg/app.py'])

    await wrapper.get('[aria-label="Download app.py"]').trigger('click')
    expect(wrapper.emitted('download-tree-file')?.[0]).toEqual(['conversation-1', 'src/pkg/app.py', 'app.py'])

    const preview = wrapper.get('[data-testid="workspace-file-preview"]')
    expect(preview.text()).toContain('Lines 1–2 of 5')
    expect(preview.find('img').exists()).toBe(false)
    expect(preview.get('pre').text()).toContain(hostileSlice)

    await wrapper.get('[data-testid="read-more-slice"]').trigger('click')
    expect(wrapper.emitted('read-more-slice')?.[0]).toEqual(['conversation-1'])

    await wrapper.get('[data-testid="load-more-tree"]').trigger('click')
    expect(wrapper.emitted('load-more-tree')?.[0]).toEqual(['conversation-1'])
  })

  it('keeps one row for a renamed artifact and shows its workspace path', async () => {
    const wrapper = mount(ConversationFiles, {
      props: props({
        files: [artifact('artifact-1', 'report.md')],
        artifactPaths: { 'artifact-1': 'reports/draft.md' },
      }),
    })

    const rows = wrapper.findAll('[data-testid="conversation-file"]')
    expect(rows).toHaveLength(1)
    expect(rows[0].attributes('data-artifact-id')).toBe('artifact-1')
    expect(rows[0].get('[data-testid="conversation-file-path"]').text()).toBe('reports/draft.md')

    // The workspace file moves; the artifact keeps its id. The row is the
    // artifact, so the rename updates the path attribute instead of splitting
    // the same file into a second row.
    await wrapper.setProps({ artifactPaths: { 'artifact-1': 'reports/final.md' } })

    const afterRename = wrapper.findAll('[data-testid="conversation-file"]')
    expect(afterRename).toHaveLength(1)
    expect(afterRename[0].attributes('data-artifact-id')).toBe('artifact-1')
    expect(afterRename[0].text()).toContain('reports/final.md')
    expect(afterRename[0].text()).not.toContain('reports/draft.md')
  })

  it('renders filesystem usage from the workspace summary', () => {
    const wrapper = mount(ConversationFiles, {
      props: props({ workspace: { ...workspace, fs_bytes: 2048, fs_files: 7 } }),
    })

    const usage = wrapper.get('[data-testid="conversation-files-filesystem"]')
    expect(usage.text()).toContain('7 files')
    expect(usage.text()).toContain('2 KB on disk')
  })

  it('keeps the quota line when the summary reports no filesystem usage', () => {
    const wrapper = mount(ConversationFiles, { props: props() })

    expect(wrapper.find('[data-testid="conversation-files-filesystem"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('512 B of 1 KB used')
  })

  it('marks the registered badge on the exact mapped path, never on a matching basename', async () => {
    const wrapper = mount(ConversationFiles, {
      props: props({
        files: [artifact('artifact-summary', 'summary.md'), artifact('artifact-notes', 'notes.txt')],
        artifactPaths: { 'artifact-summary': 'reports/summary.md' },
        treePath: '.',
        treeEntries: [
          { path: 'reports/summary.md', name: 'summary.md', type: 'file' as const, size: 240 },
          { path: 'scratch/notes.txt', name: 'notes.txt', type: 'file' as const, size: 64 },
          { path: 'summary.md', name: 'summary.md', type: 'file' as const, size: 30 },
        ],
      }),
    })

    await wrapper.get('[data-testid="tab-workspace-files"]').trigger('click')

    expect(
      wrapper.get('[data-entry-path="reports/summary.md"]').find('[data-testid="workspace-entry-artifact-badge"]').exists(),
    ).toBe(true)
    // The basename of an unrelated artifact (artifact-notes → notes.txt): the
    // workspace file at scratch/notes.txt is not that artifact, so no badge.
    expect(
      wrapper.get('[data-entry-path="scratch/notes.txt"]').find('[data-testid="workspace-entry-artifact-badge"]').exists(),
    ).toBe(false)
    // Same basename as the registered artifact, different path: no badge either.
    expect(
      wrapper.get('[data-entry-path="summary.md"]').find('[data-testid="workspace-entry-artifact-badge"]').exists(),
    ).toBe(false)
  })

  it('keeps one artifact row when a move replaces its workspace path', async () => {
    const wrapper = mount(ConversationFiles, {
      props: props({
        files: [artifact('artifact-1', 'report.md')],
        artifactPaths: { 'artifact-1': 'out/report.md' },
      }),
    })

    expect(wrapper.findAll('[data-testid="conversation-file"]')).toHaveLength(1)

    await wrapper.setProps({ artifactPaths: { 'artifact-1': 'final/report.md' } })

    const rows = wrapper.findAll('[data-testid="conversation-file"]')
    expect(rows).toHaveLength(1)
    expect(rows[0].attributes('data-artifact-id')).toBe('artifact-1')
    expect(rows[0].text()).toContain('final/report.md')
    expect(rows[0].text()).not.toContain('out/report.md')
  })

  it('switches All, Workspace, and Artifacts filter pills and renders badges and register controls', async () => {
    const syncedFile = { path: 'uploads/input.csv', name: 'input.csv', type: 'file' as const, size: 120 }
    const registeredFile = { path: 'reports/summary.md', name: 'summary.md', type: 'file' as const, size: 240 }
    const plainFile = { path: 'notes.txt', name: 'notes.txt', type: 'file' as const, size: 64 }

    const wrapper = mount(ConversationFiles, {
      props: props({
        files: [artifact('artifact-summary', 'summary.md')],
        artifactPaths: { 'artifact-summary': 'reports/summary.md' },
        treePath: '.',
        treeEntries: [syncedFile, registeredFile, plainFile],
        syncedPaths: ['uploads/input.csv'],
      }),
    })

    // Defaults to Artifacts tab.
    expect(wrapper.get('[data-testid="tab-saved-artifacts"]').attributes('aria-selected')).toBe('true')
    expect(wrapper.get('[data-testid="tab-all-files"]').attributes('aria-selected')).toBe('false')
    expect(wrapper.get('[data-testid="tab-workspace-files"]').attributes('aria-selected')).toBe('false')
    expect(wrapper.find('[data-testid="conversation-file-list"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="workspace-tree"]').exists()).toBe(false)

    // Workspace tab shows only workspace tree and emits navigate-tree.
    await wrapper.get('[data-testid="tab-workspace-files"]').trigger('click')
    expect(wrapper.get('[data-testid="tab-workspace-files"]').attributes('aria-selected')).toBe('true')
    expect(wrapper.find('[data-testid="conversation-file-list"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="workspace-tree"]').exists()).toBe(true)
    expect(wrapper.emitted('navigate-tree')?.[0]).toEqual(['conversation-1', '.'])

    // All tab shows both registered artifacts and workspace working files.
    await wrapper.get('[data-testid="tab-all-files"]').trigger('click')
    expect(wrapper.get('[data-testid="tab-all-files"]').attributes('aria-selected')).toBe('true')
    expect(wrapper.find('[data-testid="conversation-file-list"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="workspace-tree"]').exists()).toBe(true)
    expect(wrapper.emitted('navigate-tree')?.[1]).toEqual(['conversation-1', '.'])

    const syncedRow = wrapper.get('[data-entry-path="uploads/input.csv"]')
    expect(syncedRow.find('[data-testid="workspace-entry-synced-badge"]').exists()).toBe(true)
    expect(syncedRow.find('[data-testid="workspace-entry-artifact-badge"]').exists()).toBe(false)

    const registeredRow = wrapper.get('[data-entry-path="reports/summary.md"]')
    expect(registeredRow.find('[data-testid="workspace-entry-synced-badge"]').exists()).toBe(false)
    expect(registeredRow.find('[data-testid="workspace-entry-artifact-badge"]').exists()).toBe(true)

    const plainRow = wrapper.get('[data-entry-path="notes.txt"]')
    expect(plainRow.find('[data-testid="workspace-entry-synced-badge"]').exists()).toBe(false)
    expect(plainRow.find('[data-testid="workspace-entry-artifact-badge"]').exists()).toBe(false)

    const registerBtn = plainRow.get('[data-testid="register-workspace-file-button"]')
    expect((registerBtn.element as HTMLButtonElement).disabled).toBe(false)
    await registerBtn.trigger('click')
    expect(wrapper.emitted('register-tree-file')?.[0]).toEqual(['conversation-1', 'notes.txt'])

    await wrapper.setProps({ readOnly: true })
    const disabledBtn = wrapper.get('[data-entry-path="notes.txt"] [data-testid="register-workspace-file-button"]')
    expect((disabledBtn.element as HTMLButtonElement).disabled).toBe(true)
    await disabledBtn.trigger('click')
    expect(wrapper.emitted('register-tree-file')).toHaveLength(1)
  })
})
