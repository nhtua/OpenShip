<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import Icon from '@/components/common/Icon.vue'
import type {
  ArtifactSummary,
  ConversationWorkspaceSummary,
  WorkspaceFileSlice,
  WorkspaceTreeEntry,
} from '@/types'

const props = withDefaults(defineProps<{
  conversationId: string
  workspace: ConversationWorkspaceSummary | null
  files: ArtifactSummary[]
  loading: boolean
  loadingMore: boolean
  error: string | null
  nextCursor: string | null
  selectedArtifactId: string | null
  selectedContent: string | null
  selectedNextOffset: number | null
  readingArtifactId: string | null
  deletingArtifactId: string | null
  readOnly?: boolean
  /** Workspace path per artifact id: the stable link between the two lists. */
  artifactPaths?: Record<string, string>
  treePath?: string
  treeEntries?: WorkspaceTreeEntry[]
  treeLoading?: boolean
  treeLoadingMore?: boolean
  treeError?: string | null
  treeNextCursor?: string | null
  selectedTreePath?: string | null
  selectedSlice?: WorkspaceFileSlice | null
  readingTreePath?: string | null
  registeringPath?: string | null
  syncedPaths?: string[]
}>(), {
  readOnly: false,
  artifactPaths: () => ({}),
  treePath: '.',
  treeEntries: () => [],
  treeLoading: false,
  treeLoadingMore: false,
  treeError: null,
  treeNextCursor: null,
  selectedTreePath: null,
  selectedSlice: null,
  readingTreePath: null,
  registeringPath: null,
  syncedPaths: () => [],
})

const emit = defineEmits<{
  'load-more': [conversationId: string]
  'select-file': [conversationId: string, artifactId: string]
  'read-more': [conversationId: string, artifactId: string]
  'download-file': [artifactId: string, name: string]
  'delete-file': [conversationId: string, artifactId: string]
  'navigate-tree': [conversationId: string, path: string]
  'load-more-tree': [conversationId: string]
  'select-tree-file': [conversationId: string, path: string]
  'read-more-slice': [conversationId: string]
  'download-tree-file': [conversationId: string, path: string, name: string]
  'register-tree-file': [conversationId: string, path: string]
}>()

type FilesFilterTab = 'all' | 'artifacts' | 'workspace'
const activeTab = ref<FilesFilterTab>('artifacts')

watch(() => props.conversationId, () => {
  activeTab.value = 'artifacts'
})

watch(() => props.selectedArtifactId, (artifactId) => {
  if (artifactId && activeTab.value === 'workspace') {
    activeTab.value = 'artifacts'
  }
})

function switchTab(tab: FilesFilterTab): void {
  activeTab.value = tab
  if (tab === 'workspace' || tab === 'all') {
    emit('navigate-tree', props.conversationId, props.treePath || '.')
  }
}

const showArtifactsSection = computed(() => activeTab.value === 'all' || activeTab.value === 'artifacts')
const showWorkspaceSection = computed(() => activeTab.value === 'all' || activeTab.value === 'workspace')

const syncedPathSet = computed(() => new Set(props.syncedPaths))
// The artifact ids the conversation has are the panel's rows; the badge marks a
// tree row whose EXACT path is the workspace path of one of them. A basename
// match is not a link: two same-named files are two different files.
const registeredPaths = computed(() => new Set(Object.values(props.artifactPaths)))

function isSyncedUpload(entry: WorkspaceTreeEntry): boolean {
  return entry.type === 'file' && (entry.path.startsWith('uploads/') || syncedPathSet.value.has(entry.path))
}

function isRegisteredArtifact(entry: WorkspaceTreeEntry): boolean {
  return entry.type === 'file' && registeredPaths.value.has(entry.path)
}

const treeBreadcrumbs = computed(() => {
  if (!props.treePath || props.treePath === '.') return []
  const parts = props.treePath.split('/').filter(Boolean)
  return parts.map((segment, index) => ({
    label: segment,
    path: parts.slice(0, index + 1).join('/'),
  }))
})

const sliceRangeLabel = computed(() => {
  const slice = props.selectedSlice
  if (!slice) return ''
  if (slice.total_lines === 0) return 'Empty file'
  return `Lines ${slice.start_line}–${slice.end_line} of ${slice.total_lines}`
})

const fileCount = computed(() => props.workspace?.quota.committed_count ?? props.files.length)
const quotaLabel = computed(() => {
  if (!props.workspace) return ''
  return `${formatBytes(props.workspace.quota.committed_bytes)} of ${formatBytes(props.workspace.quota.max_bytes)} used`
})
const countQuotaLabel = computed(() => {
  if (!props.workspace) return ''
  return `${props.workspace.quota.committed_count} / ${props.workspace.quota.max_count} artifacts`
})
const fsUsageLabel = computed(() => {
  const bytes = props.workspace?.fs_bytes
  const files = props.workspace?.fs_files
  if (bytes === undefined || files === undefined) return ''
  return `${files} ${files === 1 ? 'file' : 'files'} · ${formatBytes(bytes)} on disk`
})
const workingEntriesLabel = computed(() => {
  const count = props.treeEntries.length
  return `${count} working ${count === 1 ? 'entry' : 'entries'}`
})
const selectedFile = computed(() =>
  props.files.find((file) => file.id === props.selectedArtifactId) ?? null,
)
const selectedDisplayContent = computed(() => {
  const content = props.selectedContent
  const file = selectedFile.value
  if (content === null || !file || !isJsonFile(file)) return content ?? ''

  try {
    return JSON.stringify(JSON.parse(content), null, 2)
  } catch {
    // A limited file read can end in the middle of a JSON document. Keep that
    // chunk readable as text until the rest of the file has been loaded.
    return content
  }
})

function formatBytes(value: number): string {
  if (value < 1024) return `${value} B`
  const units = ['KB', 'MB', 'GB']
  let amount = value / 1024
  let index = 0
  while (amount >= 1024 && index < units.length - 1) {
    amount /= 1024
    index += 1
  }
  return `${Number(amount.toFixed(1))} ${units[index]}`
}

function statusLabel(status: ArtifactSummary['status']): string {
  switch (status) {
    case 'ready': return 'Ready'
    case 'unavailable': return 'Unavailable'
    case 'deleting': return 'Deleting'
    case 'deleted': return 'Deleted'
    default: return 'Publishing'
  }
}

function canDelete(file: ArtifactSummary): boolean {
  return file.status === 'ready' || file.status === 'unavailable'
}

function requestDelete(file: ArtifactSummary): void {
  if (props.readOnly || !canDelete(file)) return
  emit('delete-file', props.conversationId, file.id)
}

function isJsonFile(file: ArtifactSummary): boolean {
  return file.name.toLowerCase().endsWith('.json') || file.media_type.toLowerCase().includes('json')
}
</script>

<template>
  <section
    class="flex min-h-0 flex-1 flex-col gap-3 overflow-hidden px-4 pb-4"
    data-testid="conversation-files"
  >
    <div class="flex shrink-0 flex-col gap-2 border-b border-border pt-2 pb-2.5">
      <div
        class="inline-flex w-fit items-center gap-1 rounded-md bg-muted p-1"
        role="tablist"
        aria-label="Conversation file views"
      >
        <button
          type="button"
          role="tab"
          data-testid="tab-all-files"
          :aria-selected="activeTab === 'all'"
          class="rounded px-2.5 py-1 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          :class="activeTab === 'all' ? 'bg-background text-foreground shadow-sm' : 'text-muted-foreground hover:text-foreground'"
          @click="switchTab('all')"
        >
          All
        </button>
        <button
          type="button"
          role="tab"
          data-testid="tab-saved-artifacts"
          :aria-selected="activeTab === 'artifacts'"
          class="rounded px-2.5 py-1 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          :class="activeTab === 'artifacts' ? 'bg-background text-foreground shadow-sm' : 'text-muted-foreground hover:text-foreground'"
          @click="switchTab('artifacts')"
        >
          Artifacts
        </button>
        <button
          type="button"
          role="tab"
          data-testid="tab-workspace-files"
          :aria-selected="activeTab === 'workspace'"
          class="rounded px-2.5 py-1 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          :class="activeTab === 'workspace' ? 'bg-background text-foreground shadow-sm' : 'text-muted-foreground hover:text-foreground'"
          @click="switchTab('workspace')"
        >
          Workspace
        </button>
      </div>

      <div
        class="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground"
        data-testid="conversation-files-quotas"
      >
        <span class="font-medium text-foreground">{{ fileCount }} {{ fileCount === 1 ? 'file' : 'files' }}</span>
        <span v-if="countQuotaLabel">{{ countQuotaLabel }}</span>
        <span v-if="quotaLabel" class="truncate">{{ quotaLabel }}</span>
        <span
          v-if="fsUsageLabel"
          class="truncate"
          data-testid="conversation-files-filesystem"
          title="Workspace filesystem usage"
        >{{ fsUsageLabel }}</span>
        <span v-if="showWorkspaceSection" class="ml-auto truncate">{{ workingEntriesLabel }}</span>
      </div>
    </div>

    <div
      v-if="showArtifactsSection"
      class="flex min-h-0 flex-col gap-2"
      :class="activeTab === 'all' ? 'shrink-0' : 'flex-1 overflow-hidden'"
    >
      <div v-if="activeTab === 'all'" class="flex shrink-0 items-center justify-between text-xs font-medium text-muted-foreground">
        <span>Registered artifacts</span>
      </div>
      <p v-if="error" class="shrink-0 text-xs text-destructive" role="alert">{{ error }}</p>
      <p v-if="workspace?.status === 'unavailable'" class="shrink-0 text-sm text-destructive" role="status">
        Workspace storage is unavailable.
      </p>
      <p v-else-if="workspace?.status === 'deleted'" class="shrink-0 text-sm text-muted-foreground" role="status">
        This conversation workspace has been purged.
      </p>
      <p v-else-if="loading && !workspace" class="shrink-0 py-2 text-sm text-muted-foreground" role="status">
        Loading conversation files…
      </p>
      <p v-else-if="workspace?.status === 'available' && files.length === 0" class="shrink-0 py-2 text-sm text-muted-foreground">
        No saved files in this conversation.
      </p>

      <ul v-if="files.length" data-testid="conversation-file-list" class="max-h-56 shrink-0 space-y-1 overflow-y-auto">
        <li
          v-for="file in files"
          :key="file.id"
          class="grid min-w-0 grid-cols-[minmax(0,1fr)_auto] items-center gap-x-2 gap-y-1 rounded-md border border-transparent px-2 py-2 hover:border-border hover:bg-muted/50"
          data-testid="conversation-file"
          :data-artifact-id="file.id"
        >
          <span class="col-span-2 min-w-0 break-words text-sm" :title="file.name">{{ file.name }}</span>
          <span
            v-if="artifactPaths[file.id]"
            class="col-span-2 min-w-0 break-words text-xs text-muted-foreground"
            data-testid="conversation-file-path"
            :title="`Workspace path ${artifactPaths[file.id]}`"
          >{{ artifactPaths[file.id] }}</span>
          <div class="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
            <span class="shrink-0 text-xs text-muted-foreground">{{ statusLabel(file.status) }}</span>
            <span class="shrink-0 text-xs text-muted-foreground">{{ formatBytes(file.size_bytes) }}</span>
          </div>
          <div class="flex shrink-0 items-center gap-1">
            <button
              v-if="file.status === 'ready'"
              type="button"
              class="inline-flex size-7 items-center justify-center rounded text-primary hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              :aria-label="selectedArtifactId === file.id ? `Close preview ${file.name}` : `Preview ${file.name}`"
              :title="selectedArtifactId === file.id ? `Close preview ${file.name}` : `Preview ${file.name}`"
              :aria-pressed="selectedArtifactId === file.id"
              @click="emit('select-file', conversationId, file.id)"
            >
              <Icon
                :name="readingArtifactId === file.id ? 'spinner' : selectedArtifactId === file.id ? 'times' : 'eye'"
                :class="{ 'animate-spin': readingArtifactId === file.id }"
              />
            </button>
            <button
              v-if="file.status === 'ready'"
              type="button"
              class="inline-flex size-7 items-center justify-center rounded text-primary hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              :aria-label="`Download ${file.name}`"
              :title="`Download ${file.name}`"
              @click="emit('download-file', file.id, file.name)"
            >
              <Icon name="download" />
            </button>
            <button
              v-if="canDelete(file) && !props.readOnly"
              type="button"
              class="inline-flex size-7 items-center justify-center rounded text-destructive hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              :aria-label="`Delete ${file.name}`"
              :title="`Delete ${file.name}`"
              :disabled="deletingArtifactId === file.id"
              @click="requestDelete(file)"
            >
              <Icon
                :name="deletingArtifactId === file.id ? 'spinner' : 'trash'"
                :class="{ 'animate-spin': deletingArtifactId === file.id }"
              />
            </button>
          </div>
        </li>
      </ul>

      <div
        v-if="selectedFile && selectedContent !== null"
        class="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden rounded-md border border-border bg-background p-3"
        data-testid="selected-file-content"
      >
        <div class="mb-2 flex min-w-0 shrink-0 flex-wrap items-baseline justify-between gap-2">
          <h3 class="min-w-0 flex-1 break-words text-sm font-medium">{{ selectedFile.name }}</h3>
          <span class="shrink-0 text-xs text-muted-foreground">{{ selectedFile.size_bytes }} bytes</span>
        </div>
        <pre class="min-h-0 flex-1 overflow-auto whitespace-pre-wrap break-words font-mono text-xs leading-5">{{ selectedDisplayContent }}</pre>
        <button
          v-if="selectedNextOffset !== null"
          type="button"
          class="mt-2 shrink-0 rounded px-2 py-1 text-xs text-primary hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          :disabled="readingArtifactId === selectedFile.id"
          data-testid="read-more-file"
          @click="emit('read-more', conversationId, selectedFile.id)"
        >
          {{ readingArtifactId === selectedFile.id ? 'Reading…' : 'Read next section' }}
        </button>
      </div>

      <button
        v-if="nextCursor"
        type="button"
        class="shrink-0 rounded px-2 py-1 text-xs text-primary hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        data-testid="load-more-files"
        :disabled="loadingMore"
        @click="emit('load-more', conversationId)"
      >
        {{ loadingMore ? 'Loading…' : 'Load more files' }}
      </button>
    </div>

    <div
      v-if="showWorkspaceSection"
      class="flex min-h-0 flex-1 flex-col gap-3 overflow-hidden"
      :class="{ 'border-t border-border pt-3': activeTab === 'all' }"
      data-testid="workspace-tree"
    >
      <div v-if="activeTab === 'all'" class="flex shrink-0 items-center justify-between text-xs font-medium text-muted-foreground">
        <span>Working files</span>
      </div>
      <div class="flex shrink-0 items-center justify-between gap-2 border-b border-border pb-2 text-xs">
        <nav aria-label="Workspace path" class="flex min-w-0 flex-wrap items-center gap-1">
          <button
            type="button"
            data-testid="workspace-root-crumb"
            class="rounded px-1.5 py-0.5 font-medium hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            :class="treePath === '.' ? 'text-foreground' : 'text-primary'"
            @click="emit('navigate-tree', conversationId, '.')"
          >
            Root
          </button>
          <template v-for="crumb in treeBreadcrumbs" :key="crumb.path">
            <span class="text-muted-foreground">/</span>
            <button
              type="button"
              class="max-w-32 truncate rounded px-1.5 py-0.5 hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              :class="crumb.path === treePath ? 'font-medium text-foreground' : 'text-primary'"
              :title="crumb.path"
              @click="emit('navigate-tree', conversationId, crumb.path)"
            >
              {{ crumb.label }}
            </button>
          </template>
        </nav>
        <button
          type="button"
          class="inline-flex size-7 shrink-0 items-center justify-center rounded text-muted-foreground hover:bg-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          aria-label="Refresh workspace files"
          title="Refresh workspace files"
          :disabled="treeLoading"
          @click="emit('navigate-tree', conversationId, treePath || '.')"
        >
          <Icon name="refresh" :class="{ 'animate-spin': treeLoading }" />
        </button>
      </div>

      <p v-if="treeError" class="shrink-0 text-xs text-destructive" role="alert">{{ treeError }}</p>
      <p v-else-if="treeLoading && treeEntries.length === 0" class="shrink-0 py-2 text-sm text-muted-foreground" role="status">
        Loading workspace files…
      </p>
      <p v-else-if="treeEntries.length === 0" class="shrink-0 py-2 text-sm text-muted-foreground">
        No files in this directory.
      </p>

      <ul v-if="treeEntries.length" data-testid="workspace-tree-list" class="max-h-56 shrink-0 space-y-1 overflow-y-auto">
        <li
          v-for="entry in treeEntries"
          :key="entry.path"
          data-testid="workspace-tree-entry"
          :data-entry-path="entry.path"
          :data-entry-type="entry.type"
          class="rounded-md border border-transparent hover:border-border hover:bg-muted/50"
        >
          <button
            v-if="entry.type === 'dir'"
            type="button"
            class="flex w-full min-w-0 items-center gap-2 px-2 py-2 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            :aria-label="`Open directory ${entry.name}`"
            @click="emit('navigate-tree', conversationId, entry.path)"
          >
            <Icon name="folder-open" class="text-primary" />
            <span class="min-w-0 flex-1 break-words text-sm font-medium">{{ entry.name }}</span>
            <Icon name="chevron-right" class="text-muted-foreground" />
          </button>
          <div v-else class="grid min-w-0 grid-cols-[minmax(0,1fr)_auto] items-center gap-x-2 gap-y-1 px-2 py-2">
            <div class="col-span-2 flex min-w-0 flex-wrap items-center gap-1.5">
              <span class="min-w-0 break-words text-sm" :title="entry.path">{{ entry.name }}</span>
              <span
                v-if="isSyncedUpload(entry)"
                data-testid="workspace-entry-synced-badge"
                class="shrink-0 rounded bg-muted px-1.5 py-0.5 text-[10px] font-medium text-muted-foreground"
              >
                Synced upload
              </span>
              <span
                v-if="isRegisteredArtifact(entry)"
                data-testid="workspace-entry-artifact-badge"
                class="shrink-0 rounded bg-primary/10 px-1.5 py-0.5 text-[10px] font-medium text-primary"
              >
                Artifact
              </span>
            </div>
            <span class="shrink-0 text-xs text-muted-foreground">{{ formatBytes(entry.size) }}</span>
            <div class="flex shrink-0 items-center gap-1">
              <button
                v-if="entry.type === 'file'"
                type="button"
                data-testid="register-workspace-file-button"
                class="inline-flex h-7 items-center gap-1 rounded px-2 text-xs font-medium text-primary hover:bg-muted disabled:pointer-events-none disabled:opacity-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                :aria-label="registeringPath === entry.path ? `Registering ${entry.name}` : `Register ${entry.name} as artifact`"
                :title="registeringPath === entry.path ? `Registering ${entry.name}` : 'Register as Artifact'"
                :disabled="props.readOnly || registeringPath === entry.path"
                @click="emit('register-tree-file', conversationId, entry.path)"
              >
                <Icon
                  :name="registeringPath === entry.path ? 'spinner' : 'plus'"
                  :class="{ 'animate-spin': registeringPath === entry.path }"
                />
                <span>{{ registeringPath === entry.path ? 'Registering…' : 'Register as Artifact' }}</span>
              </button>
              <button
                v-if="entry.type === 'file'"
                type="button"
                class="inline-flex size-7 items-center justify-center rounded text-primary hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                :aria-label="selectedTreePath === entry.path ? `Close preview ${entry.name}` : `Preview ${entry.name}`"
                :title="selectedTreePath === entry.path ? `Close preview ${entry.name}` : `Preview ${entry.name}`"
                :aria-pressed="selectedTreePath === entry.path"
                @click="emit('select-tree-file', conversationId, entry.path)"
              >
                <Icon
                  :name="readingTreePath === entry.path ? 'spinner' : selectedTreePath === entry.path ? 'times' : 'eye'"
                  :class="{ 'animate-spin': readingTreePath === entry.path }"
                />
              </button>
              <button
                v-if="entry.type === 'file'"
                type="button"
                class="inline-flex size-7 items-center justify-center rounded text-primary hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                :aria-label="`Download ${entry.name}`"
                :title="`Download ${entry.name}`"
                @click="emit('download-tree-file', conversationId, entry.path, entry.name)"
              >
                <Icon name="download" />
              </button>
            </div>
          </div>
        </li>
      </ul>

      <div
        v-if="selectedTreePath && selectedSlice && selectedSlice.path === selectedTreePath"
        class="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden rounded-md border border-border bg-background p-3"
        data-testid="workspace-file-preview"
      >
        <div class="mb-2 flex min-w-0 shrink-0 flex-wrap items-baseline justify-between gap-2">
          <h3 class="min-w-0 flex-1 break-words text-sm font-medium">{{ selectedSlice.path }}</h3>
          <span class="shrink-0 text-xs text-muted-foreground">{{ sliceRangeLabel }}</span>
        </div>
        <pre v-if="selectedSlice.total_lines > 0" class="min-h-0 flex-1 overflow-auto whitespace-pre-wrap break-words font-mono text-xs leading-5">{{ selectedSlice.content }}</pre>
        <p v-else class="text-xs text-muted-foreground">This file has no lines.</p>
        <button
          v-if="selectedSlice.truncated"
          type="button"
          class="mt-2 shrink-0 rounded px-2 py-1 text-xs text-primary hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          :disabled="readingTreePath === selectedSlice.path"
          data-testid="read-more-slice"
          @click="emit('read-more-slice', conversationId)"
        >
          {{ readingTreePath === selectedSlice.path ? 'Reading…' : 'Load next lines' }}
        </button>
      </div>

      <button
        v-if="treeNextCursor"
        type="button"
        class="shrink-0 rounded px-2 py-1 text-xs text-primary hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        data-testid="load-more-tree"
        :disabled="treeLoadingMore"
        @click="emit('load-more-tree', conversationId)"
      >
        {{ treeLoadingMore ? 'Loading…' : 'Load more entries' }}
      </button>
    </div>
  </section>
</template>
