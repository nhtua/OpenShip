import { defineStore } from 'pinia'
import { ref } from 'vue'
import { lifecycleConflictCode } from '@/lib/lifecycleErrors'
import { classifyUpload, sha256Digest } from '@/lib/uploadFiles'
import { artifactsApi, workspaceApi } from '@/services/api'
import { useChatStore } from '@/stores/chat'
import type {
  ArtifactSummary,
  ConversationWorkspaceSummary,
  WorkspaceFileRead,
  WorkspaceFileSlice,
  WorkspaceTreeEntry,
} from '@/types'

export const useArtifactsStore = defineStore('artifacts', () => {
  const byConversation = ref<Map<string, ArtifactSummary[]>>(new Map())
  const workspaceByConversation = ref<Map<string, ConversationWorkspaceSummary>>(new Map())
  const nextCursor = ref<Map<string, string | null>>(new Map())
  const selectedByConversation = ref<Map<string, string | null>>(new Map())
  const contentByArtifact = ref<Map<string, WorkspaceFileRead>>(new Map())
  const loadingConversation = ref<string | null>(null)
  const loadingMoreConversation = ref<string | null>(null)
  const readingArtifactId = ref<string | null>(null)
  const deletingArtifactId = ref<string | null>(null)
  const error = ref<string | null>(null)
  const treePathByConversation = ref<Map<string, string>>(new Map())
  const treeEntriesByConversation = ref<Map<string, WorkspaceTreeEntry[]>>(new Map())
  const treeNextCursorByConversation = ref<Map<string, string | null>>(new Map())
  const selectedTreePathByConversation = ref<Map<string, string | null>>(new Map())
  const sliceByConversation = ref<Map<string, WorkspaceFileSlice>>(new Map())
  const loadingTreeConversation = ref<string | null>(null)
  const loadingMoreTreeConversation = ref<string | null>(null)
  const readingTreePath = ref<string | null>(null)
  const registeringPath = ref<string | null>(null)
  const syncedPathsByConversation = ref<Map<string, Set<string>>>(new Map())
  const treeError = ref<string | null>(null)
  let requestGeneration = 0
  let readGeneration = 0
  let treeRequestGeneration = 0
  let treeReadGeneration = 0
  const MAX_CONCURRENT_UPLOADS = 2
  const uploadActiveCount = new Map<string, number>()
  const uploadWaiters = new Map<string, Array<() => void>>()

  async function acquireUploadSlot(conversationId: string): Promise<void> {
    const active = uploadActiveCount.get(conversationId) ?? 0
    if (active < MAX_CONCURRENT_UPLOADS) {
      uploadActiveCount.set(conversationId, active + 1)
      return
    }
    await new Promise<void>((resolve) => {
      const queue = uploadWaiters.get(conversationId) ?? []
      queue.push(resolve)
      uploadWaiters.set(conversationId, queue)
    })
  }

  function releaseUploadSlot(conversationId: string): void {
    const queue = uploadWaiters.get(conversationId)
    const next = queue?.shift()
    if (next) {
      if (!queue?.length) uploadWaiters.delete(conversationId)
      next()
      return
    }
    const active = uploadActiveCount.get(conversationId) ?? 0
    if (active <= 1) uploadActiveCount.delete(conversationId)
    else uploadActiveCount.set(conversationId, active - 1)
  }

  function uploadErrorMessage(err: unknown): string {
    const detail = err as {
      response?: {
        status?: number
        data?: {
          detail?: string | { error?: { code?: string; message?: string } }
          error?: { code?: string; message?: string }
        }
      }
    }
    const status = detail.response?.status
    const body = detail.response?.data
    const nested = typeof body?.detail === 'object' ? body.detail.error : undefined
    const code = nested?.code ?? body?.error?.code
    if (code === 'artifact_too_large' || (status === 413 && code !== 'artifact_quota_exceeded')) {
      return 'File exceeds the 8 MiB upload limit.'
    }
    if (code === 'artifact_quota_exceeded') {
      return 'Artifact storage quota is full for this conversation or project.'
    }
    if (code === 'unsupported_artifact_type' || status === 415) {
      return 'Only plain text and JSON files can be uploaded.'
    }
    if (code === 'conversation_archived' || code === 'project_archived' || status === 409) {
      return code === 'conversation_archived' || code === 'project_archived'
        ? 'Cannot upload files to an archived conversation or project.'
        : requestMessage(err, 'Upload conflicted with an existing request.')
    }
    if (code === 'artifact_storage_unavailable' || status === 503) {
      return 'Artifact storage is temporarily unavailable.'
    }
    if (code === 'too_many_incomplete_uploads' || status === 429) {
      return 'Too many uploads are already in progress. Please retry.'
    }
    return requestMessage(err, 'Failed to upload file.')
  }

  function triggerBlobDownload(blob: Blob, filename: string): void {
    const objectUrl = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = objectUrl
    link.download = filename
    link.rel = 'noopener'
    link.click()
    setTimeout(() => URL.revokeObjectURL(objectUrl), 0)
  }

  function requestMessage(err: unknown, fallback: string): string {
    const detail = err as {
      response?: {
        data?: {
          detail?: string | { error?: { code?: string; message?: string } }
          error?: { code?: string; message?: string }
        }
      }
    }
    const body = detail.response?.data
    const nested = typeof body?.detail === 'object' ? body.detail.error : undefined
    const code = nested?.code ?? body?.error?.code
    if (code === 'artifact_is_pinned') {
      return 'This file is in use by an active operation and cannot be deleted.'
    }
    return (
      nested?.message ??
      body?.error?.message ??
      (typeof body?.detail === 'string' ? body.detail : null) ??
      fallback
    )
  }

  async function loadConversation(conversationId: string, cursor?: string): Promise<void> {
    const generation = ++requestGeneration
    readGeneration += 1
    readingArtifactId.value = null
    if (cursor) loadingMoreConversation.value = conversationId
    else loadingConversation.value = conversationId
    error.value = null
    try {
      const response = await workspaceApi.get(conversationId, { limit: 50, cursor })
      if (generation !== requestGeneration) return
      const { workspace, files } = response.data
      if (!workspace || !files) throw new Error('workspace response was incomplete')
      workspaceByConversation.value.set(conversationId, workspace)
      const previous = cursor ? (byConversation.value.get(conversationId) ?? []) : []
      const seen = new Set(previous.map((item) => item.id))
      byConversation.value.set(
        conversationId,
        [...previous, ...files.items.filter((item) => !seen.has(item.id))],
      )
      nextCursor.value.set(conversationId, files.next_cursor)
    } catch (err) {
      if (generation !== requestGeneration) return
      error.value = requestMessage(err, 'Failed to load conversation files')
    } finally {
      if (generation === requestGeneration) {
        if (cursor) loadingMoreConversation.value = null
        else loadingConversation.value = null
      }
    }
  }

  async function loadMore(conversationId: string): Promise<void> {
    const cursor = nextCursor.value.get(conversationId)
    if (cursor) await loadConversation(conversationId, cursor)
  }

  async function selectFile(
    conversationId: string,
    artifactId: string,
    options: { toggle?: boolean } = {},
  ): Promise<void> {
    const toggle = options.toggle ?? true
    let artifact = byConversation.value.get(conversationId)?.find((item) => item.id === artifactId)
    if (!artifact && !byConversation.value.has(conversationId)) {
      await loadConversation(conversationId)
      artifact = byConversation.value.get(conversationId)?.find((item) => item.id === artifactId)
    }
    if (!artifact || artifact.conversation_id !== conversationId || artifact.status !== 'ready') return
    if (selectedByConversation.value.get(conversationId) === artifactId) {
      if (toggle) {
        selectedByConversation.value.set(conversationId, null)
        readGeneration += 1
        readingArtifactId.value = null
        return
      }
      if (contentByArtifact.value.has(artifactId)) return
    }
    selectedByConversation.value.set(conversationId, artifactId)
    if (contentByArtifact.value.has(artifactId)) return

    const generation = ++readGeneration
    const listGeneration = requestGeneration
    readingArtifactId.value = artifactId
    error.value = null
    try {
      const response = await workspaceApi.readFile(conversationId, artifactId, { max_bytes: 16 * 1024 })
      if (
        generation !== readGeneration ||
        listGeneration !== requestGeneration ||
        selectedByConversation.value.get(conversationId) !== artifactId
      ) return
      if (response.data.artifact_id !== artifactId || response.data.sha256 !== artifact.sha256) {
        throw new Error('workspace file identity changed')
      }
      contentByArtifact.value.set(artifactId, response.data)
    } catch (err) {
      if (generation === readGeneration) {
        error.value = requestMessage(err, 'The selected file could not be read.')
      }
    } finally {
      if (generation === readGeneration) readingArtifactId.value = null
    }
  }

  async function readMore(conversationId: string, artifactId: string): Promise<void> {
    const current = contentByArtifact.value.get(artifactId)
    if (!current || current.next_offset === null) return
    const artifact = byConversation.value.get(conversationId)?.find((item) => item.id === artifactId)
    if (!artifact || artifact.conversation_id !== conversationId || artifact.sha256 !== current.sha256) return
    const generation = ++readGeneration
    const listGeneration = requestGeneration
    readingArtifactId.value = artifactId
    error.value = null
    try {
      const response = await workspaceApi.readFile(conversationId, artifactId, {
        offset: current.next_offset,
        max_bytes: 16 * 1024,
      })
      if (
        generation !== readGeneration ||
        listGeneration !== requestGeneration ||
        selectedByConversation.value.get(conversationId) !== artifactId
      ) return
      if (response.data.artifact_id !== artifactId || response.data.sha256 !== current.sha256) {
        throw new Error('workspace file identity changed')
      }
      contentByArtifact.value.set(artifactId, {
        ...response.data,
        content: current.content + response.data.content,
      })
    } catch (err) {
      if (generation === readGeneration) error.value = requestMessage(err, 'The selected file could not be read.')
    } finally {
      if (generation === readGeneration) readingArtifactId.value = null
    }
  }

  async function download(artifactId: string, name: string): Promise<void> {
    const generation = requestGeneration
    error.value = null
    try {
      const response = await artifactsApi.download(artifactId)
      if (generation !== requestGeneration) return
      triggerBlobDownload(response.data, name)
    } catch (err) {
      if (generation === requestGeneration) {
        error.value = requestMessage(err, 'The retained artifact could not be downloaded.')
      }
    }
  }

  async function deleteArtifact(conversationId: string, artifactId: string): Promise<void> {
    const artifact = byConversation.value.get(conversationId)?.find((item) => item.id === artifactId)
    if (!artifact || artifact.conversation_id !== conversationId || !['ready', 'unavailable'].includes(artifact.status)) return
    const generation = requestGeneration
    deletingArtifactId.value = artifactId
    error.value = null
    try {
      await artifactsApi.delete(artifactId)
      if (generation !== requestGeneration) return
      selectedByConversation.value.set(
        conversationId,
        selectedByConversation.value.get(conversationId) === artifactId
          ? null
          : selectedByConversation.value.get(conversationId) ?? null,
      )
      contentByArtifact.value.delete(artifactId)
      deletingArtifactId.value = null
      await loadConversation(conversationId)
    } catch (err) {
      if (generation === requestGeneration) {
        error.value = requestMessage(err, 'The retained file could not be deleted.')
        if (lifecycleConflictCode(err)) {
          await useChatStore().refreshLifecycleAfterConflict(conversationId)
        }
      }
    } finally {
      if (deletingArtifactId.value === artifactId) deletingArtifactId.value = null
    }
  }

  async function uploadFile(
    conversationId: string,
    file: File,
    idempotencyKey: string,
  ): Promise<ArtifactSummary> {
    const mediaType = classifyUpload(file)
    if (!mediaType) {
      throw new Error('Only plain text and JSON files can be uploaded.')
    }
    const bytes = await file.arrayBuffer()
    const digest = await sha256Digest(bytes)
    await acquireUploadSlot(conversationId)
    try {
      const response = await artifactsApi.upload(conversationId, bytes, {
        mediaType,
        digest,
        idempotencyKey,
        name: file.name,
      })
      const created = response.data
      const existing = byConversation.value.get(conversationId) ?? []
      const withoutDup = existing.filter((item) => item.id !== created.id)
      byConversation.value.set(conversationId, [created, ...withoutDup])
      return created
    } catch (err) {
      if (lifecycleConflictCode(err)) {
        await useChatStore().refreshLifecycleAfterConflict(conversationId)
      }
      throw new Error(uploadErrorMessage(err))
    } finally {
      releaseUploadSlot(conversationId)
    }
  }

  async function loadTree(conversationId: string, path = '.', cursor?: string): Promise<void> {
    const generation = ++treeRequestGeneration
    if (!cursor) {
      treeReadGeneration += 1
      readingTreePath.value = null
      if (treePathByConversation.value.get(conversationId) !== path) {
        selectedTreePathByConversation.value.set(conversationId, null)
        sliceByConversation.value.delete(conversationId)
      }
      treePathByConversation.value.set(conversationId, path)
      loadingTreeConversation.value = conversationId
    } else {
      loadingMoreTreeConversation.value = conversationId
    }
    treeError.value = null
    try {
      const response = await workspaceApi.getTree(conversationId, {
        path,
        depth: 1,
        limit: 100,
        cursor,
      })
      if (generation !== treeRequestGeneration) return
      const page = response.data
      treePathByConversation.value.set(conversationId, page.path)
      const previous = cursor ? (treeEntriesByConversation.value.get(conversationId) ?? []) : []
      const seen = new Set(previous.map((item) => item.path))
      treeEntriesByConversation.value.set(
        conversationId,
        [...previous, ...page.entries.filter((item) => !seen.has(item.path))],
      )
      for (const entry of page.entries) {
        if (entry.type === 'file' && entry.path.startsWith('uploads/')) {
          recordSyncedPath(conversationId, entry.path)
        }
      }
      treeNextCursorByConversation.value.set(conversationId, page.next_cursor)
    } catch (err) {
      if (generation !== treeRequestGeneration) return
      treeError.value = requestMessage(err, 'Failed to load workspace files')
    } finally {
      if (generation === treeRequestGeneration) {
        if (cursor) loadingMoreTreeConversation.value = null
        else loadingTreeConversation.value = null
      }
    }
  }

  async function loadMoreTree(conversationId: string): Promise<void> {
    const cursor = treeNextCursorByConversation.value.get(conversationId)
    if (!cursor) return
    const path = treePathByConversation.value.get(conversationId) ?? '.'
    await loadTree(conversationId, path, cursor)
  }

  async function selectTreeFile(conversationId: string, filePath: string): Promise<void> {
    const entry = treeEntriesByConversation.value.get(conversationId)?.find((item) => item.path === filePath)
    if (!entry || entry.type !== 'file') return
    if (selectedTreePathByConversation.value.get(conversationId) === filePath) {
      selectedTreePathByConversation.value.set(conversationId, null)
      sliceByConversation.value.delete(conversationId)
      treeReadGeneration += 1
      readingTreePath.value = null
      return
    }
    selectedTreePathByConversation.value.set(conversationId, filePath)
    sliceByConversation.value.delete(conversationId)
    const generation = ++treeReadGeneration
    const listGeneration = treeRequestGeneration
    readingTreePath.value = filePath
    treeError.value = null
    try {
      const response = await workspaceApi.readSlice(conversationId, {
        path: filePath,
        start_line: 1,
        max_lines: 200,
        max_bytes: 12 * 1024,
      })
      if (
        generation !== treeReadGeneration ||
        listGeneration !== treeRequestGeneration ||
        selectedTreePathByConversation.value.get(conversationId) !== filePath
      ) return
      sliceByConversation.value.set(conversationId, response.data)
    } catch (err) {
      if (generation === treeReadGeneration) {
        treeError.value = requestMessage(err, 'The selected workspace file could not be read.')
      }
    } finally {
      if (generation === treeReadGeneration) readingTreePath.value = null
    }
  }

  async function readMoreSlice(conversationId: string): Promise<void> {
    const current = sliceByConversation.value.get(conversationId)
    const selectedPath = selectedTreePathByConversation.value.get(conversationId)
    if (!current || !selectedPath || !current.truncated || current.path !== selectedPath || current.end_line < 1) {
      return
    }
    const generation = ++treeReadGeneration
    const listGeneration = treeRequestGeneration
    readingTreePath.value = selectedPath
    treeError.value = null
    try {
      const response = await workspaceApi.readSlice(conversationId, {
        path: selectedPath,
        start_line: current.end_line + 1,
        max_lines: 200,
        max_bytes: 12 * 1024,
      })
      if (
        generation !== treeReadGeneration ||
        listGeneration !== treeRequestGeneration ||
        selectedTreePathByConversation.value.get(conversationId) !== selectedPath
      ) return
      if (response.data.sha256 !== current.sha256) {
        throw new Error('workspace file identity changed')
      }
      sliceByConversation.value.set(conversationId, {
        ...response.data,
        start_line: current.start_line,
        content: current.content && response.data.content
          ? `${current.content}\n${response.data.content}`
          : current.content + response.data.content,
      })
    } catch (err) {
      if (generation === treeReadGeneration) {
        treeError.value = requestMessage(err, 'The selected workspace file could not be read.')
      }
    } finally {
      if (generation === treeReadGeneration) readingTreePath.value = null
    }
  }

  async function downloadTreeFile(conversationId: string, filePath: string, name?: string): Promise<void> {
    const generation = treeRequestGeneration
    treeError.value = null
    try {
      const response = await workspaceApi.downloadPath(conversationId, filePath)
      if (generation !== treeRequestGeneration) return
      const filename = name ?? (filePath.split('/').pop() || 'download')
      triggerBlobDownload(response.data, filename)
    } catch (err) {
      if (generation === treeRequestGeneration) {
        treeError.value = requestMessage(err, 'The workspace file could not be downloaded.')
      }
    }
  }

  function recordSyncedPath(conversationId: string, workspacePath: string): void {
    if (!conversationId || !workspacePath) return
    const existing = syncedPathsByConversation.value.get(conversationId)
    if (existing?.has(workspacePath)) return
    const next = new Set(existing ?? [])
    next.add(workspacePath)
    syncedPathsByConversation.value.set(conversationId, next)
  }

  async function registerWorkspaceFile(
    conversationId: string,
    filePath: string,
    options: {
      name?: string
      display_name?: string
      media_type?: string
      idempotency_key?: string
    } = {},
  ): Promise<ArtifactSummary | null> {
    if (!conversationId || !filePath) return null
    const generation = requestGeneration
    registeringPath.value = filePath
    treeError.value = null
    error.value = null
    try {
      const response = await workspaceApi.registerArtifact(conversationId, {
        path: filePath,
        ...options,
      })
      if (generation !== requestGeneration) return null
      const created = response.data
      const existing = byConversation.value.get(conversationId) ?? []
      const withoutDup = existing.filter((item) => item.id !== created.id)
      byConversation.value.set(conversationId, [created, ...withoutDup])

      try {
        const wsResponse = await workspaceApi.get(conversationId, { limit: 50 })
        if (
          generation === requestGeneration &&
          wsResponse?.data?.workspace &&
          wsResponse?.data?.files
        ) {
          workspaceByConversation.value.set(conversationId, wsResponse.data.workspace)
          const seen = new Set<string>([created.id])
          byConversation.value.set(conversationId, [
            created,
            ...wsResponse.data.files.items.filter((item) => !seen.has(item.id)),
          ])
          nextCursor.value.set(conversationId, wsResponse.data.files.next_cursor)
        }
      } catch {
        // Keep the registered ArtifactSummary even if the quota refresh fails.
      }
      return created
    } catch (err) {
      if (generation === requestGeneration) {
        treeError.value = requestMessage(
          err,
          'The workspace file could not be registered as an artifact.',
        )
        if (lifecycleConflictCode(err)) {
          await useChatStore().refreshLifecycleAfterConflict(conversationId)
        }
      }
      return null
    } finally {
      if (registeringPath.value === filePath) registeringPath.value = null
    }
  }

  function clear(): void {
    requestGeneration += 1
    readGeneration += 1
    treeRequestGeneration += 1
    treeReadGeneration += 1
    byConversation.value.clear()
    workspaceByConversation.value.clear()
    nextCursor.value.clear()
    selectedByConversation.value.clear()
    contentByArtifact.value.clear()
    loadingConversation.value = null
    loadingMoreConversation.value = null
    readingArtifactId.value = null
    deletingArtifactId.value = null
    error.value = null
    treePathByConversation.value.clear()
    treeEntriesByConversation.value.clear()
    treeNextCursorByConversation.value.clear()
    selectedTreePathByConversation.value.clear()
    sliceByConversation.value.clear()
    loadingTreeConversation.value = null
    loadingMoreTreeConversation.value = null
    readingTreePath.value = null
    registeringPath.value = null
    syncedPathsByConversation.value.clear()
    treeError.value = null
  }

  return {
    byConversation,
    workspaceByConversation,
    nextCursor,
    selectedByConversation,
    contentByArtifact,
    loadingConversation,
    loadingMoreConversation,
    readingArtifactId,
    deletingArtifactId,
    error,
    treePathByConversation,
    treeEntriesByConversation,
    treeNextCursorByConversation,
    selectedTreePathByConversation,
    sliceByConversation,
    loadingTreeConversation,
    loadingMoreTreeConversation,
    readingTreePath,
    registeringPath,
    syncedPathsByConversation,
    treeError,
    loadConversation,
    loadMore,
    selectFile,
    readMore,
    download,
    uploadFile,
    deleteArtifact,
    loadTree,
    loadMoreTree,
    selectTreeFile,
    readMoreSlice,
    downloadTreeFile,
    recordSyncedPath,
    registerWorkspaceFile,
    clear,
  }
})
