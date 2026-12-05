<script setup lang="ts">
import { computed } from 'vue'
import type { SessionBlockerSummary, SessionSummaryV1 } from '@/types'

interface Props {
  session?: SessionSummaryV1 | null
  laneTaskId?: string | null
}

const props = withDefaults(defineProps<Props>(), { session: null, laneTaskId: null })

// The session card reads the durable status WORD from the folded record, never
// infers it from delivery (17B-D4/P8): `idle` is NOT a completed conversation
// and renders no completion affordance. Known vocabulary words get display
// labels; an unknown word renders its raw value NEUTRALLY — the vocabulary
// stays open (M2 carryover: map known words for labels, never narrow the TYPE
// into a guessed mapping).
const SESSION_WORD: Record<string, string> = {
  idle: 'Idle',
  executing: 'Executing',
  waiting: 'Waiting',
  blocked: 'Blocked',
  archived: 'Archived',
}

const statusWord = computed(() => {
  const status = props.session?.status ?? ''
  return SESSION_WORD[status] ?? status
})
// Only a waiting session shows the blocker — in the already-public blocker
// words the record carries (reason, connector_kind, expires_at,
// configuration_digest). Nothing here names a checkpoint or a fence.
const blocker = computed<SessionBlockerSummary | null>(() =>
  props.session?.status === 'waiting' ? props.session?.blocker ?? null : null,
)
</script>

<template>
  <section
    v-if="session"
    data-testid="session-status"
    aria-label="Session status"
    aria-live="polite"
    class="gap-2 rounded-lg border border-border px-3 py-2"
  >
    <p data-testid="session-status-word" class="text-sm font-medium">{{ statusWord }}</p>
    <!-- Identity/lineage in the record's own words; a session is not a task
         and never claims a run finished. -->
    <p data-testid="session-lineage" class="text-xs text-muted-foreground">
      Session {{ session.session_id }} · epoch {{ session.epoch }}<template v-if="session.run_id"> · run {{ session.run_id }}</template><template v-if="session.task_id"> · task {{ session.task_id }}</template><template v-if="laneTaskId"> · task group {{ laneTaskId }}</template>
    </p>

    <div
      v-if="blocker"
      data-testid="session-blocker"
      class="flex flex-col gap-1 rounded-md bg-muted/30 px-2 py-1 text-xs"
    >
      <p data-testid="session-blocker-reason">{{ blocker.reason }}</p>
      <p data-testid="session-blocker-connector">
        {{ blocker.connector_kind }} · expires {{ blocker.expires_at }} · configuration {{ blocker.configuration_digest }}
      </p>
    </div>
  </section>
</template>
