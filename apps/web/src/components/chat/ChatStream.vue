<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { ChatMessage, Run, TaskCardState, TaskCardStateV2, ToolOperationSummary } from '@/types'
import { buildConversationTimeline } from '@/lib/chatTimeline'
import AgentMessage from './AgentMessage.vue'
import UserMessage from './UserMessage.vue'
import ToolOperationCard from './ToolOperationCard.vue'
import TaskTimelineEntry from './TaskTimelineEntry.vue'

const props = withDefaults(defineProps<{
  messages: ChatMessage[]
  operations?: ToolOperationSummary[]
  tasks?: TaskCardState[]
  // 19D: the v6 lane's cards (taskProgress.cardsV2, keyed by task). They are a
  // SIBLING fold: nothing here turns a v6 card into a legacy one, and the
  // timeline entry below mounts the v6 surface only when a v6 card is given.
  tasksV2?: TaskCardStateV2[]
  activeTaskRunId?: string | null
  isStreaming: boolean
  canResume?: boolean
  readOnly?: boolean
  isHome?: boolean
  homePrompt?: string
}>(), { operations: () => [], tasks: () => [], tasksV2: () => [], canResume: false, readOnly: false, isHome: false, homePrompt: '' })
const emit = defineEmits<{
  download: [artifactId: string, name: string]
  cancel: [runId: string]
  resumed: [run: Run]
  respond: [runId: string, action: string, answer: string | null]
  // 19D: the v6 lane's own respond — it carries the TASK id, and the view
  // routes it through the maintained task-scoped door (never a second one).
  'respond-v6': [taskId: string, action: string, answer: string | null]
  'update:homePrompt': [value: string]
  startConversation: []
}>()

const SHIP_ASCII_ART = [
  ' ______ ______ ______',
  '|______|______|______|                    |',
  '|______|______|______|______             _|_',
  '|______|______|______|______|___________/   \\__',
  '                                              /',
  '   O P E N S H I P                        o  /',
  '____________________________________________/',
  '~~~~~~^~~~~~~~~~^~~~~~~~~~~^~~~~~~~~~~^~~~~~~~~~',
  '  ~~    ~-~   ~~   ~-~   ~~    ~-~   ~~    ~-~',
].join('\n')

const homePromptValue = computed({
  get: () => props.homePrompt,
  set: (value: string) => emit('update:homePrompt', value),
})

/**
 * Single scroll owner (plan Task 6.4). Auto-follows streaming content only
 * while the reader is within 48px of the bottom, or on the initial history
 * load; "Jump to latest" restores following. The container is the only
 * scrolling region — header/composer stay pinned by the Task 4 flex chain.
 */
const SCROLL_THRESHOLD = 48

const scrollRef = ref<HTMLElement | null>(null)
const nearBottom = ref(true)
const initialLoad = ref(true)
const timeline = computed(() => buildConversationTimeline(
  props.messages,
  props.operations,
  props.tasks,
  props.activeTaskRunId,
))
const entries = computed(() => {
  const result: Array<
    (typeof timeline.value)[number] | { kind: 'task-v6'; id: string; cardV2: TaskCardStateV2 }
  > = [...timeline.value]
  // The v6 sibling lane, keyed by TASK. The entry anchors on the user message
  // the projection NAMED as its origin run — durable ids, never run-guesswork
  // — and falls back to the end of the stream, like the active legacy card.
  for (const card of props.tasksV2) {
    const anchor = result.findIndex(
      (entry) =>
        entry.kind === 'message' &&
        entry.message.role === 'user' &&
        (entry.runId === card.origin_run_id || entry.runId === card.current_run_id),
    )
    if (anchor >= 0) result.splice(anchor + 1, 0, { kind: 'task-v6', id: card.task_id, cardV2: card })
    else result.push({ kind: 'task-v6', id: card.task_id, cardV2: card })
  }
  return result
})
const awaitingAssistant = computed(() => {
  return props.messages.at(-1)?.role === 'user'
})

const standaloneStatus: ChatMessage = {
  id: '',
  role: 'assistant',
  content: '',
  conversation_id: null,
  created_at: '',
}

function scrollToBottom() {
  const el = scrollRef.value
  if (el) el.scrollTop = el.scrollHeight
}

function onScroll() {
  const el = scrollRef.value
  if (!el) return
  nearBottom.value =
    el.scrollHeight - el.scrollTop - el.clientHeight <= SCROLL_THRESHOLD
}

async function maybeFollowScroll() {
  if (nearBottom.value || initialLoad.value) {
    await nextTick()
    scrollToBottom()
    nearBottom.value = true
    initialLoad.value = false
  }
}

function jumpToLatest() {
  scrollToBottom()
  nearBottom.value = true
}

watch(
  () => [props.messages, props.operations, props.tasks, props.tasksV2, props.isStreaming],
  () => { void maybeFollowScroll() },
  { deep: true },
)

onMounted(() => {
  scrollRef.value?.addEventListener('scroll', onScroll)
  void maybeFollowScroll()
})

onBeforeUnmount(() => {
  scrollRef.value?.removeEventListener('scroll', onScroll)
})
</script>

<template>
  <div class="relative min-h-0 flex-1" data-testid="stream-wrap">
    <div
      ref="scrollRef"
      class="h-full min-h-0 space-y-6 overflow-y-auto p-4 md:p-6"
      data-testid="stream"
    >
      <template v-for="entry in entries" :key="`${entry.kind}:${entry.id}`">
        <UserMessage v-if="entry.kind === 'message' && entry.message.role === 'user'" :message="entry.message" />
        <AgentMessage
          v-else-if="entry.kind === 'message' && entry.message.role === 'assistant'"
          :message="entry.message"
          :is-streaming="
            isStreaming && entry.message.id === '' && entry.message === props.messages.at(-1)
          "
        />
        <ToolOperationCard
          v-else-if="entry.kind === 'tool'"
          class="ml-12"
          :operation="entry.operation"
          :can-resume="canResume"
          @download="(artifactId, name) => emit('download', artifactId, name)"
          @cancel="emit('cancel', $event)"
          @resumed="emit('resumed', $event)"
          @layout-change="maybeFollowScroll"
        />
        <TaskTimelineEntry
          v-else-if="entry.kind === 'task'"
          :card="entry.card"
          :plan-revision="entry.planRevision"
          :read-only="readOnly || (activeTaskRunId != null && entry.card.runId !== activeTaskRunId)"
          @respond="(action, answer) => emit('respond', entry.card.runId, action, answer)"
        />
        <!-- 19D: the v6 lane's sibling entry — a durable task card folded by
             taskProgress, mounted WITHOUT a legacy card so nothing here turns
             a v6 card into a legacy one. Its respond names the TASK and reaches
             the maintained task-scoped door in the view. -->
        <TaskTimelineEntry
          v-else-if="entry.kind === 'task-v6'"
          :v6="entry.cardV2"
          :read-only="readOnly"
          @respond-v6="(action, answer) => emit('respond-v6', entry.cardV2.task_id, action, answer)"
        />
      </template>

      <!-- Show the agent's avatar and bouncing loading dots whenever a
           response is pending (including at empty stream start or after tools). -->
      <AgentMessage
        v-if="isStreaming && (awaitingAssistant || entries.length === 0)"
        :message="standaloneStatus"
        :is-streaming="true"
      />

      <div
        v-if="entries.length === 0 && !isStreaming"
        class="flex min-h-full items-center justify-center"
        data-testid="empty-state"
      >
        <div
          v-if="props.isHome"
          data-testid="home-hero"
          class="flex w-full max-w-xl flex-col items-center gap-6 px-4 text-center"
        >
          <pre
            data-testid="home-ship-art"
            aria-hidden="true"
            class="select-none overflow-hidden text-left font-mono text-[10px] leading-tight text-muted-foreground sm:text-xs"
          >{{ SHIP_ASCII_ART }}</pre>

          <div class="w-full max-w-lg">
            <label for="home-prompt-input" class="sr-only">What are you doing today?</label>
            <input
              id="home-prompt-input"
              v-model="homePromptValue"
              type="text"
              data-testid="home-prompt-input"
              placeholder="What are you doing today?"
              class="h-12 w-full rounded-full border border-border bg-card px-5 text-sm text-foreground shadow-sm transition-colors placeholder:text-muted-foreground hover:border-primary/40 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              @focus="emit('startConversation')"
            >
          </div>
        </div>
        <p v-else class="text-sm text-muted-foreground">
          No messages yet. Start a conversation!
        </p>
      </div>
    </div>

    <button
      v-if="!nearBottom"
      type="button"
      class="absolute bottom-4 left-1/2 -translate-x-1/2 rounded-full border border-border bg-card px-3 py-1.5 text-xs font-medium shadow-md transition-colors hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      data-testid="jump-to-latest"
      @click="jumpToLatest"
    >
      Jump to latest
    </button>
  </div>
</template>
