<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { Badge, Button, Icon } from '@/components/ui'
import { useOperationDuration } from '@/lib/operationDuration'
import type { ArtifactSummary, ResumeChatPythonRequest, Run, ToolOperationSummary } from '@/types'
import { artifactsApi, runsApi } from '@/services/api'

const props = withDefaults(defineProps<{
  operation: ToolOperationSummary
  canResume?: boolean
}>(), { canResume: false })
const emit = defineEmits<{
  download: [artifactId: string, name: string]
  cancel: [runId: string]
  resumed: [run: Run]
  'layout-change': []
}>()

const expanded = ref(false)
const expandedFiles = ref<Set<string>>(new Set())
const { durationText } = useOperationDuration(() => props.operation)

const isActive = computed(() =>
  ['admitted', 'dispatching', 'running'].includes(props.operation.status),
)
const isSettled = computed(() =>
  ['succeeded', 'failed', 'cancelled', 'interrupted'].includes(props.operation.status),
)
const statusLabel = computed(() => {
  switch (props.operation.status) {
    case 'admitted': return 'Queued'
    case 'dispatching':
    case 'running': return 'Running'
    case 'succeeded': return 'Completed'
    case 'failed': return 'Failed'
    case 'cancelled': return 'Cancelled'
    default: return 'Interrupted'
  }
})
const statusVariant = computed(() => {
  if (['failed', 'interrupted'].includes(props.operation.status)) return 'destructive'
  if (props.operation.status === 'cancelled') return 'secondary'
  return props.operation.status === 'succeeded' ? 'default' : 'outline'
})
const canCancel = computed(() => isActive.value)

// Only the summary's own committed output references own a presentation: the
// model's own words (stdout, and any URL inside them) stay plain text, and a
// reference that is not part of this operation never becomes a fetch target.
const outputArtifacts = computed(() => {
  const outputs = props.operation.result?.outputs
  const byId = new Map(props.operation.artifacts.map((item) => [item.id, item]))
  const owned: ArtifactSummary[] = []
  const seen = new Set<string>()
  for (const item of Object.values(outputs ?? {})) {
    const artifact = byId.get(item.id)
    if (
      !artifact
      || artifact.status !== 'ready'
      || artifact.sha256 !== item.sha256
      || artifact.size_bytes !== item.size_bytes
      || artifact.media_type !== item.media_type
      || seen.has(item.id)
    ) continue
    seen.add(item.id)
    owned.push(artifact)
  }
  return owned
})
const MAX_TEXT_PREVIEW_BYTES = 64 * 1024
const MAX_TEXT_PREVIEW_CHARS = 16 * 1024

function isImagePreviewable(mediaType: string): boolean {
  return mediaType === 'image/png' || mediaType === 'image/jpeg'
}

function isTextPreviewable(mediaType: string, sizeBytes: number): boolean {
  return (
    sizeBytes <= MAX_TEXT_PREVIEW_BYTES
    && (mediaType.startsWith('text/') || mediaType === 'application/json')
  )
}

function isFilePreviewable(artifact: ArtifactSummary): boolean {
  return isImagePreviewable(artifact.media_type) || isTextPreviewable(artifact.media_type, artifact.size_bytes)
}

const visibleOutputArtifacts = computed(() =>
  props.operation.status === 'succeeded' ? outputArtifacts.value : [],
)
const stdoutText = computed(() =>
  isSettled.value ? props.operation.result?.stdout ?? '' : '',
)
const errorOutputText = computed(() => {
  if (!isSettled.value) return ''
  const result = props.operation.result
  const trace = result?.diagnostic_excerpt?.trim() || result?.stderr?.trim()
  if (trace) return trace
  if (result?.findings?.length) return result.findings.join('\n')
  if (['failed', 'interrupted'].includes(props.operation.status)) {
    return props.operation.error?.message ?? ''
  }
  return ''
})
const showAlertSummary = computed(() =>
  Boolean(props.operation.error && props.operation.error.message !== errorOutputText.value),
)
const MAX_PREVIEW_CHARS = 60
const SANDBOX_PROFILE_LABELS: Record<string, string> = {
  'logs-data': 'Logs and data',
  'iac-validation': 'IaC validation',
  'devops-shell': 'DevOps shell',
  standard: 'Standard',
}

function clipPreview(value: string): string {
  return value.length > MAX_PREVIEW_CHARS ? `${value.slice(0, MAX_PREVIEW_CHARS - 1)}…` : value
}

const profileLabel = computed(() => {
  const id = props.operation.profile_id
  if (!id) return ''
  return SANDBOX_PROFILE_LABELS[id] ?? id
})
const stepSummary = computed(() => {
  const names = outputArtifacts.value.map((artifact) => artifact.name)
  const raw = names.length
    ? names.join(', ')
    : (props.operation.status === 'failed' && props.operation.error?.message)
      ? props.operation.error.message
      : (props.operation.query || 'Python step')
  return clipPreview(raw)
})
const toggleLabel = computed(() =>
  `${expanded.value ? 'Hide' : 'Show'} details for Python execution`,
)

// Task 17A's report lane on the wire (`ToolOperationSummary.python_report`,
// set by execution/reads.py:194). A FAILED report is EVIDENCE, never a
// deliverable (17B-D6/P2): its status and error words explain, its links stay
// display TEXT, and no download affordance reaches them while `verified` is
// false. Only a verified report's links get the normal artifact affordance;
// the legacy output/download gate above stays exactly as it is today.
const report = computed(() => props.operation.python_report ?? null)
const reportLinkWords = computed(() => {
  const lane = report.value
  return lane ? [...lane.source_links, ...lane.report_links] : [] as string[]
})
const reportDownloadLinks = computed(() => {
  const lane = report.value
  return lane && lane.verified ? lane.report_links : [] as string[]
})
// 19D (P15 parity): the maintained lane is PythonReportSummaryV2
// (execution/projections.py:230), which carries the exit WORD and its
// completion CERTAINTY together — the projection's own validator refuses
// them disagreeing. The card renders ONLY what the envelope observed: a lane
// whose bytes never decoded an exit states NO exit word at all (never an
// invented `exit 0`), and the schema-1 shape carries neither field.
const exitWord = computed(() => {
  const lane = report.value
  if (!lane || lane.schema_version !== 2 || lane.exit_code === undefined || lane.exit_code === null) return null
  return `exit ${lane.exit_code}`
})
const completionWord = computed(() => {
  const lane = report.value
  if (!lane || lane.schema_version !== 2 || lane.completion_observed === undefined) return null
  return lane.completion_observed
    ? 'completion observed'
    : 'completion not observed'
})

const previewUrls = ref<Map<string, string>>(new Map())
const textPreviews = ref<Map<string, string>>(new Map())
let previewGeneration = 0

function isFileExpanded(artifactId: string): boolean {
  return expandedFiles.value.has(artifactId)
}

function revokePreviewUrls(): void {
  previewGeneration += 1
  const urls = [...previewUrls.value.values()]
  previewUrls.value = new Map()
  textPreviews.value = new Map()
  urls.forEach((url) => URL.revokeObjectURL(url))
}

async function loadArtifactPreview(artifact: ArtifactSummary): Promise<void> {
  if (!isFilePreviewable(artifact)) return
  if (previewUrls.value.has(artifact.id) || textPreviews.value.has(artifact.id)) return
  const generation = previewGeneration
  const operationId = props.operation.id
  try {
    const response = await artifactsApi.download(artifact.id)
    // Late bytes for an operation or conversation that moved on are never attached.
    if (generation !== previewGeneration || props.operation.id !== operationId) return
    if (isImagePreviewable(artifact.media_type)) {
      const urls = new Map(previewUrls.value)
      urls.set(artifact.id, URL.createObjectURL(response.data))
      previewUrls.value = urls
      return
    }
    const raw = typeof response.data === 'string'
      ? response.data
      : await (response.data as Blob).text()
    if (generation !== previewGeneration || props.operation.id !== operationId) return
    const content = raw.length > MAX_TEXT_PREVIEW_CHARS
      ? `${raw.slice(0, MAX_TEXT_PREVIEW_CHARS)}\n… (truncated)`
      : raw
    const texts = new Map(textPreviews.value)
    texts.set(artifact.id, content)
    textPreviews.value = texts
  } catch {
    // Download button remains available if preview fetch fails.
  }
}

function toggleExpanded(): void {
  expanded.value = !expanded.value
  emit('layout-change')
}

function toggleFile(artifact: ArtifactSummary): void {
  const next = new Set(expandedFiles.value)
  if (next.has(artifact.id)) {
    next.delete(artifact.id)
  } else {
    next.add(artifact.id)
    void loadArtifactPreview(artifact)
  }
  expandedFiles.value = next
  emit('layout-change')
}

const busy = ref(false)
const accepted = ref(false)
const failure = ref('')
const request = ref<ResumeChatPythonRequest | null>(null)

async function resume(mode: ResumeChatPythonRequest['mode']): Promise<void> {
  if (!props.canResume || busy.value || accepted.value || (request.value && request.value.mode !== mode)) return
  request.value ??= { mode, client_request_id: crypto.randomUUID() }
  const runId = props.operation.run_id
  const command = request.value
  busy.value = true
  failure.value = ''
  try {
    const response = await runsApi.resumeChatPython(runId, command)
    if (props.operation.run_id !== runId || request.value !== command) return
    accepted.value = true
    emit('resumed', response.data)
  } catch (error) {
    if (props.operation.run_id !== runId || request.value !== command) return
    const response = (error as { response?: { status?: number; data?: { error?: { code?: string } } } }).response
    const refusals: Record<string, string> = {
      chat_python_inputs_unavailable: 'A captured input is missing or pruned. Start a new chat turn with explicitly selected files; the earlier step will not be recomputed.',
      chat_python_execution_interrupted: 'A sandbox command may still be running. Wait for it to finish before continuing; it will not be sent again automatically.',
      chat_python_state_unavailable: 'This run has no recorded python step to continue. Start a new chat turn with explicitly selected files.',
      chat_python_record_unavailable: 'A recorded step is incomplete. Start a new chat turn with explicitly selected files.',
      run_already_active: 'Another run is active in this conversation. Wait for it to finish before continuing.',
      client_request_id_conflict: 'This continuation was already submitted as a different choice. Reload the conversation before trying again.',
    }
    const message = refusals[response?.data?.error?.code ?? '']
    if (response?.status === 409 && message) {
      failure.value = message
      request.value = null
      busy.value = false
    } else {
      failure.value = 'Continuation was not acknowledged. Retry the same choice; it will be sent identically.'
    }
  } finally {
    if (props.operation.run_id === runId && request.value === command) busy.value = false
  }
}

watch(
  () => [
    props.operation.id,
    props.operation.conversation_id,
    props.operation.status,
    visibleOutputArtifacts.value.map((artifact) => `${artifact.id}:${artifact.media_type}`),
  ],
  ([nextId], [prevId]) => {
    revokePreviewUrls()
    if (nextId !== prevId) expandedFiles.value = new Set()
    if (expanded.value) {
      for (const artifact of visibleOutputArtifacts.value) {
        if (expandedFiles.value.has(artifact.id)) void loadArtifactPreview(artifact)
      }
    }
  },
)
watch(() => props.operation.run_id, () => {
  request.value = null
  busy.value = false
  accepted.value = false
  failure.value = ''
})

onBeforeUnmount(revokePreviewUrls)
</script>

<template>
  <section
    data-testid="python-operation"
    :data-operation-id="operation.id"
    class="overflow-hidden rounded-lg border border-border bg-card text-card-foreground"
  >
    <div class="flex min-w-0 items-center gap-2 px-3 py-2">
      <button
        type="button"
        data-testid="python-operation-toggle"
        class="flex min-w-0 flex-1 cursor-pointer items-center gap-2 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        :aria-label="toggleLabel"
        :aria-expanded="expanded"
        @click="toggleExpanded"
      >
        <span class="flex min-w-0 flex-1 items-center gap-1.5 text-sm">
          <Icon
            name="shield"
            data-testid="python-sandbox-icon"
            title="Running safely in sandbox"
            class="text-sm text-emerald-600 dark:text-emerald-400"
          />
          <span class="shrink-0 font-medium">Python Execution</span>
          <template v-if="profileLabel">
            <span aria-hidden="true" class="shrink-0 text-muted-foreground">-</span>
            <span data-testid="python-sandbox-profile" class="shrink-0 text-muted-foreground">{{ profileLabel }}</span>
          </template>
          <span aria-hidden="true" class="shrink-0 text-muted-foreground">-</span>
          <span data-testid="python-operation-params" class="min-w-0 flex-1 truncate text-muted-foreground">{{ stepSummary }}</span>
        </span>
        <span
          v-if="durationText"
          data-testid="python-operation-duration"
          class="shrink-0 text-xs tabular-nums text-muted-foreground"
        >
          {{ durationText }}
        </span>
        <Badge :variant="statusVariant" data-testid="python-operation-status" class="h-5 shrink-0 text-[10px]">
          {{ statusLabel }}
        </Badge>
        <Icon :name="expanded ? 'chevron-up' : 'chevron-down'" class="size-3 shrink-0 text-muted-foreground" aria-hidden="true" />
      </button>
      <Button
        v-if="canCancel"
        type="button"
        size="sm"
        variant="outline"
        class="h-7 shrink-0 px-2 text-xs"
        :aria-label="`Cancel python execution`"
        @click.stop="emit('cancel', operation.run_id)"
      >
        Cancel
      </Button>
    </div>

    <div v-if="expanded" data-testid="python-operation-details" class="space-y-2 border-t border-border px-3 py-2.5">
      <pre
        v-if="stdoutText"
        data-testid="python-stdout"
        class="max-h-64 overflow-auto whitespace-pre-wrap break-words rounded-md border border-border bg-muted/30 px-2.5 py-2 font-mono text-xs leading-5 text-muted-foreground"
      >{{ stdoutText }}</pre>

      <div
        v-if="errorOutputText"
        :role="showAlertSummary ? undefined : 'alert'"
        class="rounded-md border border-destructive/40 bg-destructive/5"
      >
        <div class="border-b border-destructive/20 px-2.5 py-1 text-[11px] font-medium text-destructive">
          Error output
        </div>
        <pre
          data-testid="python-error-output"
          class="max-h-64 overflow-auto whitespace-pre-wrap break-words px-2.5 py-2 font-mono text-xs leading-5 text-destructive"
        >{{ errorOutputText }}</pre>
      </div>

      <!-- The report lane's words are display text only — a hostile durable
           literal survives as words and stays words (zero markup, zero
           affordance while unverified). -->
      <div v-if="report" data-testid="python-report-lane" class="rounded-md bg-muted/30 px-2 py-1 text-xs">
        <p data-testid="python-report-status">{{ report.status }}</p>
        <p v-if="report.error_code" data-testid="python-report-error" role="note">{{ report.error_code }}</p>
        <p v-if="completionWord" data-testid="python-report-certainty" class="text-muted-foreground">{{ completionWord }}</p>
        <p v-if="exitWord" data-testid="python-report-exit">{{ exitWord }}</p>
        <ul v-if="reportLinkWords.length" data-testid="python-report-links" class="ml-3 p-0 list-none">
          <li v-for="link in reportLinkWords" :key="link" data-testid="python-report-link">{{ link }}</li>
        </ul>
        <Button
          v-for="link in reportDownloadLinks"
          :key="link"
          type="button"
          size="sm"
          variant="outline"
          class="mt-2 h-7 shrink-0 px-2 text-xs"
          :aria-label="`Download ${link}`"
          @click="emit('download', link, link)"
        >
          Download report {{ link }}
        </Button>
      </div>

      <div v-if="visibleOutputArtifacts.length" class="flex flex-col gap-2">
        <div
          v-for="artifact in visibleOutputArtifacts"
          :key="artifact.id"
          class="rounded-md border border-border bg-muted/30"
        >
          <div class="flex min-w-0 items-center gap-2 px-2.5 py-1.5">
            <button
              v-if="isFilePreviewable(artifact)"
              type="button"
              data-testid="output-file-toggle"
              class="flex min-w-0 flex-1 cursor-pointer items-center gap-1.5 text-left text-xs font-medium focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              :aria-expanded="isFileExpanded(artifact.id)"
              :aria-label="`${isFileExpanded(artifact.id) ? 'Hide' : 'Show'} ${artifact.name}`"
              @click="toggleFile(artifact)"
            >
              <Icon :name="isFileExpanded(artifact.id) ? 'chevron-up' : 'chevron-down'" class="size-3 shrink-0 text-muted-foreground" aria-hidden="true" />
              <span class="min-w-0 flex-1 truncate">{{ artifact.name }}</span>
            </button>
            <span v-else class="min-w-0 flex-1 truncate text-xs font-medium">
              {{ artifact.name }}
            </span>
            <Button
              type="button"
              size="sm"
              variant="outline"
              class="h-7 shrink-0 px-2 text-xs"
              :aria-label="`Download ${artifact.name}`"
              @click.stop="emit('download', artifact.id, artifact.name)"
            >
              Download {{ artifact.name }}
            </Button>
          </div>

          <div v-if="isFilePreviewable(artifact) && isFileExpanded(artifact.id)" class="border-t border-border p-2.5">
            <template v-if="isImagePreviewable(artifact.media_type)">
              <img
                v-if="previewUrls.get(artifact.id)"
                :src="previewUrls.get(artifact.id)"
                :alt="`${artifact.name} preview`"
                data-testid="chart-preview"
                class="max-w-64 h-auto rounded-md border border-border"
              />
              <p v-else data-testid="preview-unavailable" class="text-xs text-muted-foreground">
                {{ artifact.name }} preview is unavailable.
              </p>
            </template>
            <template v-else>
              <pre
                v-if="textPreviews.has(artifact.id)"
                data-testid="text-preview"
                class="max-h-64 overflow-auto whitespace-pre-wrap break-words font-mono text-xs leading-5"
              >{{ textPreviews.get(artifact.id) }}</pre>
              <p v-else data-testid="text-preview-unavailable" class="text-xs text-muted-foreground">
                {{ artifact.name }} preview is unavailable.
              </p>
            </template>
          </div>
        </div>
      </div>

      <div v-if="canResume" class="flex flex-wrap items-center gap-2">
        <button
          type="button"
          data-testid="resume-last-step"
          class="rounded border border-input px-2 py-1 text-xs disabled:opacity-50"
          :disabled="busy || accepted || (!!request && request.mode !== 'last_step')"
          @click="resume('last_step')"
        >
          A: Continue from last step
        </button>
        <button
          type="button"
          data-testid="resume-beginning"
          class="rounded border border-input px-2 py-1 text-xs disabled:opacity-50"
          :disabled="busy || accepted || (!!request && request.mode !== 'from_beginning')"
          @click="resume('from_beginning')"
        >
          B: Restart from selected files
        </button>
      </div>

      <p v-if="showAlertSummary" class="text-xs text-destructive" role="alert">
        {{ operation.error?.message }}
      </p>
      <p v-if="failure" class="text-xs text-destructive" role="alert">
        {{ failure }}
      </p>
    </div>
  </section>
</template>
