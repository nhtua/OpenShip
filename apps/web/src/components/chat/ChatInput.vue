<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { Button, Icon, Label, Textarea } from '@/components/ui'
import ProviderSelector from '@/components/ProviderSelector.vue'
import ToolAttachmentMenu from './ToolAttachmentMenu.vue'
import {
  classifyUpload,
  formatFileSize,
  isUtf8Prefix,
  isValidArtifactName,
  MAX_ATTACHMENTS,
  MAX_UPLOAD_BYTES,
  UPLOAD_ACCEPT,
} from '@/lib/uploadFiles'
import type {
  CapabilitySummary,
  ComposerAttachment,
  ConnectorSelections,
  ConnectorUsage,
  ManagedConnectorKind,
  ModelProfileItem,
  ProjectCapabilitySummary,
} from '@/types'

interface Props {
  disabled?: boolean
  profiles: ModelProfileItem[]
  defaultProfileId: string | null
  selectedProfileId: string | null
  fallbackIds: string[]
  catalogError: string | null
  selectionDisabled: boolean
  capabilities: Array<CapabilitySummary | ProjectCapabilitySummary>
  capabilityError?: string | null
  submissionError?: string | null
  connectors?: ConnectorUsage[]
  defaultConnectorIds?: Partial<Record<ManagedConnectorKind, string>>
  draftContent?: string | null
  // The account's execution mode is not settled: a task send would have to
  // guess it, so only a text-only send stays available.
  modeSubmissionDisabled?: boolean
  // The run is parked on a decision, so typed text is a reply to that
  // request - it is never an ordinary turn that starts another task.
  replyContext?: boolean
  attachments?: ComposerAttachment[]
}

const props = withDefaults(defineProps<Props>(), {
  disabled: false,
  profiles: () => [],
  defaultProfileId: null,
  selectedProfileId: null,
  fallbackIds: () => [],
  catalogError: null,
  selectionDisabled: false,
  capabilities: () => [],
  capabilityError: null,
  submissionError: null,
  defaultConnectorIds: () => ({}),
  draftContent: null,
  modeSubmissionDisabled: false,
  replyContext: false,
  attachments: () => [],
})

const emit = defineEmits<{
  send: [content: string, options?: { enableTools: boolean; connectorSelections?: ConnectorSelections; artifactIds?: string[] }]
  upload: [files: File[]]
  'remove-attachment': [key: string]
  'retry-attachment': [key: string]
  select: [profileId: string | null, fallbackIds: string[]]
  'draft-consumed': []
}>()

const content = ref('')
const fileInputRef = ref<HTMLInputElement | null>(null)
const uploadRejectionErrors = ref<string[]>([])
const desktopViewportQuery =
  typeof window !== 'undefined' && typeof window.matchMedia === 'function'
    ? window.matchMedia('(min-width: 40rem)')
    : null
const showKeyboardHint = ref(desktopViewportQuery?.matches ?? false)
const textareaRef = ref<InstanceType<typeof Textarea> | null>(null)
let pendingDraft: {
  content: string
  awsConnectorId: string | null
} | null = null
const selectedAwsConnectorId = ref<string | null>(null)
const awsConnectorChoices = computed(() => (props.connectors ?? []).filter(
  (connector) => connector.kind === 'aws' && connector.status === 'configured',
))
const awsSelectionRequired = computed(() => props.capabilities.some((capability) =>
  ['aws_read_catalog', 'aws_read'].includes(capability.id) &&
  capability.permitted !== false && capability.enabled !== false &&
  capability.connector_readiness?.aws === 'ambiguous',
))
const awsSelectionValid = computed(() => awsConnectorChoices.value.some(
  (connector) => connector.id === selectedAwsConnectorId.value,
))

const inputPlaceholder = computed(() => {
  // While the run waits on a decision, the composer is that answer, and the
  // placeholder says so rather than inviting a new turn.
  const base = props.replyContext ? 'Answer the waiting request' : 'Message the agent'
  return showKeyboardHint.value
    ? `${base}...   Enter to send · Shift+Enter for a new line`
    : `${base}...`
})

const hasUploadingAttachment = computed(() =>
  props.attachments.some((item) => item.state === 'uploading'),
)
const readyArtifactIds = computed(() =>
  props.attachments
    .filter((item) => item.state === 'ready' && item.artifactId)
    .map((item) => item.artifactId as string),
)

watch(awsConnectorChoices, (choices) => {
  if (!choices.some((connector) => connector.id === selectedAwsConnectorId.value)) {
    const defaultId = props.defaultConnectorIds.aws
    selectedAwsConnectorId.value = choices.some((connector) => connector.id === defaultId)
      ? defaultId ?? null
      : choices.length === 1 ? choices[0].id : null
  }
}, { immediate: true })

const submitDisabled = computed(() =>
  props.disabled ||
  hasUploadingAttachment.value ||
  !content.value.trim() ||
  (!props.replyContext && awsSelectionRequired.value && !awsSelectionValid.value),
)

function forwardSelect(profileId: string | null, fallbackIds: string[]) {
  emit('select', profileId, fallbackIds)
}

function openFilePicker() {
  if (props.disabled || props.replyContext) return
  uploadRejectionErrors.value = []
  fileInputRef.value?.click()
}

async function onFilesSelected(event: Event) {
  const input = event.target as HTMLInputElement
  const files = Array.from(input.files ?? [])
  input.value = ''
  if (!files.length) return

  const errors: string[] = []
  const accepted: File[] = []
  let remaining = MAX_ATTACHMENTS - props.attachments.length

  for (const file of files) {
    if (remaining <= 0) {
      errors.push(`${file.name}: You can attach at most ${MAX_ATTACHMENTS} files per message.`)
      continue
    }
    if (!isValidArtifactName(file.name)) {
      errors.push(`${file.name}: File name is invalid.`)
      continue
    }
    if (file.size > MAX_UPLOAD_BYTES) {
      errors.push(`${file.name}: File exceeds the 8 MiB upload limit.`)
      continue
    }
    if (!classifyUpload(file)) {
      errors.push(`${file.name}: Only plain text and JSON files are supported.`)
      continue
    }
    if (!(await isUtf8Prefix(file))) {
      errors.push(`${file.name}: File does not appear to be valid UTF-8 text.`)
      continue
    }
    accepted.push(file)
    remaining -= 1
  }

  uploadRejectionErrors.value = errors
  if (accepted.length) emit('upload', accepted)
}

function grow() {
  const el = textareaRef.value?.$el as HTMLElement | undefined
  if (!el) return
  el.style.height = 'auto'
  el.style.height = `${Math.min(el.scrollHeight, 192)}px`
}

async function focusInput() {
  await nextTick()
  const el = textareaRef.value?.$el as HTMLElement | undefined
  if (!el) return
  el.focus()
  if (el instanceof HTMLTextAreaElement) {
    const len = el.value.length
    el.setSelectionRange(len, len)
  }
}

defineExpose({ focusInput })

async function handleSubmit() {
  if (submitDisabled.value) return
  const text = content.value.trim()
  if (!text) return

  pendingDraft = {
    content: content.value,
    awsConnectorId: selectedAwsConnectorId.value,
  }
  // A parked decision's context turns text into a reply: the run is
  // waiting on an exact request, so nothing here starts another task.
  // Text always travels through `send` through `runsApi.submitMessage`;
  // explicit decision buttons stay on `taskProgress.submitTaskDecision`.
  if (props.replyContext) emit('send', text)
  else {
    const connectorSelections: ConnectorSelections = {}
    if (awsSelectionRequired.value && selectedAwsConnectorId.value) {
      connectorSelections.aws = selectedAwsConnectorId.value
    }
    emit('send', text, {
      enableTools: true,
      ...(Object.keys(connectorSelections).length ? { connectorSelections } : {}),
      ...(readyArtifactIds.value.length ? { artifactIds: readyArtifactIds.value } : {}),
    })
  }
  uploadRejectionErrors.value = []
  content.value = ''
  await nextTick()
  grow()
}

watch(
  () => props.submissionError,
  (submissionError) => {
    if (!submissionError || !pendingDraft) return
    content.value = pendingDraft.content
    selectedAwsConnectorId.value = pendingDraft.awsConnectorId
    pendingDraft = null
    void nextTick(grow)
  },
)

watch(() => props.draftContent, (draft) => {
  if (!draft) return
  if (!content.value.trim()) {
    content.value = draft
    void nextTick(() => {
      grow()
      void focusInput()
    })
  }
  emit('draft-consumed')
})

watch(
  () => props.disabled,
  (disabled, wasDisabled) => {
    if (disabled && !wasDisabled) return
    if (!disabled && wasDisabled && pendingDraft) {
      // The parent only releases the draft after the submission was accepted.
      pendingDraft = null
      void focusInput()
    }
    if (wasDisabled && !disabled) void focusInput()
  },
)

function handleKeydown(event: KeyboardEvent) {
  if (event.key !== 'Enter' || event.shiftKey) return
  if (event.isComposing || event.keyCode === 229) return
  event.preventDefault()
  void handleSubmit()
}

function updateKeyboardHint(event: MediaQueryListEvent) {
  showKeyboardHint.value = event.matches
}

onMounted(() => {
  void focusInput()
  desktopViewportQuery?.addEventListener('change', updateKeyboardHint)
})

onBeforeUnmount(() => {
  desktopViewportQuery?.removeEventListener('change', updateKeyboardHint)
})
</script>

<template>
  <form
    class="shrink-0 border-t border-border bg-card p-3 md:p-4"
    data-testid="composer"
    @submit.prevent="handleSubmit"
  >
    <input
      ref="fileInputRef"
      type="file"
      multiple
      :accept="UPLOAD_ACCEPT"
      class="sr-only"
      data-testid="file-upload-input"
      @change="onFilesSelected"
    >
    <div
      v-if="props.attachments.length"
      class="mb-2 flex min-w-0 flex-wrap items-center gap-2"
      data-testid="attachment-chips"
    >
      <div
        v-for="item in props.attachments"
        :key="item.key"
        data-testid="attachment-chip"
        :title="item.error || `${item.name} (${formatFileSize(item.size)})`"
        class="inline-flex h-8 max-w-full items-center gap-1.5 rounded-full border pl-2.5 pr-1 text-xs"
        :class="item.state === 'failed'
          ? 'border-destructive/40 bg-destructive/10 text-destructive'
          : 'border-border bg-muted/40 text-foreground'"
      >
        <Icon
          v-if="item.state === 'uploading'"
          name="spinner"
          class="animate-spin text-muted-foreground"
          aria-hidden="true"
        />
        <Icon
          v-else-if="item.state === 'ready'"
          name="check"
          class="text-primary"
          aria-hidden="true"
        />
        <Icon
          v-else
          name="info-circle"
          class="text-destructive"
          aria-hidden="true"
        />
        <span class="max-w-44 truncate font-medium">{{ item.name }}</span>
        <span class="shrink-0 text-muted-foreground">{{ formatFileSize(item.size) }}</span>
        <span v-if="item.state === 'uploading'" class="sr-only">Uploading</span>
        <button
          v-if="item.state === 'failed'"
          type="button"
          data-testid="retry-attachment"
          class="rounded px-1 font-medium underline hover:no-underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          :aria-label="`Retry ${item.name}`"
          @click="emit('retry-attachment', item.key)"
        >
          Retry
        </button>
        <button
          type="button"
          data-testid="remove-attachment"
          class="inline-flex size-6 items-center justify-center rounded-full text-muted-foreground hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          :aria-label="`Remove ${item.name}`"
          @click="emit('remove-attachment', item.key)"
        >
          <span aria-hidden="true">×</span>
        </button>
      </div>
    </div>

    <Label for="message" class="sr-only">Message</Label>
    <Textarea
      ref="textareaRef"
      v-model="content"
      id="message"
      name="message"
      rows="1"
      :disabled="props.disabled"
      :placeholder="inputPlaceholder"
      class="min-h-[42px] max-h-48 resize-none overflow-y-auto py-2"
      @keydown="handleKeydown"
      @input="grow"
    />

    <div
      v-if="uploadRejectionErrors.length"
      role="alert"
      data-testid="upload-rejection-error"
      class="mt-1.5 space-y-0.5 text-xs text-destructive"
    >
      <p v-for="(err, idx) in uploadRejectionErrors" :key="idx">{{ err }}</p>
    </div>

    <div class="mt-2 flex min-w-0 flex-wrap items-center gap-2">
      <ToolAttachmentMenu
        :catalog-error="props.capabilityError"
        :hide-upload="props.replyContext"
        :disabled="props.disabled"
        @upload-files="openFilePicker"
      />

      <label
        v-if="!props.replyContext && awsSelectionRequired"
        class="inline-flex h-8 items-center gap-1 rounded-full border border-border px-2 text-xs text-muted-foreground"
      >
        <span>AWS</span>
        <select
          v-model="selectedAwsConnectorId"
          data-testid="automatic-aws-connector-selection"
          aria-label="AWS connector for automatic tools"
          class="h-6 max-w-40 rounded-full border-0 bg-transparent px-1 text-xs text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          :disabled="props.disabled"
        >
          <option :value="null">Choose a role</option>
          <option v-for="connector in awsConnectorChoices" :key="connector.id" :value="connector.id">
            {{ connector.name }}
          </option>
        </select>
      </label>

      <span
        v-if="!props.replyContext && awsSelectionRequired && !awsSelectionValid"
        class="text-xs text-destructive"
      >
        Choose an AWS Connector for this conversation.
      </span>

      <div class="ml-auto flex min-w-0 items-center gap-2">
        <slot name="mode" />
        <ProviderSelector
          :profiles="props.profiles"
          :default-profile-id="props.defaultProfileId"
          :selected-profile-id="props.selectedProfileId"
          :fallback-ids="props.fallbackIds"
          :catalog-error="props.catalogError"
          :change-disabled="props.selectionDisabled"
          @select="forwardSelect"
        />
        <Button
          type="submit"
          size="sm"
          :disabled="submitDisabled"
          :title="hasUploadingAttachment ? 'Waiting for uploads' : undefined"
          :aria-label="props.disabled ? 'Streaming' : undefined"
          class="h-8 shrink-0 px-3"
        >
          <Icon name="send" />
          <span v-if="props.disabled" class="relative inline-flex items-center justify-center">
            <span class="invisible">Send</span>
            <span class="absolute inset-0 inline-flex items-center justify-center" aria-hidden="true">
              <span class="flex gap-1">
                <span class="size-1.5 animate-bounce rounded-full bg-current"></span>
                <span
                  class="size-1.5 animate-bounce rounded-full bg-current"
                  style="animation-delay: 150ms"
                ></span>
                <span
                  class="size-1.5 animate-bounce rounded-full bg-current"
                  style="animation-delay: 300ms"
                ></span>
              </span>
            </span>
            <span class="sr-only">Streaming</span>
          </span>
          <span v-else>Send</span>
        </Button>
      </div>
    </div>
  </form>
</template>
